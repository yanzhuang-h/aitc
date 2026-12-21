"""每次运维查询独立的观测上下文，只接受摘要字段。"""

from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
import re
import os
from time import perf_counter

from models.usage import TOKEN_KEYS, model_stage, query_id, token_totals

from .endpoint_breaker import CircuitOpen

_current = ContextVar("ops_trace", default=None)


def _model_usage(steps):
    """逐字段核算。零调用为零，已调用但缺值为未知，不用部分和代替总量。"""
    stages = [s for s in steps if s["name"].startswith("model.")]
    calls = [s for s in stages if s.get("invoked")]
    totals = {
        "calls": len(calls),
        "network_attempts": sum(bool(s.get("network_attempted")) for s in calls),
        "skipped": len(stages) - len(calls),
    }
    totals.update(token_totals(calls))
    return totals


def failure(error):
    cause = type(error).__name__
    if isinstance(error, CircuitOpen):
        return {"status": "skipped", "error": cause, "detail": cause}
    return {
        "status": "timeout" if "timeout" in cause.lower() else "failed",
        "error": cause,
        "detail": str(error)
        if isinstance(error, ValueError)
        and str(error) in ("unknown_or_unclear_tool", "invalid_summary_selection")
        else cause,
    }


@contextmanager
def _observations(trace):
    """导出器退出失败只标记观测异常，保留原查询结果或业务异常。"""
    stack = ExitStack()
    try:
        yield stack
    finally:
        try:
            stack.close()
        except Exception:
            trace["export_status"] = "unavailable"


@contextmanager
def query_trace(case_id=None):
    value = {"query_trace_id": query_id(), "case_id": case_id, "steps": []}
    client = root = None
    with _observations(value) as stack:
        if os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY"):
            try:
                from langfuse import get_client

                client = get_client()
                root = stack.enter_context(
                    client.start_as_current_observation(
                        name="aitc.ops.query",
                        as_type="agent",
                        trace_context={"trace_id": value["query_trace_id"]},
                        metadata={"case_id": case_id},
                    )
                )
            except Exception:
                client = None
                value["export_status"] = "unavailable"
        key = _current.set((value, client))
        started = perf_counter()
        try:
            yield value
        finally:
            _current.reset(key)
            value["elapsed_ms"] = round((perf_counter() - started) * 1000, 3)
            value["model_usage"] = _model_usage(value["steps"])
            if root is not None:
                try:
                    # 整轮只放元数据，实际用量记在各次 generation，避免重复累计。
                    root.update(metadata={"model_usage": value["model_usage"], "case_id": case_id})
                except Exception:
                    value["export_status"] = "unavailable"


@contextmanager
def step(name, **fields):
    if "arguments" in fields:
        a = fields["arguments"]
        fields["arguments"] = {
            k: v
            for k, v in a.items()
            if (
                k in ("cross_id", "date", "time", "batch_id", "kind", "archive_end")
                and isinstance(v, str)
                and re.fullmatch(r"[a-zA-Z0-9:-]{1,128}", v)
                or k == "review_id" and isinstance(v, str)
                and re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}", v) and ".." not in v
                or k == "all_roads" and type(v) is bool
                or k == "observation_id"
                and isinstance(v, str)
                and re.fullmatch(r"(?:[0-9a-f]{32}|[0-9-]{10}_flow\.txt#L[0-9]{1,12})", v)
                or k == "platform_greens"
                and isinstance(v, list)
                and len(v) <= 10
                and all(type(i) is int for i in v)
            )
        }
    event = {"name": name, "status": "ok", **fields}
    active = _current.get()
    if not active:
        yield event
        return
    trace, client = active
    trace["steps"].append(event)
    started = perf_counter()
    with _observations(trace) as stack:
        observation = None
        if client:
            try:
                observation = stack.enter_context(
                    client.start_as_current_observation(
                        name=name,
                        as_type="generation"
                        if name.startswith("model.")
                        else "tool"
                        if name == "tool"
                        else "span",
                        metadata=fields,
                    )
                )
            except Exception:
                trace["export_status"] = "unavailable"
        try:
            with model_stage(name, event) if name.startswith("model.") else nullcontext():
                try:
                    yield event
                except Exception as exc:
                    event.update(failure(exc))
                    raise
        finally:
            event["elapsed_ms"] = round((perf_counter() - started) * 1000, 3)
            if observation:
                try:
                    args = {"metadata": dict(event), "status_message": event["status"]}
                    if name.startswith("model."):
                        args["model"] = event.get("model")
                        if event.get("usage"):
                            args["usage_details"] = {TOKEN_KEYS[k]: v for k, v in event["usage"].items()}
                    observation.update(**args)
                except Exception:
                    trace["export_status"] = "unavailable"
