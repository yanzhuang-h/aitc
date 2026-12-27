"""推理调用的请求级上下文。只收集计量字段，不保留提示词和回答。"""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import logging
import re
from threading import Lock
from time import perf_counter
from urllib.parse import urlsplit
from uuid import uuid4

from .errors import is_transport_timeout

BEIJING = timezone(timedelta(hours=8))
TOKEN_KEYS = {"prompt_tokens": "input", "completion_tokens": "output", "total_tokens": "total"}
_run = ContextVar("model_usage_run", default=None)
_stage = ContextVar("model_usage_stage", default=None)


def endpoint_id(gateway):
    """端点标识与熔断器共用。主机、路径和密钥均不写入跟踪记录。"""
    url = gateway.base_url
    if not url:
        return None
    try:
        parts = urlsplit(url)
        port = parts.port or {"https": 443, "http": 80}.get(parts.scheme)
    except ValueError:
        # 非法 URL 由请求端处理，计量不改变传输异常。
        return "ep-" + sha256(url.encode()).hexdigest()[:20]
    identity = (parts.scheme.lower(), parts.hostname, port, parts.path.rstrip("/"))
    return "ep-" + sha256(repr(identity).encode()).hexdigest()[:20]


def model_label(value):
    if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.-][a-zA-Z0-9._/-]{0,127}", value):
        return value
    return "unknown"


def safe_response_id(value: object) -> str | None:
    """只接受推理服务常用的 chatcmpl 标识或 UUID，不记录任意响应文本。"""
    if isinstance(value, str) and re.fullmatch(
        r"chatcmpl-[A-Za-z0-9]{16,64}|(?:chatcmpl-)?[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}",
        value,
    ):
        return value
    return None


def reported_usage(raw):
    """账单字段损坏不影响查询，也不把缺失的用量估算成零。"""
    if not isinstance(raw, dict):
        return None
    return {key: raw[key] for key in TOKEN_KEYS if type(raw.get(key)) is int and raw[key] >= 0} or None


def token_totals(calls):
    totals = {}
    for key in TOKEN_KEYS:
        counts = [s["usage"][key] for s in calls if key in (s.get("usage") or {})]
        totals[key] = sum(counts) if len(counts) == len(calls) else None
        if key == "total_tokens":
            totals["known_total_tokens"] = sum(counts) if counts or not calls else None
            totals["missing_usage"] = len(calls) - len(counts)
    return totals


def query_id():
    run = _run.get()
    return run["id"] if run else uuid4().hex


@contextmanager
def capture_usage(store, intent):
    """同一问题的主备、续查、重试共享查询 ID。无持久化配置时不落盘。"""
    if store is None:
        yield
        return
    if intent not in ("ops_query", "agent.tools", "agent.signal_timing", "control_process"):
        intent = "other"
    key = _run.set({"id": uuid4().hex, "intent": intent, "store": store})
    try:
        yield
    finally:
        _run.reset(key)


def _save(run, row, trace_step=None):
    try:
        run["store"].append(row)
    except Exception as exc:
        # 观测故障不能阻断工具返回，且不将路径或原始异常发到接口。
        if trace_step is not None:
            trace_step["usage_log_status"] = "unavailable"
        logging.getLogger("models.usage").warning("模型用量记录失败 %s %s", run["id"], type(exc).__name__)


def _event(run, stage, attempt):
    return dict(query_trace_id=run["id"], call_id=uuid4().hex, intent=run["intent"],
                stage=stage, attempt=attempt, usage=None, cached_tokens=None)


def _now():
    return datetime.now(BEIJING).isoformat(timespec="microseconds")


@contextmanager
def model_stage(name, trace_step=None):
    """关联总控的最终语义校验与熔断结果。普通旧接口只标记调用环节。"""
    run = _run.get()
    if not run:
        yield
        return
    # 只读总控的模型步骤在同步调用后还会校验动作。旧接口和异步调用在发送线程直接记账。
    pending = [] if trace_step is not None else None
    # 复核在工作线程中执行。Trace 结束后才收到的回执单独落账，不再改动已交付的 Trace。
    lock = Lock()
    closed = False

    def collect(row):
        with lock:
            if not closed:
                pending.append(row)
                return
        row["degradation"] = trace_step.get("degradation")
        _save(run, row)

    key = _stage.set((name, collect if pending is not None else None))
    try:
        yield
    finally:
        _stage.reset(key)
        if pending is not None:
            with lock:
                closed = True
            if not pending and trace_step.get("skipped"):
                row = _event(run, name, 0)
                row.update(status="skipped", completed_at=_now(), elapsed_ms=None,
                           model=model_label(trace_step.get("model")), provider=trace_step.get("provider"),
                           endpoint_id=trace_step.get("endpoint_id"), error=trace_step["skipped"])
                pending.append(row)
            for row in pending:
                if row["status"] == "ok" and trace_step["status"] == "failed":
                    row.update(status="invalid_response", error="invalid_action")
                    if trace_step.get("action_error"):
                        row["action_error"] = trace_step["action_error"]
                row.update(probe=bool(trace_step.get("probe")), degradation=trace_step.get("degradation"),
                           role=trace_step.get("role", "primary"))
                _save(run, row, trace_step)
            if pending:
                # 一步可能多次尝试，Trace 的标识和状态必须来自同一次请求。
                last = pending[-1]
                for field in ("model", "usage", "call_id", "http_status", "server_response_id"):
                    if last.get(field) is not None:
                        trace_step[field] = last[field]


def response_fields(row, response):
    if row is None or not isinstance(response, dict):
        return
    identifier = safe_response_id(response.get("id"))
    if identifier is not None:
        row["server_response_id"] = identifier
    if response.get("model"):
        row["model"] = model_label(response["model"])
    usage = response.get("usage")
    row["usage"] = reported_usage(usage)
    if isinstance(usage, dict):
        details = usage.get("prompt_tokens_details")
        cached = details.get("cached_tokens") if isinstance(details, dict) else None
        if cached is None:
            cached = usage.get("prompt_cache_hit_tokens")
        if type(cached) is int and 0 <= cached <= (row["usage"] or {}).get("prompt_tokens", cached):
            row["cached_tokens"] = cached
    choices = response.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        reason = choices[0].get("finish_reason")
        if reason in ("stop", "length", "tool_calls", "content_filter", "function_call"):
            row["finish_reason"] = reason


@contextmanager
def model_attempt(client, number):
    """仅围绕一次 chat POST 计量。每次重试独立计时，不含等待退避或就绪检查。"""
    run = _run.get()
    if not run:
        yield None
        return
    name, collect = _stage.get() or ("model.invoke", None)
    row = _event(run, name, number)
    row.update(provider=client.api_style, model=model_label(client.model),
               endpoint_id=endpoint_id(client), started_at=_now(), status="ok")
    begin = perf_counter()
    try:
        yield row
    except Exception as exc:
        code = getattr(exc, "status_code", None)
        if is_transport_timeout(exc):
            row.update(status="timeout", error="timeout")
        elif isinstance(exc, ValueError):
            row.update(status="invalid_response", error="invalid_response")
        else:
            row.update(status="failed", error=f"http_{code}" if code else "transport")
        if code:
            row["http_status"] = code
        raise
    finally:
        row.update(completed_at=_now(), elapsed_ms=round((perf_counter() - begin) * 1000, 3))
        if collect is None:
            _save(run, row)
        else:
            collect(row)
