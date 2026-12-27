"""长短期记忆的统一查询层。"""

from __future__ import annotations

import copy
from typing import Any, TYPE_CHECKING

from ..classifier import DataKind
from ..config import ConfigResource, ConfigService
from .long_term import LongTermMemory
from ..quality import DataQualityMonitor
from ..result_warehouse import ResultWarehouse
from .short_term import ShortTermMemory

if TYPE_CHECKING:
    from ..datahub import TrafficDataHub


class MemoryQueryLayer:
    """为运行模块和 Agent 提供统一的只读查询入口。"""

    def __init__(
        self,
        short_term_memory: ShortTermMemory | None = None,
        result_warehouse: ResultWarehouse | None = None,
        config_service: ConfigService | None = None,
        long_term_memory: LongTermMemory | None = None,
        quality_monitor: DataQualityMonitor | None = None,
        datahub: TrafficDataHub | None = None,
    ) -> None:
        self._short_term_memory = short_term_memory
        self._long_term_memory = long_term_memory
        if self._short_term_memory is None or result_warehouse is None or config_service is None:
            raise TypeError("short_term_memory, result_warehouse and config_service are required")
        self._result_warehouse = result_warehouse
        self._config_service = config_service
        self._quality_monitor = quality_monitor
        if datahub is not None and short_term_memory is not datahub.cache:
            raise ValueError("query cache must be the DataHub cache")
        self.datahub = datahub

    def get_controller_heartbeats(self) -> dict[str, Any]:
        return self.datahub.controller_heartbeats.snapshot() if self.datahub is not None else {}

    def get_data_quality_snapshot(self) -> dict[str, Any]:
        snapshot = self._quality_monitor.snapshot() if self._quality_monitor is not None else {
            "total_issues": 0,
            "issues_by_kind": {},
            "recent_issues": [],
        }
        if self.datahub is not None and self.datahub.detector_status:
            snapshot["platform_detectors"] = copy.deepcopy(self.datahub.detector_status)
        return snapshot

    def get_runtime_data(self, kind: DataKind | str, limit: int | None = None) -> list[dict[str, Any]]:
        data_kind = self._data_kind(kind)
        records = self._short_term_memory.recent_data(data_kind)
        if limit is not None:
            records = records[-max(0, limit):]
        return copy.deepcopy(records)

    def get_runtime_size(self, kind: DataKind | str) -> int:
        return self._short_term_memory.size(self._data_kind(kind))

    def get_runtime_history(
        self,
        kind: DataKind | str,
        limit: int = 100,
        intersection_id: str | None = None,
        start_at: str | None = None,
        end_at: str | None = None,
    ) -> list[dict[str, Any]]:
        if self._long_term_memory is None:
            raise RuntimeError("long-term memory is not configured")
        return self._long_term_memory.get_runtime_history(
            self._data_kind(kind), limit, intersection_id, start_at, end_at
        )

    def get_runtime_snapshot(self, limit_per_kind: int | None = None) -> dict[str, list[dict[str, Any]]]:
        return {
            kind.value: self.get_runtime_data(kind, limit=limit_per_kind)
            for kind in self._short_term_memory.windows
        }

    @property
    def has_runtime_history(self) -> bool:
        return self._long_term_memory is not None

    def latest_received(self, kind, road, cutoff):
        return self._long_term_memory.latest_received(kind, road, cutoff.isoformat() if cutoff else None)

    def result_snapshot(self, cross_id: str | None = None):
        if cross_id is not None:
            return self._result_warehouse.road_snapshot(cross_id)
        return self._result_warehouse.snapshot_with_batch()

    def get_latest_results(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self._result_warehouse.snapshot())

    def get_experience(
        self,
        key: str | None = None,
        category: str | None = None,
    ) -> Any:
        if self._long_term_memory is None:
            raise RuntimeError("long-term memory is not configured")
        if key is not None:
            return copy.deepcopy(self._long_term_memory.get_experience(key, category or "default"))
        return copy.deepcopy(self._long_term_memory.list_experience(category=category))

    def get_config_snapshot(self, resource: ConfigResource | str, cross_id: str | None = None) -> Any:
        config_resource = ConfigResource(resource)
        if config_resource in {ConfigResource.ROAD_INFO, ConfigResource.CROSS_INFO}:
            if cross_id is None:
                raise ValueError(f"cross_id is required for {config_resource.value}")
            return self._config_service.query(config_resource, cross_id)
        if config_resource == ConfigResource.ROAD_STATE:
            return self._config_service.get_road_state()
        if config_resource == ConfigResource.FLOATING_VALUE:
            return self._config_service.get_floating_value()
        if config_resource == ConfigResource.INTERSECTION_RESULT:
            return self._config_service.get_intersection_result_config()
        if config_resource == ConfigResource.TIME_SCHEDULE:
            return self._config_service.get_time_schedule_manifest() if cross_id is None else self._config_service.get_time_schedule(cross_id)
        raise ValueError(f"unsupported config resource: {config_resource}")

    def get_config_pool(self, key: str | None = None, namespace: str | None = None) -> Any:
        if self._long_term_memory is None:
            raise RuntimeError("long-term memory is not configured")
        if key is not None:
            return copy.deepcopy(self._long_term_memory.get_config(key, namespace or "default"))
        return copy.deepcopy(self._long_term_memory.list_config(namespace=namespace))

    @staticmethod
    def _data_kind(kind: DataKind | str) -> DataKind:
        if isinstance(kind, DataKind):
            return kind
        try:
            return DataKind(kind)
        except ValueError as error:
            raise ValueError(f"unsupported data kind: {kind}") from error
