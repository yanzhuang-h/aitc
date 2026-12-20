"""通州绿波仅在结果入仓后对照，既不替换仓库也不授予发送权限。"""

import logging
import time

from control.dispatch.coordination_shadow import arbitrate_shadow
from control.synergy.green_wave import GreenWaveController, load_corridor
from .tracing import emit_trace_record


LOG = logging.getLogger("aitc.green_wave_shadow")


def attach_green_wave_shadow(settings, hub):
    path = settings.green_wave_shadow_path
    if path is None:
        return None
    try:
        corridor = load_corridor(path)
        if not corridor.enabled:
            LOG.info("green_wave_shadow_disabled corridor_id=%s", corridor.corridor_id)
            return None
        stream = hub.watch_tongzhou_corridor(
            [road.road_id for road in corridor.roads],
            max_feedback_age_seconds=corridor.max_feedback_age_seconds,
        )
    except (OSError, ValueError, TypeError, KeyError) as error:
        LOG.warning("green_wave_shadow_config_invalid error=%s，保留原配时链", type(error).__name__)
        return None
    LOG.info("green_wave_shadow_enabled corridor_id=%s version=%s read_only=true",
             corridor.corridor_id, corridor.config_version)
    return GreenWaveShadow(corridor, stream, settings.decision_interval_seconds)


class GreenWaveShadow:
    """每批走廊只计算一次，沿用离线工具的策略与整条走廊核对规则。"""

    def __init__(self, corridor, stream, interval_seconds):
        self.corridor = corridor
        self.stream = stream
        self.interval_ms = max(1, int(interval_seconds * 1000))
        self.strategy = GreenWaveController()

    def review(self, batch, traces, logger):
        route = self.corridor.corridor_id
        snapshot = self.stream.read(batch.batch_id)
        # 读副本并按实际计算时刻检查过期，不用历史采集时刻替代当前时间。
        proposal = self.strategy.recommend(snapshot, self.corridor, evaluated_at_ms=int(time.time() * 1000))
        received = int(time.time() * 1000)
        decisions = [
            {"batch_id": t.batch_id, "intersection_id": road, "status": t.status,
             "safety_report": t.safety_report,
             "formatted_plan": t.formatted_plan, "flow_dispatch": t.flow_dispatch,
             "traffic_snapshot": t.traffic_snapshot, "input_request": t.input_request}
            for road in batch.roads if (t := traces.get(road)) is not None
        ]
        review = arbitrate_shadow(snapshot, {route: self.corridor}, {route: proposal}, {
            "as_of_ms": received, "deadline_ms": batch.captured_at_ms + self.interval_ms,
            "received_at_ms": {route: received}, "decisions": decisions, "flow_control_final": batch.finals,
        })
        emit_trace_record(logger or LOG, {
            "event": "aitc.green_wave_shadow", "read_only": True,
            "decision_traces": {r: traces[r].trace_id for r in batch.roads if r in traces},
            **review,
        }, identity=batch.batch_id)
