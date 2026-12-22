"""本机调试面板只保留已绑定用户的结构化步骤，不保存提问、回答或文件内容。"""

from collections import deque
from datetime import datetime
from hashlib import sha256
import json
import re
from math import ceil
from pathlib import Path
from threading import Lock

from models.usage import BEIJING

from .ops_prompts import TIMING_SKILL
from .ops_routing import DIAGNOSTICS

STEP_FIELDS = (
    "name", "status", "elapsed_ms", "mode", "planner", "model", "role", "http_status",
    "network_attempted", "breaker_state", "probe", "error", "action_error", "degradation",
    "result_status", "stop_reason", "completion", "summary_source", "run_status", "table_updated",
    "requires_chronological_rebuild", "source_count", "lookup_modes", "kind",
)


def _evaluation(path: Path):
    try:
        if not path.is_file():
            return {"status": "missing"}
        if path.stat().st_size > 8 * 1024**2:
            raise ValueError
        report = json.loads(path.read_bytes())
        stats = report["stats"]
        metrics = {}
        for key in ("correct", "unsupported_cause", "tool_choice", "grounded_summary"):
            pair = stats[key]
            if not isinstance(pair, list) or len(pair) != 2 or any(type(v) is not int for v in pair) or not 0 <= pair[0] <= pair[1]:
                raise ValueError
            metrics[key] = pair
        return dict(status="ok", **metrics, live=report["real_model_evaluated"] is True,
                    code=str(report["code"])[:12], dataset=str(report["dataset_sha256"])[:12],
                    modified=report.get("working_diff_sha256") not in (None, "", sha256(b"").hexdigest()),
                    regressions=len(report["regressions"]), comparable=bool(report.get("comparable_previous")))
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return {"status": "invalid"}


def _identifier(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) else None


def _step_summary(event):
    row = {k: event[k] for k in STEP_FIELDS if k in event and isinstance(event[k], (str, int, float, type(None)))}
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
    return row


class OpsMonitor:
    def __init__(self, evaluation_dir=None):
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
            degraded=final.get("completion") == "partial" or any(
                s["status"] in ("skipped", "failed", "timeout") or s.get("degradation") for s in steps
            ),
            steps=steps,
        )
        with self._lock:
            self._rows.appendleft((scope, row))

    def snapshot(self, scope):
        with self._lock:
            rows = [row for owner, row in self._rows if scope == owner]
        elapsed = sorted(row["elapsed_ms"] for row in rows)
        reports = {}
        if self._reports:
            for suite in ("", "loop", "multi"):
                folder = self._reports / suite
                prefix = suite + "_" if suite else ""
                reports[prefix + "offline"] = _evaluation(folder / "latest.json")
                reports[prefix + "live"] = _evaluation(folder / "live" / "latest.json")
        return dict(
            capacity=self._rows.maxlen, traces=rows, evaluations=reports,
            stats=dict(queries=len(rows), degraded=sum(row["degraded"] for row in rows),
                       p95_ms=elapsed[ceil(.95 * len(rows)) - 1] if rows else None,
                       known_tokens=sum(r["tokens"] for r in rows if r["tokens"] is not None),
                       missing_tokens=sum(r["tokens"] is None for r in rows)),
        )
