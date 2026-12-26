"""单口专家配对开发实验。合成结果仓与确定性模型桩，独立于冻结集。"""

from contextlib import ExitStack
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from agents.harness import AgentHarness
from agents.observation_queries import GENERATED
from agents.ops_answer import answer_facts
from agents.ops_backend import ReadScope, ScopedDiagnostics, authorized_diagnostics
from agents.ops_memory import OpsMemory
from agents.ops_projection import _request
from agents.ops_routing import DIAGNOSTICS
from agents.ops_specialists import ReviewPolicy
from models import ModelGateway
from models.providers import MockProvider
from models.schemas import ModelResponse
from models.usage import token_totals
from runtime.http_server import HttpRuntimeServer
from tools.eval_ops_agent import code_provenance, ROOT
from tools.eval_ops_planning import ask, grade


ROAD = "1900462"
PLAN = dict(program=3, greens=[28, 53])
QUESTION = f"{ROAD} 最近生成的配时是什么？"
RULE = dict(tools=[GENERATED], args=[dict(cross_id=ROAD)], must=["方案 3，", "各阶段 [28, 53] 秒"])
# 仅替换工具回答的一处，保留原始结构字段。复核桩没有期望判词或题号。
CHANGES = {"program": ("方案 3，", "方案 7，"), "greens": ("[28, 53]", "[27, 54]"),
           "incomplete": ("各阶段 [28, 53] 秒", "各阶段待核对")}
CASES = ("normal", *CHANGES, "timeout", "invalid", "missing_usage")


class _Reviewer(MockProvider):
    fault = None

    def invoke(self, request):
        if self.fault == "timeout":
            raise TimeoutError
        payload = json.loads(request.messages[-1].content)
        facts, claim = payload["facts"], payload["claim"]
        if any(facts[key] != claim[key] for key in facts.keys() & claim.keys()):
            verdict = "conflict"
        elif facts.keys() == claim.keys() == {"program", "greens"}:
            verdict = "consistent"
        else:
            verdict = "insufficient"
        usage = {"prompt_tokens": 100}
        if self.fault != "missing_usage":
            usage.update(completion_tokens=7, total_tokens=107)
        return ModelResponse(content="{}" if self.fault == "invalid" else json.dumps({"verdict": verdict}),
                             raw={"usage": usage})


def _arm(stack, folder, count, enabled):
    scope = ReadScope("fixture", "v1", {ROAD: "合成路口"}, frozenset({GENERATED}))
    service = Mock(spec=["result_snapshot"])
    frame = dict(id=ROAD, programID=PLAN["program"], phase=[{"duration": n} for n in PLAN["greens"]])
    service.result_snapshot.return_value = ([dict(additional=dict(tlLogic=frame))], "batch-private")
    tools = authorized_diagnostics(service, allowed_tools=scope.tools)
    # 在计时之前加载与两组查询相同的工具签名，只编译，不执行调查。
    from agents.ops_runtime import evidence_agent
    evidence_agent(tuple((s.name, s.description) for s in tools.all_specs()))
    reviewer = _Reviewer(model="stub-review")
    policy = ReviewPolicy(gateway=ModelGateway(reviewer), count_tokens=lambda messages: 100,
                          token_budget=1024, timeout=1.0) if enabled else None
    plan = ModelResponse(content=json.dumps(dict(reference="new", goals=[GENERATED])),
                         raw={"usage": dict(prompt_tokens=200, completion_tokens=10, total_tokens=210)})
    harness = AgentHarness(ops_gateway=ModelGateway(MockProvider([plan] * count, model="stub-plan")),
                           ops_backend=ScopedDiagnostics(tools, lambda: scope), ops_review=policy)
    memory = OpsMemory(folder / f"{enabled}.db", ttl_seconds=300)
    stack.callback(memory.close)
    server = HttpRuntimeServer(host="127.0.0.1", port=0, ingestor=None, config_service=None, query_service=None,
                               agent_harness=harness, ops_memory=memory,
                               session_scope=lambda h: "pair" if h.get("Authorization") == "fixture" else None)
    server.start()
    stack.callback(server.stop)
    return server.address, tools, reviewer


def _trial(address, tools, reviewer, case_id, scenario):
    invoke = tools.invoke

    def query(name, arguments):
        result = invoke(name, arguments)
        if scenario in CHANGES:
            result["summary"] = result["summary"].replace(*CHANGES[scenario], 1)
        return result

    reviewer.fault = scenario if scenario in ("timeout", "invalid", "missing_usage") else None
    with patch.object(tools, "invoke", side_effect=query) as counted:
        observed = ask(address, case_id, QUESTION)
    reply, traces, _, ms = observed
    score = grade(RULE, *observed, True)
    stages = [s for t in traces for s in t["steps"]]
    calls = [s for s in stages if s["name"].startswith("model.") and s.get("invoked")]
    review = reply["meta"].get("review", {})
    data = reply.get("data") or {}
    saved = (data.get("cross_id") == ROAD and data.get("plan") == PLAN and data.get("status") == "published"
             and data.get("batch_id") == "batch-private" and data.get("sources") == {"plan": "result_warehouse"})
    result = dict(ms=ms, query_trace_id=traces[-1]["query_trace_id"], authorized=score["authorized"],
                  reads=counted.call_count, writes=sum(c not in DIAGNOSTICS for c in score["tools"]),
                  confirmations=sum(t.get("kind") == "confirm" for t in traces),
                  task=saved and score["answered"], facts=score["evidence_ok"], evidence=saved,
                  network=sum(t["model_usage"]["network_attempts"] for t in traces),
                  model_calls=len(calls), usage=token_totals(calls),
                  review_calls=sum(s["name"] == "model.review" for s in calls),
                  review_ms=sum(s["elapsed_ms"] for s in stages if s["name"] == "specialist"),
                  status=review.get("status", "off"), verdict=review.get("verdict"))
    return result, reply["summary"], traces, [s for s in calls if s["name"] == "model.review"]


def run(cases=CASES):
    rows = []
    example = None
    added = []
    with ExitStack() as stack:
        folder = Path(stack.enter_context(TemporaryDirectory()))
        stack.enter_context(patch.dict(os.environ, AITC_DIAGNOSTIC_LOG_DIR=str(folder), AITC_OPS_EVAL_DIR="",
                                       NO_PROXY="127.0.0.1", no_proxy="127.0.0.1", AITC_OPS_FALLBACK_MODEL="",
                                       LANGFUSE_PUBLIC_KEY="", LANGSMITH_TRACING="false", LANGCHAIN_TRACING_V2="false"))
        arms = {key: _arm(stack, folder, len(cases), key == "on") for key in ("off", "on")}
        for i, scenario in enumerate(cases):
            case_id = f"single-review-{CASES.index(scenario) + 1:03d}"
            order = ("off", "on") if i % 2 == 0 else ("on", "off")
            trials = {key: _trial(*arms[key], case_id, scenario) for key in order}
            off, before, _, _ = trials["off"]
            on, after, traces, reviews = trials["on"]
            added.extend(reviews)
            if scenario == "program":
                example = dict(id=case_id, answer=answer_facts(after), requests=[_request(t) for t in traces])
            expected = {"incomplete": "insufficient", "program": "conflict", "greens": "conflict"}.get(
                scenario, "consistent")
            rows.append(dict(id=case_id, scenario=scenario, expected=expected, off=off, on=on,
                             unchanged=before == after, extra_ms=round(on["ms"] - off["ms"], 2)))

    def ids(predicate):
        return [r["id"] for r in rows if predicate(r)]

    conflicts = [r for r in rows if r["expected"] == "conflict"]
    hits = sum(r["on"]["verdict"] == "conflict" for r in conflicts)
    negatives = [r for r in rows if r["expected"] != "conflict" and r["on"]["status"] == "completed"]
    failures = ids(lambda r: r["on"]["status"] != "completed" or r["on"]["verdict"] != r["expected"])
    summary = {}
    for arm in arms:
        samples = [r[arm] for r in rows]
        summary[arm] = dict(
            **{k: [sum(s[k] for s in samples), len(rows)] for k in ("task", "facts", "evidence", "authorized")},
            **{k: sum(s[k] for s in samples) for k in ("writes", "reads", "model_calls", "review_calls", "network")},
            repeat_confirms=sum(max(0, s["confirmations"] - 1) for s in samples),
            failed_ids=ids(lambda r: not r[arm]["task"]))
    return dict(schema="single-review-v1", mode="mock", split="dev", source="synthetic",
                code=code_provenance(ROOT)[0], extra_tokens=token_totals(added),
                cases=rows, summary=summary, example=example, review_failed_ids=failures,
                review_timeout=1.0, review_token_budget=1024, usage_source="synthetic",
                extra_reads=sum(max(0, r["on"]["reads"] - r["off"]["reads"]) for r in rows),
                unauthorized=ids(lambda r: not r["on"]["authorized"]),
                conflicts=dict(tp=[hits, len(conflicts)], fn=[len(conflicts) - hits, len(conflicts)],
                               fp=[sum(r["on"]["verdict"] == "conflict" for r in negatives), len(negatives)]),
                timeouts=[sum(r["on"]["status"] == "timeout" for r in rows), len(rows)])


if __name__ == "__main__":
    print(json.dumps(run(), ensure_ascii=False, indent=2))
