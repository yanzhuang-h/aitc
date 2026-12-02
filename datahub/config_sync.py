"""数据底座配置同步生命周期管理。"""

from __future__ import annotations

from collections.abc import Mapping
import os
from typing import Any

from lib.nacos_config_sync import (
    NacosConfigSync,
    NacosControllerTimetableSync,
    NacosIntersectionResultConfigSync,
    NacosRoadStateSync,
    NacosTimeScheduleSync,
)


class ConfigSyncManager:
    """统一管理配置同步任务的创建、启动和停止。"""

    def __init__(self, tasks: Mapping[str, Any] | None = None) -> None:
        if tasks is not None:
            self.tasks = dict(tasks)
            return
        factories = {
            "floating_value": NacosConfigSync,
            "intersection_result": NacosIntersectionResultConfigSync,
            "road_state": NacosRoadStateSync,
            "time_schedule": NacosTimeScheduleSync,
        }
        selected = os.getenv("AITC_CONFIG_SYNC_TASKS", "").strip()
        requested = [name.strip() for name in selected.split(",")] if selected else []
        if os.getenv("NACOS_CONTROLLER_NAMESPACE", "").strip() or "controller_timetable" in requested:
            factories["controller_timetable"] = NacosControllerTimetableSync
        names = requested or factories
        if set(names) - factories.keys():
            raise ValueError("unknown or unconfigured AITC_CONFIG_SYNC_TASKS entry")
        self.tasks = {name: factories[name]() for name in names}

    def start(self) -> dict[str, Any]:
        """启动全部配置同步任务，并返回各任务的启动结果。"""
        return {name: task.start() for name, task in self.tasks.items()}

    def stop(self) -> None:
        """停止全部配置同步任务。"""
        for task in self.tasks.values():
            task.stop()
