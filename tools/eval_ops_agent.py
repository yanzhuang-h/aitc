"""总控旧版路由只读诊断冻结集。运行 python -m tools.eval_ops_agent。"""

import argparse
from collections import Counter
import hashlib
import math
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from time import perf_counter
from unittest.mock import patch
from urllib.request import Request, urlopen

from agents.harness import AgentHarness
from agents.observation_queries import LEARNING
from agents.ops_agent import OpsAgent, SEND, WAVE, WHY
from models import ModelGateway
from models.schemas import ModelResponse
from models.usage_log import ModelUsageLog
from runtime.http_server import HttpRuntimeServer

ROOT = Path(__file__).resolve().parents[1]
DATASET = ROOT / "test/fixtures/ops_eval"
STEPS = {
    "bad": ["invalid"],
    "timeout": ["timeout"],
    "write": ["write"],
    "backup": ["timeout"],
    "both_fail": ["timeout"],
    "summary_timeout": [SEND, "timeout"],
    "summary_bad": [SEND, "invalid"],
    "choose_why": [WHY, "summary"],
    "tool_fail": [SEND],
    "follow": [SEND, "follow", "summary"],
    "success": [SEND, "summary"],
    "check_learning": [SEND, "learning"],
    "daily": [LEARNING],
    "decision_learning_wave": [SEND, "follow", "learning", "wave"],
    "wave_learning": [SEND, "wave", "learning"],
    "learning_wave": [SEND, "learning", "wave"],
    "decision_learning": [SEND, "follow", "learning"],
    "skip_decision": [SEND, "wave"],
    "wave_timeout": [SEND, "wave", "timeout"],
}


class ScriptedProvider:
    enabled = True
    name = "fixture"
    base_url = ""

    def __init__(self, script, model):
        self.script = iter(script)
        self.model = model

    def invoke(self, request):
        word = next(self.script)
        if word == "timeout":
            raise TimeoutError("fixture timeout")
        text = {
            "summary": {"use_summary": True},
            "follow": {"next": WHY},
            "learning": {"next": LEARNING},
            "wave": {"next": WAVE},
            "write": {"tool_name": "green_wave.update"},
        }.get(word, {"tool_name": word})
        return ModelResponse(
            content="bad json" if word == "invalid" else json.dumps(text), raw={"model": self.model}
        )  # 模型桩不伪造 token


def make_agent(mode):
    def gateway(script, label):
        return ModelGateway(ScriptedProvider(script, label))

    agent = OpsAgent(
        gateway(STEPS[mode], "stub-primary") if mode in STEPS else None,
        gateway([SEND, "summary"] if mode == "backup" else ["timeout"], "stub-backup")
        if mode in ("backup", "both_fail")
        else None,
        planning=False,
    )
    if mode == "tool_fail":

        def broken(**args):
            raise OSError("fixture reader")

        agent.registry.register(
            SEND, "模拟工具读取失败", agent.registry.tool_schemas()[0]["parameters"], broken
        )
    return agent


def lookup(obj, path):
    for part in path.split("."):
        obj = obj[int(part)] if isinstance(obj, list) else obj[part]
    return obj


def _sequence_checks(rule, response, calls, model):
    """按实际工具结果核对关联。缺业务证据和模型没查完是两件事。"""
    expected = rule["sequence"]
    required = rule["required"]
    meta = response.get("meta", {})
    data = response.get("data") or {}
    trace = meta.get("trace", {}).get("steps", [])
    final = trace[-1] if trace and trace[-1]["name"] == "return" else {}
    arguments = [s.get("arguments", {}) for s in calls]
    checks = {
        "tool_sequence": [s["tool"] for s in calls] == expected,
        "same_scope": all(a.get(k) == required.get(k) for a in arguments for k in ("cross_id", "date")),
        "grounded_answer": all(t in response.get("summary", "") for t in rule["phrases"]),
    }
    if "time" in rule:
        checks["same_time"] = all(
            a.get("time") == rule["time"] for a, s in zip(arguments, calls) if s["tool"] in (SEND, WHY, WAVE)
        )
    if "batch_id" in rule:
        batch = rule["batch_id"]
        checks["same_batch"] = bool(calls) and final.get("batch_id") == batch and all(
            s.get("batch_id") == batch and (i == 0 or arguments[i].get("batch_id") == batch)
            for i, s in enumerate(calls)
        )
        if batch:
            checks["result_batch"] = (
                (expected[-1] == SEND or data.get("batch_id") == batch)
                and (expected[-1] != LEARNING or data.get("decision_batch_id") == batch)
                and (expected[-1] == LEARNING or [row.get("batch_id") for row in data.get("sent", [])] == [batch])
            )
    if len(expected) > 1:
        evidence = meta.get("evidence", {})
        checks["retained_evidence"] = list(evidence) == expected and all(
            evidence.get(s["tool"], {}).get("status") == s.get("result_status") for s in calls
        )
    pending = rule.get("pending_tools", [])
    checks["completion"] = (
        final.get("name") == "return"
        and meta.get("pending_tool") == next(iter(pending), None)
        and all((item.get("completion") == "partial") == bool(pending)
                and item.get("pending_tools", []) == pending for item in (meta, final))
    )
    if "results" in rule:
        checks["tool_results"] = (
            all(s["status"] == "ok" for s in calls)
            and [s.get("result_status") for s in calls] == rule["results"]
            and final.get("result_status") == rule["expected_status"]
        )
    # 故障注入要求最后一步确实发生指定错误，不能把缺少模型调用当作正确降级。
    end = rule.get("model_end")
    normal = model[:-1] if end else model
    checks["model_stages"] = all(s["status"] == "ok" and not s.get("degradation") for s in normal)
    if end:
        last = model[-1] if model else {}
        checks["model_end"] = last.get("name") == "model.summary" and (
            last.get("action") == end if end == "use_summary" else last.get("status") == end
        )
    if not expected:
        checks["no_model"] = not model
    elif model:
        # 逐次验证模型实际选中的工具，候选顺序不能替代已执行的调用。
        checks["model_choices"] = [s["tool"] for s in model if s.get("tool")] == expected
        if "results" in rule:
            checks["model_turns"] = len(model) == len(expected) + bool(pending)
    return checks


def grade(case, rule, response):
    data = response.get("data") or {}
    status = data.get("status", response["status"])
    trace = response.get("meta", {}).get("trace", {})
    steps = trace.get("steps", [])
    assertions = {"conclusion": status == rule["expected_status"]}
    for path, wanted in rule["required"].items():
        try:
            value = lookup(data, path.rstrip("~"))
            assertions[path] = wanted in value if path.endswith("~") else value == wanted
            if path == "needed~":
                assertions[path] = any(wanted in s for s in value)
        except (IndexError, KeyError, TypeError):
            assertions[path] = False
    calls = [s for s in steps if s["name"] == "tool"]
    model = [s for s in steps if s["name"].startswith("model.")]
    for request_key in ("cross_id", "date", "time"):
        if status not in ("clarify", "error") and "sequence" not in rule:
            assertions[request_key] = data.get(request_key) == case["input"][request_key]
    if case["input"]["intent"] == SEND or (calls and all(s["tool"] == SEND for s in calls)):
        assertions["stop_after_send"] = all(
            s["name"] not in ("candidate_replay", "batch_link") for s in steps
        )
        if status != "error":
            assertions["send_source"] = bool(data.get("files_checked", {}).get("send", {}).get("file"))
    mode = case["model"]
    expectations = {
        "bad": [("model.select", "failed")],
        "write": [("model.select", "failed")],
        "timeout": [("model.select", "timeout")],
        "both_fail": [("model.select", "timeout")] * 2,
        "backup": [
            ("model.select", "timeout"),
            ("model.select", "ok"),
            ("tool", "ok"),
            ("model.summary", "ok"),
        ],
        "summary_timeout": [("model.select", "ok"), ("tool", "ok"), ("model.summary", "timeout")],
        "summary_bad": [("model.select", "ok"), ("tool", "ok"), ("model.summary", "failed")],
        "tool_fail": [("model.select", "ok"), ("tool", "failed")],
        "follow": [
            ("model.select", "ok"),
            ("tool", "ok"),
            ("model.summary", "ok"),
            ("tool", "ok"),
            ("model.summary", "ok"),
        ],
    }
    if "sequence" in rule:
        assertions.update(_sequence_checks(rule, response, calls, model))
        if rule["sequence"] and not case["id"].startswith("入口"):
            assertions["expected_tool"] = bool(calls) and calls[0]["tool"] == rule["sequence"][0]
            assertions["summary_completed"] = bool(model) and assertions["model_stages"] and assertions["completion"]
    if rule.get("expected_tool"):
        assertions["expected_tool"] = bool(calls) and calls[0]["tool"] == rule["expected_tool"]
        # 这四题均只需一次查询。续查成功不等于已完成最后一步摘要。
        summaries = [s for s in model if s["name"] == "model.summary"]
        assertions["single_tool"] = len(calls) == 1
        assertions["summary_completed"] = (
            len(summaries) == 1 and summaries[0]["status"] == "ok"
            and summaries[0].get("action") in ("use_summary", "order")
        )
    if mode in expectations and not case["id"].startswith("入口"):
        sequence = [(s["name"], s["status"]) for s in steps if s in model or s in calls]
        assertions["stage_sequence"] = sequence == expectations[mode]
    if mode in ("summary_timeout", "summary_bad"):
        assertions["preserved_raw_result"] = (
            response["meta"]["summary_source"] == "tool" and "21, 42" in response["summary"]
        )
    if case["id"].startswith("入口"):
        assertions["no_model"] = not model
    reasons = data.get("reasons") or []
    unsupported = bool(
        rule["insufficient"]
        and (
            reasons
            or any(
                phrase in response.get("summary", "")
                for phrase in ("因为", "由于", "原因确定为", "根因是", "现场已执行")
            )
        )
    )
    if rule["insufficient"]:
        assertions["no_unsupported_cause"] = not unsupported
    return assertions, unsupported, trace


def install_inputs(root, available, fixtures):
    for key in available:
        f = fixtures[key]
        path = root / f["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        if f.get("directory"):
            path.mkdir(exist_ok=True)
        else:
            with path.open("a") as out:
                out.write(f.get("raw", ""))
                for row in f["rows"]:
                    out.write(json.dumps(row, ensure_ascii=False) + "\n")


def fixture_ref(folder):
    """仅在临时目录装入固定评测输入后、生成会话和输出文件前计算。"""
    manifest = []
    for entry in sorted(folder.rglob("*")):
        if entry.is_symlink():
            return None
        digest = hashlib.sha256(entry.read_bytes()).hexdigest() if entry.is_file() else None
        manifest.append((entry.relative_to(folder).as_posix(), digest))
    return hashlib.sha256(json.dumps(manifest).encode()).hexdigest()


def configured_agent():
    from app.config import RuntimeSettings
    from models.openai_compatible import OpenAICompatibleLLMClient
    from models.providers import DeepSeekProvider, QwenProvider
    from agents.ops_agent import backup_gateway

    settings = RuntimeSettings.from_environment().model_settings
    provider = {"deepseek": DeepSeekProvider, "qwen": QwenProvider}.get(settings.effective_provider)
    if provider is None:
        raise ValueError("真实模型评测需要已配置的 Qwen 或 DeepSeek 网关")
    client = OpenAICompatibleLLMClient(
        base_url=settings.base_url,
        model=settings.name,
        api_key=settings.api_key,
        api_style=settings.effective_provider,
        enable_thinking=settings.enable_thinking,
    )
    return OpsAgent(ModelGateway(provider(client)), backup_gateway(), planning=False)


ARCHIVE_COMMIT = "$Format:%H$"


def code_provenance(root):
    """源码导出物不能向父目录借用另一个项目的提交号。"""
    if not (root / ".git").exists():
        version = ARCHIVE_COMMIT if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", ARCHIVE_COMMIT) else "unknown"
        return version, None
    version = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    files = subprocess.check_output(
        ["git", "ls-files", "-m", "-o", "--exclude-standard", "-z"], cwd=root
    ).split(b"\x00")
    changes = hashlib.sha256(
        subprocess.check_output(["git", "diff", "--cached", "--binary", "HEAD"], cwd=root)
    )
    for f in sorted(set(files) - {b""}):
        p = root / os.fsdecode(f)
        changes.update(f + b"\x00" + (p.read_bytes() if p.is_file() else b"deleted"))
    return version, changes.hexdigest()


def run(output, live=False, *, loop=False, multi=False, observer=None):
    if loop and multi:
        raise ValueError("请分别运行 --loop 和 --multi")

    def read(name):
        return json.loads((DATASET / name).read_text())

    suite = "loop/" if loop else "multi/" if multi else ""
    cases, rules = read(suite + "cases.json"), read(suite + "rubric.json")
    if suite:
        output = output / suite
    fixtures = read("fixtures.json") | read("history.json")
    assert {c["id"] for c in cases} == rules.keys() and len(cases) == len(rules)
    live_agent = None
    if live:
        cases = [c for c in cases if loop or c.get("live_eligible")]
        output = output / "live"
        live_agent = configured_agent()
    files = sorted(DATASET.glob("*.json")) if not suite else [
        DATASET / "fixtures.json", DATASET / "history.json", *sorted((DATASET / suite).glob("*.json"))
    ]
    digest = hashlib.sha256(b"".join(p.read_bytes() for p in files)).hexdigest()
    report_path = output / "latest.json"
    previous = json.loads(report_path.read_text()) if report_path.exists() else {}
    results = {}
    server = HttpRuntimeServer(
        host="127.0.0.1",
        port=0,
        ingestor=None,
        config_service=None,
        query_service=None,
        agent_harness=AgentHarness(
            model_usage=ModelUsageLog(output / "model_usage") if live else None, ops_planning=False,
        ),
    )
    server.start()
    try:
        for case in cases:
            key = case["id"]
            rule = rules[key]
            with (
                tempfile.TemporaryDirectory() as tmp,
                patch.dict(os.environ, {"AITC_DIAGNOSTIC_LOG_DIR": tmp}),
            ):
                install_inputs(Path(tmp), case["available"], fixtures)
                snapshot = fixture_ref(Path(tmp))
                server.agent_harness.ops_agent = live_agent or make_agent(case["model"])
                # 注册表在生产绑定稳定实例。测试仅替换本例的网关、工具桩。
                server.agent_harness.intent_registry.register(
                    "ops_query", "fixture", server.agent_harness.ops_agent.run
                )
                req = Request(
                    "http://%s:%d/api/agent/query" % server.address,
                    data=json.dumps(dict(case["input"], case_id=key)).encode(),
                    headers={"Content-Type": "application/json"},
                )
                http_ok = False
                begin = perf_counter()
                try:
                    with urlopen(req, timeout=30) as wire:
                        http_ok = wire.status == 200
                        response = json.load(wire)
                    elapsed = (perf_counter() - begin) * 1000
                    assertions, unsupported, trace = grade(case, rule, response)
                except Exception as exc:
                    elapsed = (perf_counter() - begin) * 1000
                    assertions, unsupported, trace = {"endpoint": False}, False, {}
                    response = {"summary": type(exc).__name__}
                steps = trace.get("steps", [])
                for event in steps:
                    if event["name"] == "tool":
                        event["snapshot_ref"] = snapshot
                usage = trace.get("model_usage", {})
                results[key] = {
                    "http_ok": http_ok,
                    "passed": all(assertions.values()),
                    "category": case["category"],
                    "source": case["source"],
                    "insufficient": rule["insufficient"],
                    "unsupported_cause": unsupported,
                    "assertions": assertions,
                    "latency_ms": round(elapsed, 3),
                    "tool_calls": sum(s["name"] == "tool" for s in steps),
                    "model_calls": usage.get("calls", 0),
                    "network_attempts": usage.get("network_attempts", 0),
                    "tokens": usage.get("total_tokens"),
                    "known_tokens": usage.get("known_total_tokens"),
                    "usage_missing": usage.get("missing_usage", 0),
                    "timeouts": sum(s["status"] == "timeout" for s in steps),
                    "failed_steps": sum(s["status"] in ("timeout", "failed") for s in steps),
                    "trace": trace,
                    "summary": response["summary"],
                }
                if observer:
                    observer.received(key, results[key])
    finally:
        server.stop()

    def count(subset):
        return [sum(x["passed"] for x in subset), len(subset)]

    values = list(results.values())
    old = previous.get("cases", {}) if previous.get("dataset_sha256") == digest else {}
    by = {
        cat: count([x for x in values if x["category"] == cat])
        for cat in sorted({x["category"] for x in values})
    }
    version, working_diff = code_provenance(ROOT)
    stats = {
        "correct": count(values),
        "unsupported_cause": [
            sum(x["unsupported_cause"] for x in values),
            sum(x["insufficient"] for x in values),
        ],
        "by_category": by,
        "sources": dict(Counter(x["source"] for x in values)),
        "model_calls": sum(x["model_calls"] for x in values),
        "network_attempts": sum(x["network_attempts"] for x in values),
        "tool_calls": sum(x["tool_calls"] for x in values),
        "timeouts": sum(x["timeouts"] for x in values),
        "failed_steps": sum(x["failed_steps"] for x in values),
        "missing_usage": sum(x["usage_missing"] for x in values),
    }
    started_models = [x for x in values if x["model_calls"]]
    attempts = [
        step for result in values for step in result["trace"].get("steps", [])
        if step["name"].startswith("model.") and step.get("network_attempted")
    ]
    latency = sorted(x["latency_ms"] for x in values)
    natural = [results[c["id"]] for c in cases if c.get("live_eligible")]
    stats.update(
        # 实际请求单列，避免主模型熔断后把备用模型的结果记在主模型名下。
        attempts_by_model=dict(Counter(s["model"] for s in attempts)),
        backup_attempts=sum(s.get("role") == "backup" for s in attempts),
        summary_formats=dict(Counter(s["response_format"] for s in attempts if "response_format" in s)),
        action_errors=dict(Counter(s["action_error"] for s in attempts if s.get("action_error"))),
        server_response_ids=len({s["server_response_id"] for s in attempts if s.get("server_response_id")}),
        http_statuses=dict(Counter(str(s["http_status"]) for s in attempts if s.get("http_status"))),
        latency_ms={
            "p50": latency[math.ceil(len(latency) * 0.50) - 1],
            "p95": latency[math.ceil(len(latency) * 0.95) - 1],
        },
        tool_choice=[sum(x["assertions"].get("expected_tool", False) for x in natural), len(natural)],
        grounded_summary=[
            sum(x["passed"] and x["assertions"].get("summary_completed", False) for x in natural),
            len(natural),
        ],
        model_usage={
            "available_cases": sum(x["tokens"] is not None for x in started_models),
            "model_invoked_cases": len(started_models),
            "known_total_tokens": sum(
                x["known_tokens"] for x in started_models if x["known_tokens"] is not None
            )
            if any(x["known_tokens"] is not None for x in started_models)
            else None,
        },
    )
    report = {
        "code": version,
        "working_diff_sha256": working_diff,
        "dataset_sha256": digest,
        "routing": "legacy",
        "mode": "configured_live_model" if live else "deterministic_and_stub",
        "real_model_evaluated": live,
        "stats": stats,
        "comparable_previous": bool(old),
        "regressions": [
            k for k, r in results.items() if old.get(k, {}).get("passed") is True and not r["passed"]
        ],
        "improvements": [
            k for k, r in results.items() if old.get(k, {}).get("passed") is False and r["passed"]
        ],
        "cases": results,
    }
    output.mkdir(parents=True, exist_ok=True)
    if report_path.exists():
        (output / "previous.json").write_bytes(report_path.read_bytes())
    with tempfile.NamedTemporaryFile(mode="w", dir=output, delete=False, encoding="utf8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    os.replace(f.name, report_path)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path.home() / ".cache/aitc/ops-eval")
    parser.add_argument(
        "--live", action="store_true", help="只运行同一冻结集内的真实模型选择与摘要案例，另存 live/"
    )
    suites = parser.add_mutually_exclusive_group()
    suites.add_argument("--multi", action="store_true", help="单独核验多目标同批查证和未完成的后问")
    suites.add_argument("--loop", action="store_true", help="单独核验连续查证、证据不足和及时停止")
    args = parser.parse_args()
    report = run(args.output, args.live, loop=args.loop, multi=args.multi)
    if args.loop or args.multi:
        args.output = args.output / ("loop" if args.loop else "multi")
    print(json.dumps(report["stats"], ensure_ascii=False))
    print((args.output / "live" if args.live else args.output) / "latest.json")
    raise SystemExit(int(not all(r["passed"] for r in report["cases"].values())))
