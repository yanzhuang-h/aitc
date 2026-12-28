"""Agent 工具响应契约。"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Literal, Mapping


@dataclass(frozen=True, slots=True)
class ToolResponse:
    """统一只读工具与 Agent 的成功、失败响应结构。"""

    status: Literal["ok", "error"]
    summary: str
    data: Any = None
    meta: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def ok(
        cls,
        summary: str,
        data: Any,
        meta: Mapping[str, Any] | None = None,
    ) -> "ToolResponse":
        """创建成功响应。"""
        return cls(status="ok", summary=summary, data=data, meta=dict(meta or {}))

    @classmethod
    def error(
        cls,
        summary: str,
        meta: Mapping[str, Any] | None = None,
    ) -> "ToolResponse":
        """创建失败响应，失败时不暴露数据内容。"""
        return cls(status="error", summary=summary, data=None, meta=dict(meta or {}))

    def with_meta(self, **extra: Any) -> "ToolResponse":
        """返回附加元数据后的新响应，不修改原对象。"""
        meta = dict(self.meta)
        meta.update(extra)
        return ToolResponse(self.status, self.summary, self.data, meta)

    def to_dict(self) -> dict[str, Any]:
        """转换为保持既有工具协议不变的普通字典。"""
        return {
            "status": self.status,
            "summary": self.summary,
            "data": copy.deepcopy(self.data),
            "meta": copy.deepcopy(dict(self.meta)),
        }


def _reply(road, status, message, **data):
    return ToolResponse.ok(
        summary=f"{road or '所查归档'} {message}", data=dict(cross_id=road, status=status, **data)
    ).to_dict()


def plan_reply(cross_id, status, batch=None, plan=None):
    if status == "partial":
        return _reply(cross_id, "partial", "日包不读取当前结果仓，请按批次核对归档决策。")
    if status == "published":
        return _reply(
            cross_id,
            "published",
            f"当前结果仓批次 {batch}，方案 {plan['program']}，各阶段 {plan['greens']} 秒。"
            "仅核实入仓，未查同批发送。请按批次核对发送日志。",
            batch_id=batch,
            plan=plan,
            sources={"plan": "result_warehouse"},
        )
    return _reply(
        cross_id,
        status,
        "当前结果仓无可核验方案。",
        sources={"plan": "result_warehouse" if status == "no_match" else None},
    )
