"""MainAgent 的可选证据复核接口。只供宿主使用，不对模型注册执行入口。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from math import isfinite
from time import monotonic
from types import MappingProxyType
from typing import Awaitable, Callable, Mapping

from app.core.models import ToolResponse
from app.core.tool_registry import ToolRegistry
from models.usage import model_label
from .observation_queries import GENERATED, LATEST, LEARNING, MEMBER, PASSAGES, SENT
from .ops_routing import DIAGNOSTICS, SEND, WAVE, WHY, QueryTurn
from .ops_trace import step


# 白名单只限定可复核的既有证据。即使注册专家也不授予再次读库、调工具或下发的能力。
ROLES = MappingProxyType({
    "SingleIntersectionAgent": ("复核单口观测、配时及经验依据",
                                frozenset({LATEST, GENERATED, SENT, PASSAGES, MEMBER, LEARNING, SEND, WHY})),
    "GreenWaveAgent": ("复核同批绿波建议", frozenset({WAVE})),
    "RegionalCoordinationAgent": ("复核区域协调依据", frozenset()),  # 尚无区域查证工具
})


@dataclass(frozen=True, slots=True)
class ReviewTask:
    role: str
    purpose: str
    tool: str
    arguments: Mapping
    result_status: str
    evidence_ref: str
    model: str
    deadline: float
    token_budget: int


class Specialists:
    """默认零专家。由 MainAgent 显式选择角色，单次只复核刚完成的一项，不改原答复。"""

    def __init__(self, registry: ToolRegistry):
        self._registry = registry
        self._reviewers = {}

    def register(self, role: str, *, tools, model: str, handler: Callable[[ReviewTask], Awaitable[str]]):
        allowed = frozenset(tools)
        if role not in ROLES or role in self._reviewers or not allowed or not (
            allowed <= ROLES[role][1] & DIAGNOSTICS & set(self._registry.names())
        ):
            raise ValueError("专家角色或工具范围无效")
        if model_label(model) == "unknown" or not asyncio.iscoroutinefunction(handler):
            raise ValueError("需要有效的模型标识和异步复核函数")
        self._reviewers[role] = (allowed, model, handler)

    async def review(self, role: str, turn: QueryTurn, reply: dict, *, deadline: float, token_budget: int):
        """turn 和 reply 由宿主提供。预算来自本轮剩余额度，不接收专家自报的引用或参数。"""
        if role not in self._reviewers:
            return ToolResponse.error("未注册该专家。", meta={"error": "unavailable"})
        allowed, model, handler = self._reviewers[role]
        name = turn.tool
        approved = next((s for s in (turn.confirmed or {}).get("steps", ()) if s["tool"] == name), None)
        trace = reply.get("meta", {}).get("trace", {})
        event = next((s for s in trace.get("steps", ()) if s["name"] == "tool" and s["tool"] == name), {})
        if (turn.route.get("mode") != "confirmed" or turn.approved_until is None
                or not approved or name not in allowed or name not in self._registry
                or not turn.trace_id or trace.get("query_trace_id") != turn.trace_id
                or not event.get("tool_call_id") or event.get("status") != "ok"
                or reply.get("status") != "ok" or not event.get("result_status")
                or event["result_status"] != (reply.get("data") or {}).get("status")
                or not approved["arguments"].get("cross_id")
                or event.get("arguments") != turn.arguments
                or any(turn.arguments.get(k) != v for k, v in approved["arguments"].items())):
            return ToolResponse.error("仅能复核本次已确认的单口查证结果。", meta={"error": "scope"})
        ref = f"{turn.trace_id}/{event['tool_call_id']}"
        deadline = min(deadline, turn.approved_until)
        # 保留前序工具已绑定的同批筛选条件。Trace 缺少必要参数时不发起复核。
        args = {k: tuple(v) if isinstance(v, list) else v for k, v in turn.arguments.items()}
        task = ReviewTask(role, ROLES[role][0], name, MappingProxyType(args), event["result_status"],
                          ref, model, deadline, token_budget)
        with step("specialist", role=role, model=model, tool=name, evidence_ref=ref) as log:
            try:
                if type(token_budget) is not int or token_budget < 1 or not isfinite(deadline):
                    raise ValueError
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError
                async with asyncio.timeout(remaining):
                    verdict = await handler(task)
                if monotonic() >= deadline:
                    raise TimeoutError
                if type(verdict) is not str or verdict not in ("consistent", "insufficient", "conflict"):
                    raise ValueError
            except Exception as exc:
                code = "timeout" if isinstance(exc, TimeoutError) else "failed"
                log.update(status=code, error=type(exc).__name__)
                return ToolResponse.error("专家未完成复核，保留原查询结果。", meta={"error": code})
            log["verdict"] = verdict
            return ToolResponse.ok("复核完成。", {"role": role, "verdict": verdict, "evidence_ref": ref})
