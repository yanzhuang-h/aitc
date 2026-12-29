"""MainAgent 的可选证据复核接口。只供宿主使用，不对模型注册执行入口。"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import re
from dataclasses import dataclass
from math import isfinite
from time import monotonic
from types import MappingProxyType
from typing import Awaitable, Callable, Mapping

from contracts.tool_response import ToolResponse
from infra.tool_registry import ToolRegistry
from agent.models import ModelGateway, ModelTimeoutError
from agent.models.usage import model_label
from .ops_answer import answer_facts
from .ops_projection import result_facts
from .ops_prompts import prompt
from agents.observation_contract import GENERATED, LATEST, LEARNING, MEMBER, PASSAGES, SENT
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
    tool: str | None
    arguments: Mapping
    result_status: str
    evidence_ref: str
    model: str | None
    deadline: float
    token_budget: int
    facts: Mapping
    claim: Mapping
    source: str | None
    scope_ref: str | None


@dataclass(frozen=True, slots=True)
class ReviewPolicy:
    """仅宿主注入。计数器必须匹配所选模型及其聊天模板，预算含输入和输出。"""
    gateway: ModelGateway
    count_tokens: Callable[[list], int]
    token_budget: int
    timeout: float


_SINGLE = "SingleIntersectionAgent"
_VERDICTS = ("consistent", "insufficient", "conflict")
# 独立限制同步推理并发。超时不等待底层套接字退出，也不让迟到的返回值修改已交付的步骤。
_WORKERS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ops-review")


def _facts(values):
    fields = {}
    if "program" in values:
        fields["program"] = int(values["program"])
    if "greens" in values:
        fields["greens"] = tuple(values["greens"])
    return MappingProxyType(fields)


class _Stopped(Exception):
    """可向宿主报告的固定停查原因。"""


class Specialists:
    """默认零专家。由 MainAgent 显式选择角色，单次只复核刚完成的一项，不改原答复。"""

    def __init__(self, registry: ToolRegistry):
        self._registry = registry
        self._reviewers = {}

    def register(self, role: str, *, tools, model: str, handler: Callable[[ReviewTask], Awaitable[str]]):
        allowed = frozenset(tools)
        if role != _SINGLE or role in self._reviewers or not allowed or not (
            allowed <= ROLES[role][1] & DIAGNOSTICS & set(self._registry.names())
        ):
            raise ValueError("专家角色或工具范围无效")
        if model_label(model) == "unknown" or not asyncio.iscoroutinefunction(handler):
            raise ValueError("需要有效的模型标识和异步复核函数")
        self._reviewers[role] = (allowed, model, handler)

    async def review(self, role: str, turn: QueryTurn, reply: dict, *, deadline: float, token_budget: int):
        """按实际调用号定位唯一成功步骤，支持原有宿主手动复核契约。"""
        if role not in self._reviewers:
            return ToolResponse.error("未注册该专家。", meta={"error": "unavailable"})
        allowed, model, handler = self._reviewers[role]
        with step("specialist", role=role, model=model, tool=turn.tool) as log:
            try:
                if turn.tool not in allowed or turn.tool not in self._registry:
                    raise _Stopped("scope")
                task = _bind(role, model, turn, reply, deadline, token_budget)
                log.update(evidence_ref=task.evidence_ref, scope_ref=task.scope_ref)
                remaining = task.deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError
                async with asyncio.timeout(remaining):
                    verdict = await handler(task)
                if monotonic() >= task.deadline:
                    raise TimeoutError
                if type(verdict) is not str or verdict not in _VERDICTS:
                    raise ValueError
            except Exception as exc:
                code = ("timeout" if isinstance(exc, (TimeoutError, ModelTimeoutError)) else
                        str(exc) if isinstance(exc, _Stopped) else "failed")
                log.update(status={"scope": "rejected", "budget": "skipped", "expired": "rejected",
                                   "timeout": "timeout"}.get(code, "failed"),
                           review_status="unavailable" if code == "failed" else code)
                return ToolResponse.error("专家未完成复核，保留原查询结果。", meta={"error": code})
            log.update(verdict=verdict, review_status="completed")
            return ToolResponse.ok("复核完成。", {"role": role, "verdict": verdict, "evidence_ref": task.evidence_ref})


def warehouse_receipt(turn, event):
    """在结果仓调用现场保留不可变关联。返回给客户端的 Trace 不能单独充当授权。"""
    facts = event.get("result_facts") or {}
    return (turn.approval_ref, turn.trace_id, event.get("tool_call_id"), turn.scope_ref,
            turn.arguments.get("cross_id"), event.get("batch_id"), facts.get("program"),
            tuple(facts.get("greens", ())))


def _bind(role, model, turn, reply, deadline, token_budget):
    name = turn.tool
    trace = reply.get("meta", {}).get("trace", {})
    approved = [s for s in (turn.confirmed or {}).get("steps", ()) if s["tool"] == name]
    matches = [s for s in trace.get("steps", ()) if s["name"] == "tool"
               and s.get("tool_call_id") == turn.tool_call_id]
    data = reply.get("data") or {}
    if (turn.route.get("mode") != "confirmed" or turn.approved_until is None
            or not turn.trace_id or trace.get("query_trace_id") != turn.trace_id
            or not re.fullmatch("[a-f0-9]{32}", turn.tool_call_id or "")
            or len(approved) != 1 or len(matches) != 1 or not approved[0]["arguments"].get("cross_id")):
        raise _Stopped("scope")
    event = matches[0]
    if (event.get("tool") != name or event.get("status") != "ok" or reply.get("status") != "ok"
            or not event.get("result_status") or event["result_status"] != data.get("status")
            or event.get("arguments") != turn.arguments
            or any(turn.arguments.get(k) != v for k, v in approved[0]["arguments"].items())):
        raise _Stopped("scope")
    if type(token_budget) is not int or token_budget < 1 or not isfinite(deadline):
        raise ValueError
    source = None
    facts = result_facts(data)
    if name == GENERATED and (turn.review_receipt != warehouse_receipt(turn, event)
                              or turn.scope_ref != turn.confirmed["request"].get("scope_ref")
                              or event.get("batch_id") != data.get("batch_id")):
        raise _Stopped("scope")
    if name == GENERATED and data["status"] == "published":
        # 复核只承认结果仓的 plan。混合发送或上报字段时，不猜测事实来源。
        if (not isinstance(data.get("plan"), dict) or "sent" in data or "report" in data
                or turn.arguments != approved[0]["arguments"]):
            raise _Stopped("scope")
        facts = result_facts({"plan": data["plan"]})
        source = (data.get("sources") or {}).get("plan")
        if (source != "result_warehouse" or event["sources"].get("plan") != source
                or data.get("cross_id") != turn.arguments["cross_id"]
                or not data.get("batch_id")
                or event.get("result_facts") != facts
                or not facts.keys() >= {"program", "greens"}):
            raise _Stopped("scope")
    args = {k: tuple(v) if isinstance(v, list) else v for k, v in turn.arguments.items()}
    return ReviewTask(role, ROLES[role][0], name, MappingProxyType(args), event["result_status"],
                      f"{turn.trace_id}/{turn.tool_call_id}", model, min(deadline, turn.approved_until),
                      token_budget, _facts(facts), _facts(answer_facts(reply["summary"])), source, turn.scope_ref)


def _authorize(run):
    from .ops_plan import build

    turn = run.turn
    if turn.approved_until is None or monotonic() >= turn.approved_until:
        raise _Stopped("expired")
    if not turn.approval_ref or turn.approval_ref != run.approval_ref:
        raise _Stopped("scope")
    try:
        # 独立登录会缓存请求初始目录，派发和交付时须向原主体的后端复核。
        revalidate = getattr(run.host.backend, "revalidate_scope", None)
        if revalidate and revalidate(turn.scope_ref) is not True:
            raise PermissionError
        checked = build(run.host, run.plan["request"])
    except (ValueError, TypeError, KeyError, OverflowError, OSError):
        raise _Stopped("scope") from None
    if (checked != run.plan or checked != run.turn.confirmed
            or checked["request"].get("scope_ref") != run.turn.scope_ref):
        raise _Stopped("scope")


async def _judge(policy, run, task):
    instructions = prompt("single_review")
    payload = {"facts": dict(task.facts), "claim": dict(task.claim)}
    call = dict(invoked=False, network_attempted=False)

    def invoke():
        # 计数器可能是模型服务的 /tokenize。没有权限时连计数请求也不能包含证据。
        _authorize(run)
        used = policy.count_tokens(run.messages(instructions, payload))
        if type(used) is not int or not 0 < used < task.token_budget:
            raise _Stopped("budget")
        # 等待线程、计算模板长度期间也可能撤权。在发起推理前使用原请求上下文核验。
        _authorize(run)
        return run.invoke(policy.gateway, instructions, payload, call, deadline=task.deadline,
                          max_tokens=min(64, task.token_budget - used))

    with step("model.review", degradation="use_tool_result") as event:
        try:
            future = _WORKERS.submit(copy_context().run, invoke)
            result = await asyncio.wrap_future(future)
        except asyncio.CancelledError:
            event.update(status="timeout", error="TimeoutError")
            raise
        finally:
            event.update(call)
        if (not isinstance(result, dict) or set(result) != {"verdict"}
                or result["verdict"] not in _VERDICTS):
            event["action_error"] = "invalid_object"
            raise _Stopped("invalid")
        usage = call.get("usage") or {}
        if max(usage.get("total_tokens", 0),
               usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0)) > task.token_budget:
            raise _Stopped("budget")
        event["degradation"] = None
    return result["verdict"]


def _review(policy: ReviewPolicy, run, reply, trace):
    """同步 HTTP 入口每次认领至多委派一次。复核信息独立返回，不回写工具答案。"""
    def skip(reason):
        with step("specialist", role=_SINGLE, tool=GENERATED, status="skipped", review_status=reason):
            return {"status": reason}

    if (len(run.steps) != 1 or run.steps[0]["tool"] != GENERATED
            or not run.plan.get("cross_id") or (reply.get("data") or {}).get("status") != "published"):
        return skip("not_applicable")
    if not run.turn.approved_until or monotonic() >= run.turn.approved_until:
        return skip("expired")
    if (type(policy.token_budget) is not int or policy.token_budget <= 0
            or type(policy.timeout) not in (int, float) or not isfinite(policy.timeout)
            or policy.timeout <= 0 or run.deadline <= monotonic()):
        return skip("budget")
    if not policy.gateway or not policy.gateway.enabled or model_label(policy.gateway.model) == "unknown":
        return skip("unavailable")

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        return skip("unavailable")  # 同步宿主不嵌套启动事件循环。

    async def judge(task):
        return await _judge(policy, run, task)

    specialists = Specialists(run.host.registry)
    specialists.register(_SINGLE, tools=[GENERATED], model=policy.gateway.model, handler=judge)
    bound = {**reply, "meta": {"trace": trace}}
    result = asyncio.run(specialists.review(
        _SINGLE, run.turn, bound, deadline=min(run.deadline, monotonic() + policy.timeout),
        token_budget=policy.token_budget,
    ))
    if result.status != "ok":
        error = result.meta["error"]
        return {"status": "unavailable" if error == "failed" else error}
    return {"status": "completed", **result.data}


def review_latest(policy: ReviewPolicy, run, reply, trace):
    """模型失败也要复核访问权。核权失败时返回无业务证据的错误，不能退回原答。"""
    review = _review(policy, run, reply, trace)
    if review["status"] != "not_applicable":
        turn = run.turn
        try:
            if not turn.approved_until or monotonic() >= turn.approved_until:
                raise _Stopped("expired")
            timeout = policy.timeout if type(policy.timeout) in (int, float) and policy.timeout > 0 else 1
            remaining = min(timeout, run.deadline - monotonic(), turn.approved_until - monotonic())
            if remaining <= 0:
                raise TimeoutError
            _WORKERS.submit(copy_context().run, _authorize, run).result(timeout=remaining)
            if monotonic() >= turn.approved_until:
                raise _Stopped("expired")
        except (_Stopped, TimeoutError) as error:
            reason = "timeout" if isinstance(error, TimeoutError) else str(error)
            # 即使工具或模型曾成功，撤权后也不交付批次、路口、参数、引用、事实或判词。
            allowed = {"name", "status", "step_id", "parent_step_id", "elapsed_ms", "invoked",
                       "network_attempted", "usage"}
            for event in trace["steps"]:
                for key in event.keys() - allowed:
                    del event[key]
            turn.arguments, turn.tool, turn.scope_ref, turn.review_receipt = {}, None, None, None
            return ToolResponse.error("本次确认已失效或无法核实，请重新确认查询。",
                                      meta={"review": {"status": reason}, "stop_reason": "approval_invalid"}).to_dict()
    reply["meta"]["review"] = review
    return reply
