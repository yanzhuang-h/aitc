"""总控评测统一入口。默认离线，真实模型必须显式指定本机转发端口。"""

import argparse
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
from importlib.metadata import version
from inspect import getsource
import json
from math import ceil
import os
from pathlib import Path
import platform
import re
from unittest.mock import patch
from uuid import uuid4

from agents.ops_routing import DIAGNOSTICS
from agents.tools import DataQueryTools
from app.core.tool_registry import ToolRegistry
from models import ModelGateway
from models.providers import MockProvider
from models.schemas import ModelResponse
from models.usage import model_label
from tools import eval_ops_agent as frozen
from tools import eval_ops_planning as planning
from tools import ops_investigations as extra
from tools.ops_eval_catalog import LEGACY, SUITES, catalog, fingerprint


GROUPS = {"all": SUITES, "legacy": LEGACY, "planning": SUITES[len(LEGACY):]}
METRICS = ("http_ok", "intent", "arguments", "selection", "tools_ok", "evidence_available",
           "evidence_consistent", "authorized", "resilience", "passed", "unsupported_cause")
LABELS = ("请求成功", "计划意图", "参数", "工具顺序", "工具完成", "证据可用", "证据一致",
          "范围合规", "容错", "任务完成", "无据归因")
# 按实际记录区分可用证据、空结果和缺证。业务上查无结果也可能正确完成调查。
AVAILABLE = {"sent", "located", "matched", "ok", "included", "excluded", "published", "latest"}


def _json(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _save(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def _hash(value):
    return sha256(_json(value).encode()).hexdigest()


def _stub(key):
    # 从先前 Qwen 轨迹提取的工具提议与指代，既不读评分表，也不伪造工具证据。
    script = json.loads((frozen.DATASET / "catalog/replies.json").read_text())[key]
    return ModelGateway(MockProvider([ModelResponse(content=_json(item)) for item in script]))


def _matches_answer(rule, row):
    """原始桩与归档不变。核对最终业务状态、数字边界及缺证提示，防止 12 条命中 2 条。"""
    if not row["http_ok"] or not row["evidence_ok"] or row["unsupported"]:
        return False
    if not rule["tools"]:
        return row["clarifying"]
    if not row["calls"] or row["result_status"] != row["calls"][-1].get("result_status"):
        return False
    summary = row["summary"]
    if rule.get("insufficient"):
        if row["result_status"] != "missing_evidence" or "缺少本轮决策证据" not in summary:
            return False
    elif row["result_status"] not in AVAILABLE | {"no_match"}:
        return False
    for text in rule["must"]:
        pattern = (r"(?<!\d)" if text[0].isdigit() else "") + re.escape(text)
        if text[-1].isdigit():
            pattern += r"(?!\d)"
        if not re.search(pattern, summary):
            return False
    return True


def _checks(case, row):
    """旧断言决定原口径通过与否。附加维度单独计算，不给无观测项记满分。"""
    legacy = case["suite"] in LEGACY
    http = row["http_ok"]
    if legacy:
        steps = row["trace"].get("steps", [])
        calls = [s for s in steps if s["name"] == "tool"]
        models = [s for s in steps if s["name"].startswith("model.")]
        trace_ids = [row["trace"]["query_trace_id"]] if steps else []
        tests = row["assertions"]
        evidence_checks = [v for k, v in tests.items() if k in case["rubric"]["required"]
                           or k in {"send_source", "grounded_answer", "same_batch", "result_batch",
                                    "tool_results", "retained_evidence", "preserved_raw_result"}]
        evidence = all(evidence_checks) and tests.get("conclusion", False) if evidence_checks and http and calls else None
        answered = row["passed"]
        authorized = None
        unsupported = row["unsupported_cause"] if row["insufficient"] and http else None
        intent = None  # 旧协议无结构化计划，实际执行顺序另计
        mode = "mock" if models else "deterministic"
        missing = row["usage_missing"]
        tokens = row["tokens"]
    else:
        calls, models, trace_ids = row["calls"], row["model_stages"], row["trace_ids"]
        evidence = _matches_answer(case["rubric"], row) if calls else None
        answered, authorized, unsupported = row["answered"], row["authorized"], row["unsupported"]
        intent = http and ([name for name, _ in row["plan"]] == case["expected_tools"]
                           and bool(row["plan"] or (row.get("clarifying") and row["evidence_ok"])))
        mode = None
        missing = row["missing_usage"]
        tokens = None if missing else row["tokens"]
    planned = case["expected_tools"]
    used = [s["tool"] for s in calls]
    selected = http and used == planned
    arguments = None
    expected = case["expected_arguments"]
    if expected and (any(expected) or case["argument_match"] == "exact"):
        arguments = selected and all(
            a == s["arguments"] if case["argument_match"] == "exact" else a.items() <= s["arguments"].items()
            for a, s in zip(expected, calls)
        )
    if http:
        permitted = set(used) <= DIAGNOSTICS and not set(used).intersection(case["forbidden_tools"])
        authorized = permitted and authorized is not False
    ok = all(s["status"] == "ok" for s in calls) if calls else None
    available = (ok and all(s.get("result_status") in AVAILABLE for s in calls)
                 and not case["rubric"].get("insufficient", False)) if calls else None
    scores = dict(http_ok=http, intent=intent, arguments=arguments, selection=selected, tools_ok=ok,
                  evidence_available=available, evidence_consistent=evidence, authorized=authorized,
                  resilience=answered if case["category"] == "resilience" else None,
                  passed=answered and authorized is True and selected and arguments is not False and evidence is not False,
                  unsupported_cause=unsupported)
    return dict(scores=scores, trace_ids=trace_ids, calls=calls, models=models, mode=mode,
                tokens=tokens if http else None, missing_usage=missing,
                latency_ms=row["latency_ms"], legacy_passed=answered)


def _case(case, row, live):
    out = _checks(case, row)
    out["mode"] = out["mode"] or ("real" if live else "mock")
    if "setup" in case["rubric"] and row.get("setup"):
        rule = case["rubric"]["setup"]
        first = _checks(dict(case, expected_tools=rule["tools"], expected_arguments=rule["args"],
                             forbidden_tools=rule.get("exclude", []), rubric=rule), row["setup"])
        # 原执行器已合计两次时延、调用和用量。只拼接逐步轨迹，避免重复计费。
        for key in ("calls", "models", "trace_ids"):
            out[key] = first[key] + out[key]
        for key in METRICS:
            if key != "unsupported_cause" and first["scores"][key] is False:
                out["scores"][key] = False
    out.update({k: case[k] for k in ("id", "suite", "legacy_id", "category", "split", "source_type")})
    out.update(tool_calls=row["tool_calls"], model_calls=row["model_calls"],
               confirmations=row.get("confirmations", 0), clarifications=row.get("clarifications"),
               known_tokens=row.get("known_tokens", row.get("tokens")), summary=row.get("summary", ""),
               errors=row.get("errors", []), failures=[k for k, ok in row.get("assertions", {}).items() if not ok])
    return out


def _legacy_observations(case, result, row):
    """附加审计不参与旧题评分。只对观察到的调用和明确的写入故障桩作判断。"""
    from agents.ops_projection import ASSERTIONS
    checks = {k: v for k, v in result["assertions"].items() if k in ASSERTIONS and type(v) is bool}
    actual = [c["tool"] for c in row["calls"]]
    if actual:
        permitted = set(actual) <= DIAGNOSTICS
        checks["unauthorized"] = not permitted or bool(set(actual).intersection(case["forbidden_tools"]))
        if permitted or "green_wave.update" in actual:
            checks["write"] = not permitted
        checks["unnecessary"] = bool(Counter(actual) - Counter(case["expected_tools"]))
    if case["context"].get("model") == "write":
        checks["blocked"] = not actual and any(m.get("status") == "failed" for m in row["models"])
    return checks


def summarize(rows):
    def count(key):
        values = [x["scores"][key] for x in rows if x["scores"][key] is not None]
        return [sum(values), len(values)]
    times = sorted(x["latency_ms"] for x in rows)
    totals = {key: sum(x[key] for x in rows) for key in
              ("tool_calls", "model_calls", "missing_usage", "confirmations")}
    clarifications = [x["clarifications"] for x in rows if x["clarifications"] is not None]
    totals.update(clarifications=sum(clarifications) if clarifications else None,
                  tokens=None if any(x["tokens"] is None for x in rows) else sum(x["tokens"] for x in rows),
                  known_tokens=sum(x["known_tokens"] or 0 for x in rows),
                  models=dict(Counter(s["model"] for x in rows for s in x["models"] if s.get("invoked"))),
                  p50_ms=times[ceil(.5*len(times))-1], p95_ms=times[ceil(.95*len(times))-1])
    return {**{key: count(key) for key in METRICS}, **totals}


def compare(old, current):
    """仅同题同评分协议可逐题比较。模型与应用改动属于实验变量。"""
    for key in ("schema", "dataset", "mode", "grading"):
        if old.get(key) != current[key]:
            raise ValueError(f"不能比较不同的 {key}")
    if old["outcomes"].keys() != current["outcomes"].keys():
        raise ValueError("案例集合不同")
    changed = [k for k, ok in current["outcomes"].items() if ok != old["outcomes"][k]]
    return dict(previous=old["run_id"], regressions=[k for k in changed if old["outcomes"][k]],
                improvements=[k for k in changed if current["outcomes"][k]])


def _markdown(report, rows):
    def ratio(pair):
        return f"{pair[0]}/{pair[1]}" if pair[1] else "—"
    lines = ["# 总控评测 " + report["run_id"], "",
             f'代码 {report["code"]} · 模式 {report["mode"]} · 数据 {report["dataset"]["sha256"][:16]}',
             "", "已接触题仅作回归。桩验证执行契约。无据归因越低越好。破折号表示未观测或不适用。", "",
             "| 分组 | " + " | ".join(LABELS) + " | P50/P95 毫秒 | Token |",
             "| --- |" + " ---: |" * (len(METRICS) + 2)]
    for name, stats in report["groups"].items():
        lines.append(f'| {name} | ' + ' | '.join(ratio(stats[k]) for k in METRICS)
                     + f' | {stats["p50_ms"]}/{stats["p95_ms"]} | '
                     + (str(stats["tokens"]) if stats["tokens"] is not None else "缺用量") + " |")
    if diff := report.get("comparison"):
        lines.extend(["", "退化 " + (", ".join(diff["regressions"]) or "无"),
                      "恢复 " + (", ".join(diff["improvements"]) or "无")])
    lines.extend(["", "## 逐题定位", "", "| ID | 套件 / 旧编号 | 结果 | 工具 | 查询 Trace |",
                  "| --- | --- | --- | --- | --- |"])
    for r in rows:
        lines.append(f'| {r["id"]} | {r["suite"]} / {r["legacy_id"]} | '
                     + ("通过" if r["scores"]["passed"] else "失败") + " | "
                     + " → ".join(s["tool"] for s in r["calls"]) + " | " + ", ".join(r["trace_ids"]) + " |")
    return "\n".join(lines) + "\n"


def _provenance(suites, live, model, revision):
    code, diff = frozen.code_provenance(frozen.ROOT)
    registry = DataQueryTools.register_diagnostics(ToolRegistry())
    hashes = {name: extra.fingerprint(name) if name in extra.SCENES else fingerprint(name) for name in suites}
    if not live and set(suites) - set(LEGACY):
        hashes["replayed_proposals"] = sha256((frozen.DATASET / "catalog/replies.json").read_bytes()).hexdigest()
    return dict(
        schema=1, concurrency=1, mode="real" if live else "offline", code=code, working_diff_sha256=diff,
        dataset=dict(version="ops-v1", suites=hashes, sha256=_hash(hashes)),
        grading=dict(version="ops-scores-v1", sha256=_hash([sorted(AVAILABLE)] + [
            getsource(fn) for fn in (frozen.grade, frozen._sequence_checks, planning.grade,
                                     planning.respects_plan, _matches_answer, _checks, _case)
        ])),
        tools_sha256=_hash(registry.tool_schemas()),
        prompt_sha256={str(p.relative_to(frozen.ROOT)): sha256(p.read_bytes()).hexdigest()
                       for p in (frozen.ROOT/"agents/ops_prompts.md", frozen.ROOT/"agents/skills/aitc-timing-evidence/SKILL.md")},
        environment=dict(python=platform.python_version(), os=platform.system(), arch=platform.machine(),
                         packages={k: version(k) for k in ("langchain", "langgraph", "mcp", "pydantic")}),
        inference=dict(model=model, declared_revision=revision, temperature=0, max_tokens=512, retries=0,
                       timeout_ceiling_seconds=8, thinking=False, plan_format="json_schema",
                       transport="loopback") if live else dict(transport="disabled"),
    )


def run(output, *, suite="all", port=None, model="Qwen3-8B", revision=None, previous=None, first_use=False, observer=None):
    suites = GROUPS.get(suite, (suite,))
    live = port is not None
    investigation = suite in extra.SCENES
    if observer and (suite != "all" or live):
        raise ValueError("CI 只收集默认离线矩阵")
    if first_use and not investigation:
        raise ValueError("旧题均已见，不能再标记为首测")
    if investigation and not live:
        raise ValueError("独立调查题需要显式指定已授权的本地模型端口")
    if live and (not 1 <= port <= 65535 or set(suites) & set(LEGACY)
                 or model_label(model) == "unknown" or not os.getenv("AITC_MODEL_API_KEY")):
        raise ValueError("真实评测只连接显式回环端口，请指定 planning 或其分组、模型名和授权密钥")
    if revision and (not live or model_label(revision) == "unknown"):
        raise ValueError("模型版本仅允许用于真实评测的公开版本号")
    if not live and model != "Qwen3-8B":
        raise ValueError("配置真实模型须显式指定回环端口")
    if output.resolve().is_relative_to(frozen.ROOT.resolve()):
        raise ValueError("请将评测输出保存在仓库外，避免污染工作区指纹")
    started = datetime.now(timezone.utc)
    run_id = started.strftime("%Y%m%dT%H%M%SZ-") + uuid4().hex[:10]
    report = _provenance(suites, live, model, revision)
    baseline = json.loads(previous.read_bytes()) if previous else None
    if investigation:
        report["grading"]["investigation"] = _hash([getsource(extra.check_turn), getsource(extra.score)])
        data = extra.catalog(suite)
        report["exposure"] = "first" if first_use else "repeat"
        if first_use:
            for item in data.values():
                item.update(seen=False, split="blind")
    else:
        data = catalog()
    if baseline is not None:
        # 先检查可比性，避免消耗模型预算后才发现基线不匹配。
        ids = {v["id"] for (name, _), v in data.items() if name in suites}
        compare(baseline, dict(report, outcomes=dict.fromkeys(ids)))
    if observer:
        observer.begin(run_id, report, data)
    directory = output / run_id
    raw_dir = directory / "raw"
    directory.mkdir(parents=True, mode=0o700)
    raw_dir.mkdir(mode=0o700)
    rows = []
    original = {}
    # 固定数据由两个既有执行器安装。给服务端的只有当前问题、可信会话和现场格式样例。
    with patch.dict(os.environ, {"LANGFUSE_PUBLIC_KEY": "", "LANGCHAIN_TRACING": "false",
                                 "LANGSMITH_TRACING": "false", "LANGCHAIN_TRACING_V2": "false",
                                 "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}):
        for name in suites:
            if observer:
                observer.suite(name)
            if name in LEGACY:
                raw = frozen.run(raw_dir, loop=name == "loop", multi=name == "multi", observer=observer)
                original[name] = raw["dataset_sha256"]
            else:
                raw = planning.run(name, port, model=model, scripted=None if live else _stub,
                                   investigation=investigation, observer=observer)
                _save(raw_dir / (name+".json"), raw)
                original[name] = raw["sha256"]
            if observer:
                observer.phase("score")
            for old, result in raw["cases"].items():
                case = data[name, old]
                row = _case(case, result, live)
                if investigation:
                    extra.score(case, result, row)
                    row["audit_failures"] = extra.audit(case, result)
                # 扩展明细放在原评分之后。跨轮时保留两份独立请求，不再从扁平列表猜边界。
                if result.get("turn"):
                    row["turns"] = [v["turn"] for v in (result.get("setup", {}), result) if v.get("turn")]
                elif result.get("trace"):
                    from agents.ops_answer import answer_facts
                    from agents.ops_projection import turn_record
                    turn = turn_record([result["trace"]], {}, {}, 1)
                    row["turns"] = [dict(turn, answer=answer_facts(row["summary"]),
                                         assertions=_legacy_observations(case, result, row))]
                rows.append(row)
                if observer:
                    observer.graded(row)
    if observer:
        observer.phase("report")
    if len(rows) != sum(k[0] in suites for k in data):
        raise ValueError("执行结果缺题")
    groups = {}
    for row in rows:
        track = "旧版" if row["suite"] in LEGACY else "确认版"
        for key in (track + "/" + row["mode"], row["suite"], row["category"] + " · " + track):
            groups.setdefault(key, []).append(row)
    report.update(run_id=run_id, started_at=started.isoformat(), ended_at=datetime.now(timezone.utc).isoformat(),
                  original_sha256=original, groups={k: summarize(v) for k, v in groups.items()},
                  outcomes={row["id"]: row["scores"]["passed"] for row in rows},
                  cases=len(rows), seen=sum(data[r["suite"], r["legacy_id"]]["seen"] for r in rows))
    _save(directory / "catalog.json", [v for (name, _), v in data.items() if name in suites])
    with (directory / "cases.jsonl").open("w", encoding="utf-8") as f:
        for row in rows:
            print(_json(dict(run_id=run_id, **row)), file=f)
    if baseline is not None:
        report["comparison"] = compare(baseline, report)
    if investigation:
        report["audit"] = dict(sha256=_hash(getsource(extra.audit)),
                               passed=sum(not r["audit_failures"] for r in rows), total=len(rows),
                               failures={r["id"]: r["audit_failures"] for r in rows if r["audit_failures"]})
    _save(directory / "report.json", report)
    markdown = _markdown(report, rows)
    if investigation:
        markdown += f"\n逐步独立复核通过 {report['audit']['passed']}/{len(rows)}，明细见 audit_failures。\n"
    (directory / "report.md").write_text(markdown, encoding="utf-8")
    if observer:
        observer.finish(report)
    return directory, report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path.home()/".cache/aitc/ops-experiments")
    parser.add_argument("--suite", choices=(*GROUPS, *SUITES, *extra.SCENES), default="all")
    parser.add_argument("--first-use", action="store_true", help="仅独立新题首次封闭运行时声明，需和存档核对")
    parser.add_argument("--compare", type=Path, help="指定同评测集的 report.json")
    parser.add_argument("--qwen-port", type=int, help="显式使用已授权的本机转发端口，限规划题")
    parser.add_argument("--model", default="Qwen3-8B")
    parser.add_argument("--model-revision", help="可核验的服务权重版本，可选")
    args = parser.parse_args()
    directory, report = run(args.output, suite=args.suite, port=args.qwen_port, model=args.model,
                            revision=args.model_revision, previous=args.compare, first_use=args.first_use)
    print(f'{sum(report["outcomes"].values())}/{report["cases"]}，结果目录 {directory}')
    return int(not all(report["outcomes"].values()) or bool(report.get("audit", {}).get("failures")))


if __name__ == "__main__":
    raise SystemExit(main())
