"""运行结果仓库。"""

from __future__ import annotations

import copy
from threading import Lock
from typing import Any, Mapping, Sequence

from app.core.models import DecisionResult
from lib.platform_flow_coverage import missing_flow
from lib.platform_timetable import observed_phases_for_withdrawal


class ResultWarehouse:
    """先沿用内存列表作为结果仓库，后续可替换为 Redis、文件或数据库。"""

    def __init__(self) -> None:
        self._lock = Lock()
        self._results: list[dict[str, Any]] = []
        self._batch_id: str | None = None
        self._flow_permissions: dict[str, dict] = {}

    def replace(
        self, results: Sequence[DecisionResult | Mapping[str, Any]], *, batch_id: str | None = None,
        flow_permissions: dict[str, dict] | None = None,
    ) -> None:
        """替换最新结果，同时接受领域模型与既有协议字典。"""
        normalized = []
        for result in results:
            if isinstance(result, DecisionResult):
                normalized.append(result.to_payload())
                continue
            # 仓库保留对历史测试、回放和旧调用方的通用字典兼容。
            try:
                normalized.append(DecisionResult.from_payload(result).to_payload())
            except ValueError:
                normalized.append(copy.deepcopy(dict(result)))
        with self._lock:
            self._results = normalized
            self._batch_id = batch_id
            self._flow_permissions = dict(flow_permissions or {})

    def flow_permission(self, road, batch_id):
        with self._lock:
            return self._flow_permissions.get(road) if batch_id == self._batch_id else None

    def withdraw_unobserved(self, observations, now):
        """缺测撤下依赖车流的帧。有效的时段表可用到新批次接替，发送前仍逐帧复核。"""
        with self._lock:
            revoked = set()
            for road, permit in self._flow_permissions.items():
                if road not in observations:
                    revoked.add(road)
                elif permit["mode"] in ("reference", "phase_service", "configured"):
                    # 这些帧自带时段有效期；缺测进口属于设计内，不能按缺测撤下。
                    if now >= permit["valid_until"]:
                        revoked.add(road)
                else:
                    phases = observed_phases_for_withdrawal(road, permit, now)
                    if missing_flow(phases, observations[road], now)[0]:
                        revoked.add(road)
            self._withdraw_locked(revoked)

    def withdraw_platform(self, roads):
        """明确撤权或授权换代时，纯时段参考及其许可也一并撤回。"""
        with self._lock:
            self._withdraw_locked(self._flow_permissions.keys() & roads)

    def withdraw_changed_layouts(self, changed):
        """涉及旧观测的许可永久失效，切回原映射也不得复活。纯时段参考仍由原规则校验。"""
        with self._lock:
            self._withdraw_locked({road for road in changed if road in self._flow_permissions
                                   and self._flow_permissions[road]["mode"] != "reference"})

    def _withdraw_locked(self, revoked):
        if revoked:
            self._results = [frame for frame in self._results if str(
                frame.get("additional", {}).get("tlLogic", {}).get("id")) not in revoked]
            for road in revoked:
                del self._flow_permissions[road]

    def snapshot(self) -> list[dict[str, Any]]:
        return self.snapshot_with_batch()[0]

    def snapshot_with_batch(self) -> tuple[list[dict[str, Any]], str | None]:
        """在同一把锁下取出报文和对应的决策批次号。"""
        with self._lock:
            return copy.deepcopy(self._results), self._batch_id

    def road_snapshot(self, road: str) -> tuple[list[dict[str, Any]], str | None]:
        """沿用全仓的返回结构。批次与目标帧同锁读取，跳过兼容的非配时字典。"""
        with self._lock:
            for row in self._results:
                additional = row.get("additional")
                logic = additional.get("tlLogic") if isinstance(additional, dict) else None
                if isinstance(logic, dict) and str(logic.get("id")) == road:
                    return [copy.deepcopy(row)], self._batch_id
            return [], self._batch_id
