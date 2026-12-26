"""离线矩阵的 CI 投影。只导出明确允许的结构字段，不序列化原始报告或异常文本。"""
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile

from tools.ops_eval_catalog import SUITES
from agents.ops_projection import (
    ASSERTIONS, MATERIALS, SCORES, _choice, _match, _number, _usage, turn_record,
)


def _version(report):
    def digest(v):
        return _match(v, "[a-f0-9]{64}")
    def fingerprint(key):
        if isinstance(report.get(key), dict):
            return sha256(json.dumps(report[key], sort_keys=True).encode()).hexdigest()

    prompts = report["prompt_sha256"]
    return dict(dataset_version=_match(report["dataset"].get("version"), r"ops-v[0-9]+"),
                grading_version=_match(report["grading"].get("version"), r"ops-scores-v[0-9]+"),
                environment_sha256=fingerprint("environment"), inference_sha256=fingerprint("inference"),
                concurrency=_number(report.get("concurrency")),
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
        self.turns.append(turn_record(traces, memory, approval, len(self.turns) + 1))

    def graded_turn(self, row, assertions):
        # 逐轮结论来自原始评分步骤，不能把整会话的合并分数复制到每一轮。
        from agents.ops_answer import answer_facts

        turn = self.turns[-1]
        turn["answer"] = answer_facts(row.get("summary", ""))
        turn["assertions"] = {k: v for k, v in assertions.items() if k in ASSERTIONS and type(v) is bool}
        turn["latency_ms"] = _number(row.get("latency_ms"))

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
        if "trace" in raw:
            self.graded_turn(raw, assertions)
        self.rows[cid] = dict(id=cid, suite=name, turns=self.turns, assertions=assertions)
        self.turns = []
        self.state.update(completed=len(self.rows), last_case=cid)
        _write(self.path, self.state)

    def graded(self, row):
        scores = row["scores"]
        mode = row["mode"]
        if row.get("turns") and row["suite"] in ("base", "loop", "multi"):
            for t, saved in zip(row["turns"], self.rows[row["id"]]["turns"], strict=True):
                saved["assertions"] = {k: v for k, v in t.get("assertions", {}).items()
                                       if k in ASSERTIONS and type(v) is bool}
        self.rows[row["id"]].update(source_type=_choice(row.get("source_type"), MATERIALS),
                                    mode=mode if mode in ("mock", "deterministic") else None,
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
