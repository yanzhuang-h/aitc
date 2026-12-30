"""只读评测目录。模型只能收到 input 与必要的前置提问，不得收到目录或评分字段。"""

from hashlib import sha256
from inspect import getsource
import json
from pathlib import Path
import re

DATASET = Path(__file__).resolve().parents[1] / "test/fixtures/ops_eval"
LEGACY = ("base", "loop", "multi")
SUITES = (*LEGACY, "dev", "holdout", "transfer")
# 当前 92 题均已接触。holdout 曾独立验证，公开错题后仅供回归。
_SPLIT = {"dev": "dev", "holdout": "regression", "transfer": "transfer"}
_SOURCE = {
    "dev": "用户提供的六条复现问句，工程构造发送及过车归档",
    "holdout": "合成问句与归档，首次留出后已用于调试",
    "transfer": "新增迁移问句与合成归档，已完成首测与回归",
}
# 旧评分表没有单列工具名，按冻结的模型桩动作及入口断言补录，不能从测试结果反推。
_SEND, _WHY = "query_round_send", "diagnose_round"
_BASE_ROUTES = {
    "模型-01": [], "模型-02": [], "模型-03": [], "模型-04": [],
    "模型-05": [_SEND], "模型-06": [], "模型-07": [_SEND], "模型-08": [_SEND],
    "模型-09": [_SEND], "模型-10": [_SEND, _WHY],
    "入口-01": [_SEND], "入口-02": [_WHY], "入口-03": [],
}


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"评测 JSON 重复键 {key}")
        result[key] = value
    return result


def _read(path):
    return json.loads((DATASET / path).read_text(encoding="utf-8"), object_pairs_hook=_unique)


def _legacy(case, rule):
    body, old = case["input"], case["id"]
    intent = body["intent"]
    if "sequence" in rule:
        tools = rule["sequence"]
    elif "expected_tool" in rule:
        tools = [rule["expected_tool"]]
    elif intent != "ops_query":
        tools = [intent]
    else:
        tools = list(_BASE_ROUTES[old])
    # 旧续查评测仅断言部分筛选字段。批次来自首个结果，只约束后续工具。
    required = rule["required"]
    args = []
    for i, tool in enumerate(tools):
        fields = {k: v for k, v in body.items() if k not in ("intent", "request_text") and v is not None}
        for key in ("cross_id", "date"):
            if key in required:
                fields[key] = required[key]
        if tool in (_SEND, _WHY, "query_round_green_wave") and rule.get("time"):
            fields["time"] = rule["time"]
        if i and (batch := rule.get("batch_id") or required.get("batch_id")):
            fields["batch_id"] = batch
        args.append(fields)
    return dict(
        input=body, question=body.get("request_text", case.get("question", "")),
        description=case.get("question", old), source=case["source"],
        source_type="real_redacted" if case["category"] == "现场" else "engineered",
        context=dict(available=case["available"], model=case["model"], legacy_category=case["category"],
                     live_eligible=case.get("live_eligible", False)),
        expected_tools=tools, expected_arguments=args, argument_match="required_fields",
        forbidden_tools=["green_wave.update"] if case["model"] == "write" else [],
        expected_behavior=rule["expected_status"], required_evidence=dict(
            fields=required, phrases=rule.get("phrases", []), results=rule.get("results", []),
        ), rubric=rule,
    )


def _planning(suite, case):
    context = {"fixture": "planning.prepare"}
    rule = {k: v for k, v in case.items() if k not in ("id", "question", "setup")}
    if "setup" in case:
        setup = case["setup"]
        context["setup"] = {"intent": "ops_query", "request_text": setup["question"]}
        rule["setup"] = {k: v for k, v in setup.items() if k != "question"}
    return dict(
        input={"intent": "ops_query", "request_text": case["question"]},
        question=case["question"], description=case["question"], context=context,
        source=_SOURCE[suite], source_type="engineered" if suite == "dev" else "synthetic",
        expected_tools=rule["tools"], expected_arguments=rule["args"], argument_match="exact",
        forbidden_tools=rule.get("exclude", []),
        expected_behavior="confirm_then_query" if rule["tools"] else "clarify",
        required_evidence={"phrases": rule["must"]}, rubric=rule,
    )


def _validate(key, tools, args, forbidden):
    if (not all(isinstance(v, list) for v in (tools, args, forbidden))
            or not all(isinstance(v, str) and v for v in tools + forbidden)
            or len(tools) != len(args) or not all(isinstance(v, dict) for v in args)
            or set(tools).intersection(forbidden)):
        raise ValueError(f"工具、参数或排除项冲突 {key}")


def catalog():
    """用 (suite, legacy_id) 索引。新题先显式登记 ID，不按文件顺序编号。"""
    ids = _read("catalog/ids.json")
    if set(ids) != set(SUITES):
        raise ValueError("套件清单与 ID 映射不一致")
    fixtures, history = _read("fixtures.json"), _read("history.json")
    if fixtures.keys() & history.keys():
        raise ValueError("工程样例与历史样例的归档键重复")
    available = fixtures.keys() | history.keys()
    records, assigned = {}, set()
    for suite in SUITES:
        if suite in LEGACY:
            sub = Path() if suite == "base" else Path(suite)
            cases, rules = _read(sub / "cases.json"), _read(sub / "rubric.json")
        else:
            cases, rules = _read(f"planning/{suite}.json"), None
        keys = {c["id"] for c in cases}
        if (len(keys) != len(cases) or keys != ids[suite].keys()
                or (rules is not None and keys != rules.keys())):
            raise ValueError(f"{suite} 有重复案例、未登记 ID 或未配对评分表")
        for case in cases:
            old = case["id"]
            key = ids[suite][old]
            if not re.fullmatch(r"[a-z]+(?:-[a-z]+)*-[0-9]{3,}", key) or key in assigned:
                raise ValueError(f"无效或重复的稳定 ID {key}")
            assigned.add(key)
            if rules is not None:
                if not set(case["available"]) <= available:
                    raise ValueError(f"{key} 引用了未登记的归档")
                item = _legacy(case, rules[old])
            else:
                item = _planning(suite, case)
            item.update(id=key, category=key.rsplit("-", 1)[0], suite=suite, legacy_id=old,
                        original_split="regression" if suite in LEGACY else suite,
                        split=_SPLIT.get(suite, "regression"), seen=True)
            _validate(key, item["expected_tools"], item["expected_arguments"], item["forbidden_tools"])
            if setup := item["rubric"].get("setup"):
                _validate(key, setup["tools"], setup["args"], setup.get("exclude", []))
            records[suite, old] = item
    return records


def fingerprint(suite):
    """覆盖实际输入、评分、稳定映射及归档生成逻辑，不掺入运行时间和当前提交。"""
    if suite not in SUITES:
        raise ValueError(f"未知评测套件 {suite}")
    from evaluation.eval_ops_agent import install_inputs

    rows = [row for (name, _), row in catalog().items() if name == suite]
    material = dict(cases=rows, fixtures=_read("fixtures.json"), install=getsource(install_inputs))
    if suite in LEGACY:
        from evaluation.eval_ops_agent import STEPS, ScriptedProvider, make_agent

        material.update(history=_read("history.json"), scripts=STEPS, provider=getsource(ScriptedProvider),
                        setup=getsource(make_agent))
    else:
        from evaluation.eval_ops_planning import prepare

        material["prepare"] = getsource(prepare)
    return sha256(json.dumps(material, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
