"""模型用量日记。北京时间按完成时间统计，原始请求、响应和密钥不落盘。"""

from collections import Counter, defaultdict
from datetime import datetime, timedelta
from math import ceil
from pathlib import Path
import re
from threading import Lock
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .usage import BEIJING, reported_usage, safe_response_id, token_totals


class _Entry(BaseModel):
    """读写使用同一字段白名单，损坏记录不能直接透传给调用方。"""

    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    query_trace_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    call_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    intent: Literal["ops_query", "agent.tools", "agent.signal_timing", "control_process", "other"]
    stage: Literal["model.select", "model.summary", "model.review", "model.explain", "model.invoke"]
    attempt: int = Field(ge=0)
    started_at: str | None = None
    completed_at: str
    elapsed_ms: float | None = Field(ge=0)
    provider: Literal["qwen", "deepseek"]
    model: str = Field(pattern=r"^[a-zA-Z0-9_.-][a-zA-Z0-9._/-]{0,127}$")
    endpoint_id: str = Field(pattern=r"^ep-[a-f0-9]{20}$")
    status: Literal["ok", "failed", "invalid_response", "timeout", "skipped"]
    error: str | None = Field(default=None, pattern=r"^(http_\d{3}|transport|invalid_response|invalid_action|timeout|cooldown|probe_in_flight)$")
    action_error: Literal[
        "invalid_json", "invalid_object", "multiple_actions", "unexpected_field",
        "invalid_use_summary", "invalid_order", "invalid_next", "unknown_tool",
    ] | None = None
    server_response_id: str | None = None
    http_status: int | None = Field(default=None, ge=100, le=599)
    finish_reason: Literal["stop", "length", "content_filter", "tool_calls", "function_call"] | None = None
    usage: dict[str, int] | None
    cached_tokens: int | None = Field(default=None, ge=0)
    role: Literal["primary", "backup"] = "primary"
    probe: bool = False
    degradation: Literal["clarify", "try_backup", "use_tool_result"] | None = None

    @model_validator(mode="after")
    def validate_event(self):
        self.completed_at = _time(self.completed_at).isoformat(timespec="microseconds")
        if self.started_at is not None:
            self.started_at = _time(self.started_at).isoformat(timespec="microseconds")
        skipped = self.status == "skipped"
        if (self.elapsed_ms is None) != skipped or (self.attempt == 0) != skipped:
            raise ValueError("跳过记录不能计作实际调用")
        if self.server_response_id != safe_response_id(self.server_response_id):
            raise ValueError("无效的服务端响应标识")
        if skipped and (self.server_response_id is not None or self.http_status is not None):
            raise ValueError("跳过记录不能带服务端回执")
        if reported_usage(self.usage) != self.usage or (skipped and self.usage):
            raise ValueError("无效用量字段")
        return self


_FILTERS = {"role", "provider", "model", "stage", "intent", "status", "query_trace_id", "call_id", "endpoint_id",
            "server_response_id", "action_error"}
_BUCKET = {"minute": timedelta(minutes=1), "hour": timedelta(hours=1), "day": timedelta(days=1)}


def _time(value):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:\d{2})?)?", value):
        raise ValueError("时间请使用 ISO 8601，未写时区按北京时间")
    try:
        dt = datetime.fromisoformat(value)
        return dt.replace(tzinfo=BEIJING) if dt.tzinfo is None else dt.astimezone(BEIJING)
    except (ValueError, OverflowError):
        raise ValueError("时间请使用 ISO 8601，未写时区按北京时间") from None


def _stats(rows, seconds):
    calls = [r for r in rows if r["status"] != "skipped"]
    n = len(calls)
    durations = sorted(r["elapsed_ms"] for r in calls)
    ok = sum(r["status"] == "ok" for r in calls)
    cache = [r["cached_tokens"] for r in calls if r["cached_tokens"] is not None]
    return {
        "backup_calls": sum(r["role"] == "backup" for r in calls),
        "calls": n, "skipped": len(rows) - n, "ok": ok, "failed": n - ok,
        "success_rate": round(ok / n, 6) if n else None,
        "timeouts": sum(r["status"] == "timeout" for r in calls),
        "errors": dict(Counter(r["error"] for r in calls if r["error"])),
        "action_errors": dict(Counter(r["action_error"] for r in calls if r["action_error"])),
        "retries": sum(r["attempt"] > 1 for r in calls),
        "probes": sum(r["probe"] for r in calls),
        "degradations": dict(Counter(r["degradation"] for r in rows if r["degradation"])),
        "completed_qps": round(n / seconds, 6),
        "latency_ms": {
            "mean": round(sum(durations) / n, 3), "max": durations[-1],
            **{f"p{q}": durations[ceil(q * n / 100) - 1] for q in (50, 95, 99)},
        } if n else None,
        "cached_tokens": sum(cache) if len(cache) == n else None, **token_totals(calls),
    }


class ModelUsageLog:
    """按日追加小型 JSONL 文件，不在业务锁内扫描。不会删除旧记录。"""

    def __init__(self, directory):
        self.directory = Path(directory)
        self._lock = Lock()
        self._failed_writes = 0
        self._latest = datetime.min.replace(tzinfo=BEIJING)

    def _path(self, day):
        return self.directory / f"{day.isoformat()}.jsonl"

    def append(self, row):
        with self._lock:
            try:
                entry = _Entry.model_validate(row)
                line = entry.model_dump_json().encode() + b"\n"
                self.directory.mkdir(parents=True, exist_ok=True)
                completed = datetime.fromisoformat(entry.completed_at)
                with self._path(completed.date()).open("ab") as out:
                    out.write(line)
                self._latest = max(self._latest, completed)
            except (ValueError, OSError):
                self._failed_writes += 1
                raise

    def query(self, params, *, details):
        allowed = {"limit", "offset"} if details else {"bucket"}
        if params.keys() - (_FILTERS | allowed | {"start", "end"}):
            raise ValueError("不支持的查询参数")
        # 时钟可能回拨。未指定截止时间时覆盖已成功写入的记录，明确指定的右开边界不可移动。
        now = datetime.now(BEIJING)
        end = _time(params["end"]) if "end" in params else now
        adjusted = False
        if "end" not in params:
            with self._lock:
                if self._latest >= end:
                    end = self._latest + timedelta(microseconds=1)
                    adjusted = True
        try:
            start = _time(params["start"]) if "start" in params else end - timedelta(days=1)
        except OverflowError:
            raise ValueError("查询时间超出范围") from None
        bucket = params.get("bucket", "hour")
        if bucket not in _BUCKET:
            raise ValueError("bucket 仅支持 minute、hour 或 day")
        span = end - start
        if not timedelta(0) < span <= timedelta(days=31) or (bucket == "minute" and span > timedelta(days=1)):
            raise ValueError("开始须早于结束，最长 31 天，分钟统计最长 24 小时")
        try:
            limit, offset = int(params.get("limit", "50")), int(params.get("offset", "0"))
            if not 1 <= limit <= 100 or offset < 0:
                raise ValueError
        except ValueError:
            raise ValueError("limit 仅支持 1 至 100，offset 为非负整数") from None
        filters = {k: params[k] for k in _FILTERS & params.keys()}
        rows, missing, bad, duplicates = self._read(start, end, filters)
        result = {
            "status": "partial" if missing or bad or duplicates or self._failed_writes else "ok",
            "time_field": "completed_at", "end_adjusted": adjusted,
            "start": start.isoformat(), "end": end.isoformat(),
            "missing_days": missing, "invalid_rows": bad, "duplicate_rows": duplicates,
            "process_write_errors": self._failed_writes,
            "count": len(rows),
        }
        if details:
            rows.sort(key=lambda r: (r["completed_at"], r["call_id"]), reverse=True)
            result.update(calls=rows[offset:offset + limit], has_more=offset + limit < len(rows))
        else:
            groups = defaultdict(list)
            for row in rows:
                at = _time(row["completed_at"])
                floor = at.replace(second=0, microsecond=0)
                if bucket != "minute":
                    floor = floor.replace(minute=0)
                if bucket == "day":
                    floor = floor.replace(hour=0)
                groups[floor].append(row)
            result.update(bucket=bucket, total=_stats(rows, span.total_seconds()), buckets=[])
            for at, entries in sorted(groups.items()):
                seconds = (min(end - at, _BUCKET[bucket]) - max(start - at, timedelta())).total_seconds()
                result["buckets"].append({"start": at.isoformat(), **_stats(entries, seconds)})
        return result

    def _read(self, start, end, filters):
        rows, missing, bad, duplicates = [], [], 0, 0
        seen = set()
        last = (end - timedelta(microseconds=1)).date()
        for i in range((last - start.date()).days + 1):
            day = start.date() + timedelta(days=i)
            try:
                source = self._path(day).open("rb")
            except FileNotFoundError:
                missing.append(day.isoformat())
                continue
            with source:
                for line in source:
                    try:
                        row = _Entry.model_validate_json(line).model_dump()
                        at = datetime.fromisoformat(row["completed_at"])
                        if at.date() != day:
                            raise ValueError
                    except ValueError:
                        bad += 1
                        continue
                    if start <= at < end and all(row[k] == v for k, v in filters.items()):
                        if row["call_id"] in seen:
                            duplicates += 1
                            continue
                        seen.add(row["call_id"])
                        if len(rows) >= 20000:
                            raise ValueError("匹配超过 20000 条，请缩小时间范围或增加筛选条件")
                        rows.append(row)
        return rows, missing, bad, duplicates
