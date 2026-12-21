"""通州绿波仅在结果入仓后对照，既不替换仓库也不授予发送权限。"""

import logging
from threading import Thread

from control.dispatch.scheduler import SynergyScheduler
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

    def __init__(self, corridor, stream, interval_seconds, *, region=None, region_controller=None):
        self.corridor = corridor
        self.stream = stream
        self.interval_ms = max(1, int(interval_seconds * 1000))
        self.region = region
        self.scheduler = SynergyScheduler(GreenWaveController(), region_controller=region_controller)
        self.worker = None

    @property
    def strategy(self):
        return self.scheduler.green_wave

    def review(self, batch, traces, logger):
        # 只保存已发布批次的独立快照和复核所需字段。正式批次锁不等待策略、超时或写日志。
        snapshot = self.stream.read(batch.batch_id)
        if not snapshot or (snapshot["batch_id"], snapshot["captured_at_ms"]) != (
                batch.batch_id, batch.captured_at_ms):
            raise ValueError("走廊快照与入仓批次不一致")
        matched = {
            road: t for road in batch.roads if (t := traces.get(road)) is not None
            and t.intersection_id == road and t.batch_id == batch.batch_id
        }
        decisions = [
            {"batch_id": t.batch_id, "intersection_id": t.intersection_id, "status": t.status,
             "input_timestamp": t.input_timestamp, "safety_report": t.safety_report,
             "formatted_plan": t.formatted_plan, "flow_dispatch": t.flow_dispatch,
             "traffic_snapshot": t.traffic_snapshot, "input_request": t.input_request}
            for t in matched.values()
        ]
        links = {road: t.trace_id for road, t in matched.items()}
        self.worker = Thread(target=self._review, args=(snapshot, decisions, batch.finals, links, logger or LOG),
                             name="aitc-coordination-shadow", daemon=True)
        self.worker.start()

    def _review(self, snapshot, decisions, finals, links, logger):
        batch_id = snapshot["batch_id"]
        try:
            review = self.scheduler.review_batch(
                snapshot, self.corridor, deadline_ms=snapshot["captured_at_ms"] + self.interval_ms,
                decisions=decisions, finals=finals, region=self.region, logger=logger,
            )
            event = {"read_only": True, "decision_traces": links, **review}
            if self.region is not None:
                emit_trace_record(logger, dict(event, event="aitc.strategy_shadow"), identity=batch_id)
                # 旧绿波查询只解释走廊。区域对照选择仅在上面的调度记录中出现。
                event["roads"] = {
                    road: ({"choice": "retain_original_path", "corridors": row["corridors"]}
                           if row["choice"] == "compare_region"
                           else {k: v for k, v in row.items() if k != "region_id"})
                    for road, row in review["roads"].items() if row["corridors"]
                }
                del event["region"]
            emit_trace_record(logger, dict(event, event="aitc.green_wave_shadow"), identity=batch_id)
        except Exception as error:
            logger.warning("corridor_review_failed batch_id=%s error=%s", batch_id, type(error).__name__)
