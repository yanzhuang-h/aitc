"""运行结果仓库。"""

from __future__ import annotations

import copy
from threading import Lock
from typing import Any, Mapping, Sequence

from app.core.models import DecisionResult
from lib.platform_flow_coverage import missing_flow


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
        """新窗已经缺测时立即撤下旧自适应帧，即使后续计算或发布失败。"""
        with self._lock:
            revoked = {road for road, permit in self._flow_permissions.items()
                       if permit["mode"] == "observed_flow"
                       and missing_flow(permit["phases"], observations.get(road, {}), now)[0]}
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
