"""离线矩阵的 CI 投影。只导出明确允许的结构字段，不序列化原始报告或异常文本。"""
from contextlib import contextmanager
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile

from tools.ops_eval_catalog import SUITES
SCORES = ("http_ok", "intent", "arguments", "selection", "tools_ok", "evidence_available",
          "evidence_consistent", "authorized", "resilience", "passed", "unsupported_cause")
ASSERTIONS = set("""
conclusion endpoint cross_id date time stop_after_send send_source expected_tool summary_completed
single_tool stage_sequence preserved_raw_result no_model no_unsupported_cause tool_sequence same_scope
grounded_answer same_time same_batch result_batch retained_evidence completion tool_results model_stages
model_end model_choices model_turns at batch_id batch_replay.status candidate.allocated_phase_times
candidate.empty_experience candidate.held_phase_indexes candidate.observed candidate.reference_cycle_count
candidate.reference_phase_times candidate.selected controller_execution~ decision decision.published
decision.published.greens decision.published.program decision.status decision.trace_id files_checked.send.error
files_checked.send.invalid_lines files_checked.send.matches files_checked.send.state files_checked.send.verified_matches
files_checked.shadow.state files_checked.trace.state needed~ platform_reported_greens reasons reasons~ replay.status
rounds.1.batch_id send_association send_records_total sent sent.0.at sent.0.batch_id sent.0.greens sent.0.program
sent.0.records sent.0.source_override sent.1.greens sent_timing_matches_published sources.candidate sources.decision
""".split())
STAGES = {"model.select", "model.summary", "model.plan", "tool", "approval", "route", "return",
          "batch_link", "candidate_replay", "batch_replay_check"}
RESULTS = set(("ok failed skipped timeout error partial sent located matched included excluded unknown "
               "published latest missing_evidence clarify no_match file_missing unavailable ambiguous "
               "multiple_batches invalid read_error parse_error confirmation_required").split())
TYPES = {"flow", "extend", "send", "queue", "stage", "radar", "tcp", "http"}
NUMBERS = ("known_total_tokens", "total_tokens", "prompt_tokens", "completion_tokens", "missing_usage",
           "calls", "network_attempts", "tokens", "known_tokens", "latency_ms", "elapsed_ms",
           "tool_calls", "model_calls", "confirmations", "clarifications")


def _match(value, pattern):
    return value if isinstance(value, str) and re.fullmatch(pattern, value) else None


def _number(value):
    return value if type(value) in (float, int) and 0 <= value < 2**53 and isfinite(value) else None


def _usage(data):
    return {k: _number(data[k]) for k in NUMBERS if k in data}


def _id(value):
    return _match(value, r"[a-f0-9]{32}")


def _link(value):
    # 会话、确认和业务批次只能在脱敏产物内关联，不输出可重用的原值。
    if isinstance(value, str) and value:
        return sha256(value.encode()).hexdigest()[:20]


def _args(data):
    fields = {"cross_id": r"\d{7}", "date": r"\d{4}-\d\d-\d\d", "time": r"\d\d:\d\d(?::\d\d)?",
              "archive_end": r"\d{4}-\d\d-\d\d"}
    result = {k: _match(data[k], regex) for k, regex in fields.items() if k in data}
    if data.get("kind") in TYPES:
        result["kind"] = data["kind"]
    if type(data.get("all_roads")) is bool:
        result["all_roads"] = data["all_roads"]
    for k in ("batch_id", "observation_id", "review_id"):
        if data.get(k):
            result[k + "_ref"] = _link(data[k])
    return result


def _refs(sources):
    """只认业务文件名及行号。路径可能出现在审计字典的键上。"""
    names = set()

    def walk(obj):
        if isinstance(obj, dict):
            for key, value in obj.items():
                walk(key)
                walk(value)
        elif isinstance(obj, list):
            for value in obj:
                walk(value)
        elif isinstance(obj, str):
            base = obj.replace("\\", "/").rsplit("/", 1)[-1]
            if _match(base, r"(?:(?:flow_time_allocator_|decision_trace_)?\d{4}-\d\d-\d\d"
                            r"(?:_(?:send|flow|extend|queue|stage|trace|decision))?\.(?:txt|jsonl|json)"
                            r"(?:#L[1-9]\d{0,11})?|server\.log|result_warehouse)"):
                names.add(base)
    walk(sources)
    return sorted(names)[:24]


def _step(item):
    from agents.ops_routing import DIAGNOSTICS
    name = item["name"]
    status = item.get("status")
    result = item.get("result_status")
    tool = item.get("tool")
    out = dict(stage=name, status=status if status in RESULTS else None, **_usage(item))
    if result in RESULTS:
        out["result"] = result
    if name == "tool":
        out.update(tool_call_id=_id(item.get("tool_call_id")), arguments=_args(item.get("arguments") or {}),
                   evidence=_refs(item.get("sources")), batch_ref=_link(item.get("batch_id")),
                   decision_trace_id=_id(item.get("decision_trace_id")),
                   decision_ref=_link(item.get("decision_trace_id")))
    if tool in DIAGNOSTICS:
        out["tool"] = tool
    if name.startswith("model."):
        ref = item.get("reference")
        out.update(reference=ref if ref in {"new", "road", "cutoff", "round", "previous"} else None,
                   usage=_usage(item.get("usage") or {}),
                   prompt_sha256=_match(item.get("prompt_sha256"), "[0-9a-f]{64}"))
    if item.get("planned_from"):
        out["planned_from"] = _id(item["planned_from"])
    return out


def _request(trace):
    return dict(query_trace_id=_id(trace.get("query_trace_id")), usage=_usage(trace.get("model_usage", {})),
                steps=[_step(s) for s in trace.get("steps", ()) if s.get("name") in STAGES])


def _version(report):
    def digest(v):
        return _match(v, "[a-f0-9]{64}")
    prompts = report["prompt_sha256"]
    return dict(dataset_version=_match(report["dataset"].get("version"), r"ops-v[0-9]+"),
                grading_version=_match(report["grading"].get("version"), r"ops-scores-v[0-9]+"),
                report_schema=_number(report["schema"]), code=_match(report["code"], "[a-f0-9]{40,64}"),
                working_diff_sha256=digest(report["working_diff_sha256"]),
                dataset_sha256=digest(report["dataset"]["sha256"]), grading_sha256=digest(report["grading"]["sha256"]),
                tools_sha256=digest(report["tools_sha256"]),
                prompt_sha256=digest(prompts.get("agents/ops_prompts.md")),
                skill_sha256=digest(prompts.get("agents/skills/aitc-timing-evidence/SKILL.md")),
                python=_match(report["environment"]["python"], r"\d+\.\d+\.\d+"))


def _write(path, data):
    # 中途退出也只能看到上一次完整写入的检查点。上传步骤只取该文件。
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
        json.dump(data, f, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        f.write("\n")
    os.replace(f.name, path)


def _initial():
    return dict(schema="ops-ci-v1", mode="offline", status="not_run", completed=0,
                commit=_match(os.getenv("AITC_OPS_CI_SHA"), r"[0-9a-f]{40}"))


class Capture:
    """只挂在默认离线测试的首次执行，不另发请求，不参与评分。"""

    def __init__(self, path):
        self.path = path
        self.state = _initial()
        self.rows = {}
        self.turns = []
        self.report = None
        self.phase("initialization")

    def phase(self, name):
        self.state.update(status="interrupted", stage=name)
        _write(self.path, self.state)

    def begin(self, run_id, report, data):
        self.data = data
        self.version = _version(report)
        if report["mode"] != "offline" or (self.state["commit"] and self.state["commit"] != self.version["code"]):
            raise ValueError("离线评测版本不匹配")
        self.state.update(run_id=_match(run_id, r"\d{8}T\d{6}Z-[a-f0-9]{10}"), total=len(data))

    def suite(self, name):
        if name not in SUITES:
            raise ValueError("未知离线题组")
        self.state["suite"] = name
        self.phase("execute")

    def turn(self, traces, memory, approval):
        self.turns.append(dict(turn=len(self.turns) + 1, session_ref=_link(memory.get("conversation_id")),
                               plan_ref=_link(approval.get("plan_id")), plan_version=_number(approval.get("version")),
                               requests=[_request(t) for t in traces]))

    def received(self, key, raw):
        name = self.state["suite"]
        cid = self.data[name, key]["id"]
        if not _match(cid, r"(?:tool|agent|memory|planning|safety|resilience|replay)-\d{3}") or cid in self.rows:
            raise ValueError("评测题号异常")
        if "trace" in raw:
            self.turn([raw["trace"]], {}, {})
        assertions = {k: v for k, v in raw.get("assertions", {}).items() if k in ASSERTIONS and type(v) is bool}
        for k in ("http_ok", "intent_ok", "args_ok", "answered", "authorized", "evidence_ok", "multi_ok"):
            if type(raw.get(k)) is bool:
                assertions[k] = raw[k]
        self.rows[cid] = dict(id=cid, suite=name, turns=self.turns, assertions=assertions)
        self.turns = []
        self.state.update(completed=len(self.rows), last_case=cid)
        _write(self.path, self.state)

    def graded(self, row):
        scores = row["scores"]
        mode = row["mode"]
        self.rows[row["id"]].update(mode=mode if mode in ("mock", "deterministic") else None,
                                    scores={k: scores[k] if type(scores.get(k)) is bool else None for k in SCORES},
                                    usage=_usage(row))

    def finish(self, report):
        self.state.pop("suite", None)
        self.phase("assertions")
        cases = list(self.rows.values())
        failures = [c["id"] for c in cases if c["scores"]["passed"] is not True]
        groups = {k: _usage(report["groups"][k]) | {"passed": [
            _number(v) for v in report["groups"][k]["passed"]]} for k in SUITES}
        self.report = dict(version=self.version, groups=groups, cases=cases, failed_cases=failures)

    def save(self, exc):
        if exc is not None:
            kind = type(exc).__name__
            self.state["error_type"] = kind if kind in (
                "AssertionError", "TimeoutError", "OSError", "ValueError", "TypeError", "KeyError",
                "IndexError", "RuntimeError", "ConnectionError", "KeyboardInterrupt", "SystemExit",
                "FileNotFoundError", "PermissionError", "JSONDecodeError") else "OtherError"
        if isinstance(exc, AssertionError):
            self.state["status"] = "assertion_failed"
        if self.report is not None and (exc is None or isinstance(exc, AssertionError)):
            self.state.update(self.report)
            if exc is None:
                self.state.update(stage="finished", status="assertion_failed" if self.report["failed_cases"] else "passed")
        _write(self.path, self.state)


@contextmanager
def recording(path):
    if not path:
        yield None
        return
    recorder = Capture(Path(path))
    try:
        yield recorder
    except BaseException as exc:
        try:
            recorder.save(exc)
        except Exception:
            # 保留原异常和最近一次原子检查点。
            print("未能完成诊断摘要，保留原测试失败", file=sys.stderr)
        raise
    else:
        recorder.save(None)


def console(lines):
    """CI 日志只显示 unittest 的用例名与计数，堆栈和现场输出不离开进程。"""
    for line in lines:
        text = line.strip()
        if re.fullmatch(r"(?:FAIL|ERROR): (?:test_\w+|setUpClass|tearDownClass) \([\w.]+\)", text):
            print(text)
        elif re.fullmatch(r"Ran \d+ tests? in [\d.]+s|(?:FAILED|OK)(?: \([a-zA-Z=0-9 ,]+\))?", text):
            print(text)


if __name__ == "__main__":
    if sys.argv[1] == "--console":
        console(sys.stdin)
    else:
        _write(Path(sys.argv[1]), _initial())
