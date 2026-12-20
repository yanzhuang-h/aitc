"""运行窗口数据的聚合入口。"""

from __future__ import annotations

from typing import Any, TYPE_CHECKING

from . import cache_processor
from .classifier import DataKind
from .memory.short_term import ShortTermMemory

if TYPE_CHECKING:
    from .service import TrafficDataHub


class RuntimeDataProcessor:
    """将运行窗口转换为既有决策算法需要的数据结构。"""

    def __init__(self, cache: ShortTermMemory, lambdas_module: Any, *, datahub: TrafficDataHub | None = None) -> None:
        if datahub is not None and cache is not datahub.cache:
            raise ValueError("processor cache must be the DataHub cache")
        self.datahub = datahub
        self.cache = cache
        self.lambdas = lambdas_module

    def flow(self, *, observed_lanes=None, evidence=None, snapshot=None):
        return cache_processor.process_flow_data(
            snapshot["flow"] if snapshot is not None else self.cache.recent_data(DataKind.FLOW),
            self.lambdas, as_of=snapshot["cutoff"] if snapshot is not None else None,
            window_seconds=self.cache.windows[DataKind.FLOW], observed_lanes=observed_lanes, evidence=evidence,
        )

    def flow_duration(self, duration_seconds: int, *, evidence=None, snapshot=None):
        if snapshot is None:
            rows = self.cache.duration_data(DataKind.FLOW, duration_seconds)
            cutoff = None
        else:
            cutoff = snapshot["cutoff"]
            rows = [row for received, row in snapshot["flow_received"] if cutoff - received < duration_seconds]
        return cache_processor.process_flow_data(
            rows, self.lambdas, as_of=cutoff, window_seconds=duration_seconds, evidence=evidence,
        )

    def radar_event(self, event_map, overflow_warning_map):
        return cache_processor.process_radar_event_data(
            event_map,
            overflow_warning_map,
            self.lambdas,
        )

    def queue(self, *, snapshot=None):
        rows = snapshot["queue"] if snapshot is not None else self.cache.recent_data(DataKind.QUEUE)
        return cache_processor.process_queue_data(rows, self.lambdas)

    def stage(self, *, snapshot=None):
        rows = snapshot["stage"] if snapshot is not None else self.cache.recent_data(DataKind.STAGE)
        return cache_processor.process_stage_data(rows, self.lambdas)

    def extend(self, *, snapshot=None):
        rows = snapshot["extend"] if snapshot is not None else self.cache.recent_legacy_tuples(DataKind.EXTEND)
        return cache_processor.process_extend_data(rows, self.lambdas)

    def online(self, *, snapshot=None):
        rows = snapshot["online"] if snapshot is not None else self.cache.recent_legacy_tuples(DataKind.ONLINE)
        return cache_processor.process_online_data(rows, self.lambdas)

    def radar(self, *, snapshot=None):
        rows = snapshot["radar"] if snapshot is not None else self.cache.recent_legacy_tuples(DataKind.RADAR)
        return cache_processor.process_radar_data(rows, self.lambdas)

    def boyan(self, *, snapshot=None):
        rows = snapshot["boyan"] if snapshot is not None else self.cache.recent_legacy_tuples(DataKind.BOYAN)
        return cache_processor.process_boyan_data(rows, self.lambdas)

    def snapshot(self) -> dict[str, Any]:
        """各类输入共用一份缓存快照。接收时间约束和过车时间过滤分别保留。"""
        cutoff, windows = self.cache.snapshot()
        result = {"cutoff": cutoff}
        for kind, items in windows.items():
            width = self.cache.windows[kind]
            rows = [item for item in items if 0 <= cutoff - item.timestamp <= width]
            if kind in (DataKind.FLOW, DataKind.QUEUE, DataKind.STAGE):
                result[kind.value] = [item.data for item in rows]
            else:
                result[kind.value] = [item.legacy_tuple() for item in rows]
            if kind == DataKind.FLOW:
                result["flow_received"] = [item.legacy_tuple() for item in rows]
        return result
