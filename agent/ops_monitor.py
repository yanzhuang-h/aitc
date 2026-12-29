"""本机调试面板只保留已绑定用户的结构化步骤，不保存提问、回答或文件内容。"""

from collections import deque
from datetime import datetime
from hashlib import sha256
import json
import re
from math import ceil
from pathlib import Path
from threading import Lock

from .models.usage import BEIJING

from . import ops_metrics, ops_reports
from .ops_projection import _FAILURES, _match, _step
from .ops_prompts import TIMING_SKILL
from .ops_routing import DIAGNOSTICS

STEP_FIELDS = (
    "name", "status", "elapsed_ms", "mode", "planner", "model", "role", "http_status",
    "network_attempted", "breaker_state", "probe", "error", "action_error", "degradation",
    "result_status", "stop_reason", "completion", "summary_source", "run_status", "table_updated",
    "requires_chronological_rebuild", "source_count", "lookup_modes", "kind",
)


def _evaluation(root: Path, *parts):
    try:
        report = json.loads(ops_reports._read(root, *parts))
        stats = report["stats"]
        metrics = {}
        for key in ("correct", "unsupported_cause", "tool_choice", "grounded_summary"):
            pair = stats[key]
            if not isinstance(pair, list) or len(pair) != 2 or any(type(v) is not int for v in pair) or not 0 <= pair[0] <= pair[1]:
                raise ValueError
            metrics[key] = pair
        return dict(status="ok", **metrics, live=report["real_model_evaluated"] is True,
                    code=(_match(report["code"], "[a-f0-9]{6,64}") or "")[:12],
                    dataset=(_match(report["dataset_sha256"], "[a-f0-9]{6,64}") or "")[:12],
                    modified=report.get("working_diff_sha256") not in (None, "", sha256(b"").hexdigest()),
                    regressions=len(report["regressions"]), comparable=bool(report.get("comparable_previous")))
    except FileNotFoundError:
        return {"status": "missing"}
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return {"status": "invalid"}


def _identifier(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) else None


def _step_summary(event):
    if event["name"] in ("specialist", "model.review"):
        safe = _step(event)
        safe["name"] = safe.pop("stage")
        return safe
    row = {k: event[k] for k in STEP_FIELDS if k in event and isinstance(event[k], (str, int, float, type(None)))}
    for key in ("error", "action_error"):
        if row.get(key) not in _FAILURES:
            row.pop(key, None)
    if not _match(row.get("model"), r"(?:Qwen|qwen|deepseek|DeepSeek|stub)[-._a-zA-Z0-9]{0,48}"):
        row.pop("model", None)
    if event["name"] == "route" and event.get("mode") == "resume":
        previous = event.get("resumed_from")
        if isinstance(previous, str) and re.fullmatch(r"[0-9a-f]{32}", previous):
            row["resumed_from"] = previous
    if event["name"] == "approval":
        origin = event.get("planned_from")
        if isinstance(origin, str) and re.fullmatch(r"[0-9a-f]{32}", origin):
            row["planned_from"] = origin
    if event["name"] in ("proposal", "approval", "model.select") and isinstance(event.get("goals"), list):
        row["goals"] = [n for n in event["goals"] if isinstance(n, str) and n in DIAGNOSTICS]
    tool = event.get("tool")
    if isinstance(tool, str) and tool in DIAGNOSTICS:
        row["tool"] = tool
    if event["name"] == "tool":
        # 只展示工具实际返回的定位信息，不能拿请求参数中的批次作证。
        for key in ("tool_call_id", "batch_id", "decision_trace_id"):
            if value := _identifier(event.get(key)):
                row[key] = value
    if event["name"] in ("model.select", "model.summary"):
        digest = event.get("prompt_sha256")
        if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest):
            row["prompt_sha256"] = digest
    if event["name"] == "model.summary":
        if event.get("skill") == TIMING_SKILL:
            row["skill"] = TIMING_SKILL
            if event.get("skill_section") in ("decision", "learning", "wave"):
                row["skill_section"] = event["skill_section"]
        elif event.get("skill_status") == "unavailable":
            row["skill_status"] = "unavailable"
        if event.get("action") in ("next", "order", "use_summary"):
            row["action"] = event["action"]
    if event.get("response_format") in ("prompt", "json_schema"):
        row["response_format"] = event["response_format"]
    if event.get("step_id"):
        safe = _step(event)
        for k in ("step_id", "parent_step_id", "started_at", "completed_at", "failure_type", "id_status",
                  "call_id", "server_response_id", "reference", "usage", "result_state", "execution", "source"):
            if safe.get(k) is not None:
                row[k] = safe[k]
        if safe.get("arguments"):
            row["bound"] = safe["arguments"]
        if safe.get("evidence"):
            row["evidence"] = safe["evidence"]
    return row


# 受控索引和报告仍是外部输入。读取或格式失败不应改变查询服务的可用性。
_INVALID = (ValueError, OSError, TypeError, KeyError, RuntimeError, AttributeError, IndexError, OverflowError)


class OpsMonitor:
    def __init__(self, evaluation_dir=None, *, legacy_owner=None):
        self._legacy_owner = legacy_owner
        self._rows = deque(maxlen=200)
        self._lock = Lock()
        self._reports = Path(evaluation_dir) if evaluation_dir else None

    def record(self, scope, reply):
        meta = reply.get("meta") or {}
        trace = meta.get("trace")
        if not trace or not trace.get("steps"):
            return
        steps = [_step_summary(s) for s in trace["steps"]]
        final = trace["steps"][-1]
        pending = final.get("pending_tools")
        if pending is None and final.get("completion") == "partial" and meta.get("pending_tool"):
            pending = [meta["pending_tool"]]  # 旧版只在回复元数据中标明首项。
        if isinstance(pending, list):
            steps[-1]["pending_tools"] = [t for t in pending if isinstance(t, str) and t in DIAGNOSTICS]
        usage = trace.get("model_usage", {})
        row = dict(
            at=datetime.now(BEIJING).isoformat(timespec="seconds"),
            query_trace_id=trace["query_trace_id"], elapsed_ms=trace["elapsed_ms"],
            cross_id=final.get("cross_id"), batch_id=_identifier(final.get("batch_id")),
            decision_trace_id=_identifier(final.get("decision_trace_id")),
            result=final.get("result_status"), summary_source=final.get("summary_source") or meta.get("summary_source"),
            memory_state=(meta.get("memory") or {}).get("state"),
            tools=[s["tool"] for s in steps if s["name"] == "tool" and "tool" in s],
            calls=usage.get("calls"), tokens=usage.get("total_tokens"),
            known_tokens=usage.get("known_total_tokens", usage.get("total_tokens")),
            degraded=final.get("completion") == "partial" or any(
                s["status"] in ("skipped", "failed", "timeout") or s.get("degradation")
                or (s["name"] == "specialist" and s["status"] == "rejected")
                for s in steps if s.get("review_status") not in ("disabled", "not_applicable")
            ),
            steps=steps,
        )
        with self._lock:
            self._rows.appendleft((scope, row))

    def inspect(self, scope, params):
        if (set(params) - {"run", "against", "case"} or not _match(params.get("run"), ops_reports.KEY)
                or "against" in params and not _match(params["against"], ops_reports.KEY)
                or "case" in params and not _match(params["case"], ops_reports.CASE)):
            raise ValueError("无效筛选")
        # 每次读取明细和比较时都重新核对作用域，不能相信上次列表或前端筛选。
        try:
            allowed = ops_reports.index(self._reports, scope)
            current = ops_reports.load(self._reports, allowed[params["run"]])
            result = {"current": self._view(current, params.get("case"))}
            if "against" in params:
                base = ops_reports.load(self._reports, allowed[params["against"]])
                result["baseline"] = self._view(base, params.get("case"))
                result["comparison"] = ops_metrics.compare(base, current)
            return result
        except _INVALID:
            raise LookupError("评测不可用") from None

    @staticmethod
    def _view(run, case_id):
        view = {k: v for k, v in run.items() if k != "cases"}
        view["metrics"] = ops_metrics.summarize(run)
        view["cases"] = [dict(id=c["id"], suite=c["suite"], passed=c["scores"]["passed"], mode=c["mode"])
                         for c in run["cases"]]
        if case_id:
            view["detail"] = next((c for c in run["cases"] if c["id"] == case_id), None)
        return view

    def snapshot(self, scope):
        with self._lock:
            rows = [row for owner, row in self._rows if scope == owner]
        elapsed = sorted(row["elapsed_ms"] for row in rows)
        reports = {}
        try:
            runs = list(ops_reports.index(self._reports, scope).values())
        except _INVALID:
            runs = []
        if self._reports and scope and scope == self._legacy_owner:
            for suite in ("", "loop", "multi"):
                parts = (suite,) if suite else ()
                prefix = suite + "_" if suite else ""
                reports[prefix + "offline"] = _evaluation(self._reports, *parts, "latest.json")
                reports[prefix + "live"] = _evaluation(self._reports, *parts, "live", "latest.json")
        return dict(
            capacity=self._rows.maxlen, traces=rows, evaluations=reports, runs=runs,
            stats=dict(queries=len(rows), degraded=sum(row["degraded"] for row in rows),
                       p95_ms=elapsed[ceil(.95 * len(rows)) - 1] if rows else None,
                       known_tokens=sum(r["known_tokens"] or 0 for r in rows),
                       missing_tokens=sum(r["tokens"] is None for r in rows)),
        )
