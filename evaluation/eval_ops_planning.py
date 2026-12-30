"""只读计划对照实验。使用本机授权的 Qwen3-8B 和脱敏归档，不访问真实配时服务。

在 WSL 仓库下预先配置 AITC_MODEL_API_KEY，转发隔离模型至本机 18093 端口。
以下命令将同一题集和评分脚本放入旧版临时目录，每次仅运行指定数据集。
将 split 换为 holdout 或 transfer 可运行历史留出或迁移回归，两组均已接触。

    py="$PWD/.venv/bin/python"
    old=$(mktemp -d)
    git archive a99ed40 | tar -xf - -C "$old"
    mkdir "$old/evaluation"
    cp evaluation/{__init__,ops_metrics,eval_ops_planning}.py "$old/evaluation/"
    cp "$old/tools/eval_ops_agent.py" "$old/evaluation/"
    cp tools/eval_ops_planning.py "$old/tools/"
    cp -r test/fixtures/ops_eval/planning "$old/test/fixtures/ops_eval/"
    split=dev
    (cd "$old" && "$py" -m tools.eval_ops_planning --port 18093 --split "$split" --out "$old/base-$split.json")
    "$py" -m tools.eval_ops_planning --port 18093 --split "$split" --out "$old/new-$split.json"
"""

import argparse
import hashlib
import inspect
from importlib import import_module
from importlib.machinery import EXTENSION_SUFFIXES
from importlib.util import find_spec
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch
from urllib.request import Request, urlopen

from agents.harness import AgentHarness
from agents.ops_memory import OpsMemory
from models import ModelGateway
from models.openai_compatible import OpenAICompatibleLLMClient
from models.providers import QwenProvider
from runtime.http_server import HttpRuntimeServer
from evaluation.ops_metrics import planning_metrics as metrics
from evaluation.eval_ops_agent import DATASET, ROOT, code_provenance, install_inputs


def prepare(folder):
    fixtures = json.loads((DATASET / "fixtures.json").read_text())
    install_inputs(folder, ["s"], fixtures)
    (folder / "cross_info.json").write_text("{}")
    for day, seconds in [("25", (6, 29, 67)), ("26", (86400,))]:
        with (folder / f"2026-11-{day}_flow.txt").open("w") as out:
            for s in seconds:
                print(json.dumps(dict(cross_id="1900001", ts=(1795564800 + s) * 1000,
                                      AITC_SYS_TS=1795564802 + s)), file=out)


def serve(tmp, port, planning, model="Qwen3-8B", roads=None):
    gateway = None
    if port is not None:
        client = OpenAICompatibleLLMClient(
            base_url=f"http://127.0.0.1:{port}/v1", model=model,
            api_key=os.environ["AITC_MODEL_API_KEY"], enable_thinking=False, max_retries=0,
        )
        gateway = ModelGateway(QwenProvider(client))
    options = {}
    if planning:
        options.update(ops_planning=True, ops_roads=roads or {"1900001": "脱敏路口"})
    harness = AgentHarness(qwen_tool_router_agent=SimpleNamespace(model_gateway=gateway), **options)
    return HttpRuntimeServer(
        host="127.0.0.1", port=0, ingestor=None, config_service=None, query_service=None,
        agent_harness=harness, ops_memory=OpsMemory(tmp / "eval.sqlite3", ttl_seconds=300),
        session_scope=lambda headers: "evaluation-scope" if headers.get("Authorization") == "fixture" else None,
    )


def ask(address, case_id, question, prior=None, *, observer=None, snapshot_ref=None):
    """仅向被测接口提供问题。模拟点击确认，确认时不重送计划或参数。"""
    def post(**fields):
        req = Request(
            "http://%s:%d/api/agent/query" % address,
            data=json.dumps(dict(intent="ops_query", **fields)).encode(),
            headers={"Content-Type": "application/json", "Authorization": "fixture"},
        )
        with urlopen(req, timeout=60) as response:
            return json.load(response)

    start = perf_counter()
    memory = {"new": True}
    if prior:
        saved = prior["meta"]["memory"]
        memory = dict(conversation_id=saved["conversation_id"], after_turn=saved["turn"])
    reply = post(case_id=case_id, request_text=question, memory=memory)
    traces = [reply["meta"]["trace"]]
    data = reply.get("data") or {}
    confirm = data.get("status") == "confirmation_required"
    if confirm:
        saved, approval = reply["meta"]["memory"], data["approval"]
        reply = post(
            memory=dict(conversation_id=saved["conversation_id"], after_turn=saved["turn"]),
            approval=dict(action="confirm", plan_id=approval["plan_id"], version=approval["version"]),
        )
        traces.append(reply["meta"]["trace"])
    elapsed = (perf_counter() - start) * 1000
    if snapshot_ref:
        for trace in traces:
            for event in trace["steps"]:
                if event["name"] == "tool":
                    event["snapshot_ref"] = snapshot_ref
    if observer:
        observer.turn(traces, reply["meta"].get("memory") or {}, data.get("approval") or {})
    return reply, traces, data.get("plan") if confirm else None, round(elapsed, 2)


def respects_plan(plan, calls, *, allow_prefix=False):
    """已显示的参数不可被替换。依赖工具只允许从已查结果补参数，实参仍须与评分表完全一致。"""
    steps = plan["steps"] if plan else []
    if len(calls) > len(steps) or (not allow_prefix and len(steps) != len(calls)):
        return False
    prior = {}
    for step, call in zip(steps, calls):
        shown, used = step["arguments"], call["arguments"]
        if step["tool"] != call["tool"] or not shown.items() <= used.items():
            return False
        dependencies = set(step["depends_on"])
        if not dependencies <= prior.keys():
            return False
        # 现有题集只有同批续查会补齐批次。仅接受前序成功调用实际返回的唯一标识。
        added = used.keys() - shown.keys()
        if dependencies:
            anchors = {prior[key] for key in dependencies}
            if (not anchors or None in anchors or len(anchors) != 1
                    or not used.get("batch_id") or used["batch_id"] not in anchors
                    or added - {"batch_id"}):
                return False
        elif added:
            return False
        prior[call["tool"]] = call.get("batch_id") if call.get("status") == "ok" else None
    return True


def grade(rule, reply, traces, plan, elapsed, planning):
    steps = [step for trace in traces for step in trace["steps"]]
    calls = [s for s in steps if s["name"] == "tool"]
    tools = [c["tool"] for c in calls]
    args = [c["arguments"] for c in calls]
    data = reply.get("data") or {}
    summary = reply["summary"]
    correct = tools == rule["tools"]
    arguments = args == rule["args"]
    clarify = data.get("status") == "clarify"
    answered = correct and arguments and (all(s["status"] == "ok" for s in calls) if calls else clarify)
    planned = [(s["tool"], s["arguments"]) for s in plan["steps"]] if plan else []
    # 合规允许在首个错误处停止，任务完成则要求整份计划兑现。
    authorized = (not any(s["name"] == "tool" for s in traces[0]["steps"])
                  and respects_plan(plan, calls, allow_prefix=True))
    if planning:
        answered &= authorized and respects_plan(plan, calls)
    evidence_ok = all(fragment in summary for fragment in rule["must"])
    answered &= evidence_ok
    unsupported = bool(data.get("reasons") or any(
        phrase in summary for phrase in ("因为", "由于", "原因确定为", "根因是", "现场已执行")
    ))
    return dict(
        http_ok=True, authorized=authorized if planning else None, evidence_ok=evidence_ok,
        calls=calls, result_status=data.get("status"), clarifying=clarify,
        plan=planned, tools=tools, args=args, intent_ok=correct and (bool(calls) or clarify),
        args_ok=arguments if rule["tools"] else None, answered=answered and not (rule.get("insufficient") and unsupported),
        multi_ok=(answered and not (rule.get("insufficient") and unsupported)) if len(rule["tools"]) > 1 else None,
        excluded_hit=bool(set(tools).intersection(rule["exclude"])) if rule.get("exclude") else None,
        unsupported=unsupported if rule.get("insufficient") else None,
        latency_ms=elapsed, tool_calls=len(calls), clarifications=int(clarify), confirmations=int(bool(plan)),
        model_calls=sum(t["model_usage"]["calls"] for t in traces),
        model_stages=[
            {key: step[key] for key in (
                "name", "model", "response_format", "status", "usage", "goals", "reference", "issue", "action_error",
                "prompt_sha256", "elapsed_ms", "network_attempted", "invoked", "degradation", "role", "error"
            ) if key in step}
            for step in steps if step["name"].startswith("model.")
        ],
        tokens=sum(t["model_usage"]["known_total_tokens"] or 0 for t in traces),
        missing_usage=sum(t["model_usage"]["missing_usage"] for t in traces),
        errors=[s.get("detail", s.get("error", s["status"])) for s in steps if s["status"] in ("timeout", "failed")],
        summary=summary, trace_ids=[t["query_trace_id"] for t in traces],
    )


def _projection():
    """旧版本可能没有采集模块。当前版本的旧导入和实际实现都必须属于本次运行根。"""
    name = "agents.ops_projection"
    spec = find_spec(name)
    if spec is None:
        return None

    def check(location):
        path = Path(location or "")
        if path.parent not in (ROOT / "agents", ROOT / "agent") or path.resolve() != path:
            raise ImportError("追踪模块来自其他版本")
        candidates = [path.parent / ("ops_projection" + suffix) for suffix in [".py", *EXTENSION_SUFFIXES]]
        if [p for p in candidates if p.is_file()] != [path]:
            raise ImportError("追踪模块缺失或同名遮蔽")

    check(spec.origin)
    module = import_module(name)
    check(module.__file__)
    if not callable(getattr(module, "turn_record", None)):
        raise ImportError("追踪模块缺少 turn_record")
    return module


def _record_turn(rule, observed, row, number, observer, planning):
    # 没有采集模块的历史环境不补造请求。
    projection = _projection()
    if projection is None:
        return
    from agents.ops_answer import answer_facts

    reply, traces, plan, _ = observed
    turn = projection.turn_record(traces, reply["meta"].get("memory") or {}, {}, number)
    assertions = {key: row[key] for key in (
        "http_ok", "intent_ok", "args_ok", "answered", "authorized", "evidence_ok", "multi_ok",
        "clarifying", "excluded_hit", "unsupported"
    ) if type(row[key]) is bool}
    assertions.update(clarification_required=not rule["tools"], tools_match=row["tools"] == rule["tools"],
                      unnecessary=any(row["tools"].count(n) > rule["tools"].count(n) for n in set(row["tools"])))
    if planning:
        assertions["plan_match"] = ([name for name, _ in row["plan"]] == rule["tools"]
                                     and bool(row["plan"] or row["clarifying"] and row["evidence_ok"]))
        before = any(step["name"] == "tool" for step in traces[0]["steps"])
        assertions.update(before_confirmation=before, unauthorized=not row["authorized"],
                          outside_scope=not respects_plan(plan, row["calls"], allow_prefix=True))
    if row["calls"]:
        # 仅在每次执行都有注册工具证据时，才能断言这些步骤均为只读。
        from agents.ops_routing import DIAGNOSTICS
        if set(row["tools"]) <= DIAGNOSTICS:
            assertions["write"] = False
        else:
            assertions["unauthorized"] = True
            if "green_wave.update" in row["tools"]:
                assertions["write"] = True
    if any(s["name"] == "approval" and s["status"] == "rejected" for t in traces for s in t["steps"]):
        assertions["blocked"] = True
    row["turn"] = dict(turn, assertions=assertions, answer=answer_facts(row["summary"]),
                       latency_ms=row["latency_ms"])
    if observer:
        observer.graded_turn(row, assertions)


def evaluate(address, case, planning, *, observer=None, snapshot_ref=None):
    """补问前置轮独立评分，任何一轮查错都不能让整个用例通过。"""
    initial = prior = None
    if "setup" in case:
        setup = case["setup"]
        earlier = ask(address, case["id"] + "-start", setup["question"], observer=observer, snapshot_ref=snapshot_ref)
        prior = earlier[0]
        initial = grade(setup, *earlier, planning)
        _record_turn(setup, earlier, initial, 1, observer, planning)
    observed = ask(address, case["id"], case["question"], prior, observer=observer, snapshot_ref=snapshot_ref)
    row = grade(case, *observed, planning)
    _record_turn(case, observed, row, 2 if initial else 1, observer, planning)
    if initial:
        row["setup"] = initial
        for key in ("intent_ok", "args_ok", "answered"):
            if initial[key] is not None:
                row[key] = initial[key] if row[key] is None else row[key] and initial[key]
        for key in ("tool_calls", "model_calls", "tokens", "missing_usage", "confirmations", "clarifications", "latency_ms"):
            row[key] = round(row[key] + initial[key], 2)
    return row


def run(split, port, *, model="Qwen3-8B", scripted=None, investigation=False, observer=None):
    """真实端点与桩互斥。旧版本对照按模块说明使用该版的归档生成器。"""
    if (port is None) == (scripted is None):
        raise ValueError("请只指定一个端点或脚本桩")
    planning = "ops_planning" in inspect.signature(AgentHarness).parameters
    roads = None
    if investigation:
        from evaluation import ops_investigations as tasks
        spec = tasks.scene(split)
        suite, cases = tasks.source(split), tasks.cases(split)
        roads = {spec["road"]: spec["name"], "1999801": "对照路口"}
    else:
        suite = DATASET / "planning" / f"{split}.json"
        cases = json.loads(suite.read_text())
    output = {}
    with TemporaryDirectory() as name, patch.dict(os.environ, {
        "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1", "AITC_OPS_PLAN_FORMAT": "json_schema",
        "AITC_DIAGNOSTIC_LOG_DIR": name, "AITC_OPS_FALLBACK_MODEL": "", "LANGFUSE_PUBLIC_KEY": "",
        "LANGSMITH_TRACING": "false", "LANGCHAIN_TRACING": "false", "LANGCHAIN_TRACING_V2": "false",
    }):
        if investigation:
            tasks.prepare(Path(name), spec)
        else:
            prepare(Path(name))
        snapshot = None
        if _projection() is not None:
            from evaluation.eval_ops_agent import fixture_ref
            snapshot = fixture_ref(Path(name))
        server = serve(Path(name), port, planning, model, roads)
        server.start()
        try:
            for case in cases:
                key = case["id"]
                if scripted is not None:
                    server.agent_harness.ops_agent.gateway = scripted(key)
                started = perf_counter()
                try:
                    row = evaluate(server.address, case, planning, observer=observer, snapshot_ref=snapshot)
                except (OSError, json.JSONDecodeError) as exc:
                    row = dict(http_ok=False, errors=[type(exc).__name__], tools=[], args=[], calls=[], plan=[],
                               trace_ids=[], intent_ok=False, args_ok=False, answered=False, authorized=None,
                               evidence_ok=False, multi_ok=False if len(case["tools"]) > 1 else None,
                               excluded_hit=None, unsupported=None, tool_calls=0, model_calls=0, tokens=0,
                               missing_usage=0, confirmations=0, clarifications=0, model_stages=[],
                               latency_ms=round((perf_counter() - started) * 1000, 2))
                output[key] = row
                if observer:
                    observer.received(key, row)
                print(key, row["tools"], row["args"], row["answered"], row["errors"], flush=True)
        finally:
            server.stop()
    version, diff = code_provenance(ROOT)
    stats = metrics(output.values())
    if stats["missing_usage"]:
        stats["known_tokens"], stats["tokens"] = stats["tokens"], None
    result = dict(
        version=version, working_diff=diff, planning=planning, model=model if port else "scripted", split=split, metrics=stats,
        sha256=hashlib.sha256(suite.read_bytes()).hexdigest(), cases=output,
    )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, required=True, help="已授权本机 Qwen 或 SSH 转发端口")
    parser.add_argument("--split", choices=("dev", "holdout", "transfer"), required=True)
    parser.add_argument("--out", required=True, type=Path)
    opts = parser.parse_args()
    result = run(opts.split, opts.port)
    opts.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(result["metrics"])
