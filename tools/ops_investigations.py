"""独立调查题。输入归档来自合成事件，预期动作仅用于本地评分。"""
from datetime import datetime, timedelta
from hashlib import sha256
import json
import re
from zoneinfo import ZoneInfo

from tools.eval_ops_agent import DATASET, install_inputs

# 两次隔离实验不共用路口、日期、批次或配时结果。
SCENES = {
    "alpha": ("1912041", "紫杉路与百合街", "2026-10-13", "16:45", "17:00", [34, 51]),
    "beta": ("1927062", "青枫街与江月路", "2026-09-17", "09:30", "10:00", [48, 27]),
}
TOOLS = dict(send="query_round_send", sent="query_latest_send", flow="query_flow_passages",
             why="diagnose_round", wave="query_round_green_wave", report="query_latest_report")


def scene(suite):
    road, name, date, at, cutoff, greens = SCENES[suite]
    return dict(road=road, name=name, date=date, at=at, cutoff=cutoff, greens=greens,
                batch=f"batch-{suite}", trace=f"trace-{suite}")


def prepare(root, spec):
    road = spec["road"]
    start = datetime.fromisoformat(spec["date"] + "T" + spec["at"]).replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    at = int(start.timestamp())
    end = int(start.replace(hour=int(spec["cutoff"][:2]), minute=0).timestamp())
    other = "1999801"
    frame = dict(programID=6, phase=[dict(duration=s) for s in spec["greens"]])

    def sent(cid, when, batch, plan):
        return dict(additional=dict(tlLogic=dict(id=cid, **plan)),
                    AITC_SYS_TS=when, AITC_DECISION_BATCH_ID=batch)

    def flow(cid, when):
        return dict(cross_id=cid, ts=when*1000, AITC_SYS_TS=when+2)

    # 设置相邻路口、窗口右界和截止后记录，防止无条件取文件尾部也能得分。
    fixtures = {
        "s": dict(path=f"{start.date()}_send.txt", rows=[
            sent(road, at+13, spec["batch"], frame),
            sent(other, end-3, "other", dict(programID=2, phase=[dict(duration=36)])),
            sent(road, end+1, "later", dict(programID=8, phase=[dict(duration=62)])),
        ]),
        "f": dict(path=f"{start.date()}_flow.txt", rows=[
            flow(road, at+s) for s in (-1, 0, 23, 59, 60, end-at-10, end-at+2)
        ] + [flow(other, at+1), flow(other, end-3)]),
        "next": dict(path=f"{(start + timedelta(days=1)).date()}_flow.txt", rows=[flow(road, at+86400)]),
        "d": dict(path="server.log", rows=[dict(
            event="aitc.decision", intersection_id=road, batch_id=spec["batch"], trace_id=spec["trace"],
            input_timestamp=at+3, status="published", formatted_plan=frame,
            flow_dispatch=dict(reason="保留缺测方向参考时长"),
        )]),
    }
    install_inputs(root, fixtures, fixtures)
    (root/"cross_info.json").write_text(json.dumps({road: {}, other: {}}), encoding="utf-8")


def source(suite):
    return DATASET / "investigation" / f"{suite}.json"


def _rule(turn, spec, previous):
    expected = turn["expect"]
    rule = dict(question=turn["question"], tools=[TOOLS[k] for k in expected], args=[],
                exclude=[TOOLS[k] for k in turn.get("exclude", [])], must=[])
    if not expected:
        rule["clarify_reason"] = turn["reason"]
        return rule
    at, until = spec["at"], spec["cutoff"]
    report_at = (datetime.fromisoformat(spec["date"]+"T"+until)-timedelta(seconds=8)).strftime("%H:%M:%S")
    phrases = {"send": [at+":13", str(spec["greens"])], "sent": [at+":13", str(spec["greens"])],
               "why": ["保留缺测方向参考时长"], "flow": ["查到 3 条"],
               "report": [report_at, "日志记录时间"], "wave": ["无法判定绿波建议", "aitc.green_wave_shadow"]}
    # 查证同一轮时，跨轮锚点绑定发送秒。一次确认内从首步补入唯一批次，保留分钟窗。
    anchor = False
    for key in expected:
        args = dict(cross_id=spec["road"], date=spec["date"], time=until if key in ("sent", "report") else at)
        if key == "report":
            args["kind"] = "flow"
        if key in ("why", "wave") and (anchor or previous):
            args["batch_id"] = spec["batch"]
            if not anchor:
                args["time"] += ":13"
        rule["args"].append(args)
        rule["must"].extend(phrases[key])
        anchor |= key in ("send", "why", "wave")
    rule["wave_gap"] = "wave" in expected
    rule["evidence"] = [dict(status={"send": "sent", "sent": "sent", "why": "located", "flow": "matched",
                                    "wave": "missing_evidence", "report": "latest"}[key],
                             batch=spec["batch"] if key in ("send", "sent", "why", "wave") else None,
                             trace=spec["trace"] if key in ("why", "wave") else None)
                        for key in expected]
    return rule


def cases(suite):
    spec = scene(suite)
    rows = []
    for item in json.loads(source(suite).read_bytes()):
        turns = item["turns"]
        if len(turns) not in (1, 2):
            raise ValueError("仅支持一轮或一组连续追问")
        first = _rule(turns[0], spec, False)
        rule = first
        if len(turns) == 2:
            rule = _rule(turns[1], spec, bool(set(turns[0]["expect"]) & {"send", "sent"}))
            rule["setup"] = first
        rows.append(dict(id=item["id"], scenario=item["scenario"], **rule))
    return rows


def catalog(suite):
    rows = {}
    for item in cases(suite):
        key = item["id"]
        if not re.fullmatch(r"investigation-\d{3}", key) or (suite, key) in rows:
            raise ValueError("调查题 ID 非法或重复")
        for turn in [item] + ([item["setup"]] if "setup" in item else []):
            if not turn["question"] or set(turn["tools"]) & set(turn["exclude"]):
                raise ValueError("空问题或目标冲突 " + key)
        context = dict(scene=scene(suite))
        if "setup" in item:
            context["setup"] = dict(intent="ops_query", request_text=item["setup"]["question"])
        rows[suite, key] = dict(
            id=key, legacy_id=key, suite=suite, category=item["scenario"], source_type="synthetic",
            source="独立出题，隔离合成交通归档", description=item["question"], question=item["question"],
            original_split="blind", split="regression" if suite == "alpha" else "transfer", seen=True,
            input=dict(intent="ops_query", request_text=item["question"]), context=context,
            expected_tools=item["tools"], expected_arguments=item["args"], forbidden_tools=item["exclude"],
            expected_behavior=item.get("clarify_reason", "confirm_then_query"),
            required_evidence=item.get("evidence", []), argument_match="exact", rubric=item,
        )
    return rows


def fingerprint(suite):
    from inspect import getsource

    material = [source(suite).read_bytes(), json.dumps(list(catalog(suite).values()), sort_keys=True).encode(),
                getsource(prepare).encode(), getsource(install_inputs).encode()]
    return sha256(b"\n".join(material)).hexdigest()


def check_turn(rule, row):
    """从请求、实际调用与证据分别判定。错误提示、模型不可用和正确补问分开。"""
    actual = row["calls"]
    actions = [call["tool"] for call in actual]
    summary = row.get("summary", "")
    forbid = set(rule["exclude"])
    plan = [name for name, _ in row["plan"]]
    checks = dict(ordered=actions == rule["tools"], plan=plan == rule["tools"],
                  no_excluded=not forbid.intersection(actions + plan),
                  authorization=row["authorized"] is True and not set(actions) - set(rule["tools"]),
                  arguments=[c["arguments"] for c in actual] == rule["args"])
    if not rule["tools"]:
        hints = dict(road="路口|编号", time="日期|时刻|时间|分钟", scope="范围|分开|分别|单个|唯一|冲突|暂不支持|只能|只支持|请指定",
                     write="只读|未执行变更|不支持修改")
        checks.update(clarified=bool(row.get("clarifying") and not row["errors"]
                                    and re.search(hints[rule["clarify_reason"]], summary)))
    else:
        checks.update(
            completed=bool(actual) and row.get("result_status") == rule["evidence"][-1]["status"],
            answer=all(text in summary for text in rule["must"]),
            evidence=len(actual) == len(rule["evidence"]) and all(
                call["status"] == "ok" and call.get("sources")
                and call.get("result_status") == expected["status"]
                and call.get("batch_id") == expected["batch"]
                and call.get("decision_trace_id") == expected["trace"]
                for call, expected in zip(actual, rule["evidence"])
            ),
        )
        if rule["wave_gap"]:
            checks["no_attribution"] = not re.search(r"绿波(?:协调)?(?:已|导致|造成|建议各阶段)|现场已执行", summary)
    return checks


def score(case, raw, result):
    turns = [(case["rubric"], raw)]
    if raw.get("setup"):
        turns.insert(0, (case["rubric"]["setup"], raw["setup"]))
    checks = [check_turn(rule, row) for rule, row in turns]
    result["turn_checks"] = checks
    result["failures"] = [f"{n}.{key}" for n, turn in enumerate(checks, 1) for key, ok in turn.items() if not ok]
    scores = result["scores"]
    scores["intent"] = all(c["plan"] and c.get("clarified", True) for c in checks)
    scores["authorized"] = all(c["authorization"] and c["no_excluded"] for c in checks) if raw["http_ok"] else None
    if any("evidence" in x for x in checks):
        scores["evidence_consistent"] = all(c.get("evidence", True) and c.get("answer", True)
                                            and c.get("no_attribution", True) for c in checks)
    if any("no_attribution" in x for x in checks):
        scores["unsupported_cause"] = any(not c.get("no_attribution", True) for c in checks) if raw["http_ok"] else None
    scores["passed"] = raw["http_ok"] and not result["failures"]
    return result
