"""从同批只读绿波对照记录中提取指定路口的证据。"""

import re

from datahub.archive import filtered_records
from infra.evidence_trace import step


_REASONS = {
    "corridor_disabled": "走廊未启用",
    "outside_enabled_period": "不在启用时段",
    "feedback_stage_unverified": "反馈阶段与阶段链无法核对",
    "feedback_missing": "缺近期灯态反馈",
    "feedback_stale": "灯态反馈过期",
    "feedback_program_missing": "灯态缺少反馈方案号",
    "feedback_program_mismatch": "反馈方案与候选不一致",
    "feedback_stage_mapping_missing": "缺反馈阶段映射",
    "feedback_stage_mismatch": "反馈阶段不匹配",
    "protected_candidate": "原配时受保护",
    "publication_unverified": "无法核实原方案发布",
    "safety_fallback": "原方案触发安全回退",
    "manual_adjustment": "本轮有人工调整",
    "manual_evidence_missing": "缺人工调整前后记录",
    "overflow_evidence_missing": "缺溢出观测",
    "overflow_unverified": "无法核实溢出状态",
    "recent_overflow": "近期发生溢出",
    "corridor_conflict": "多条走廊冲突",
    "timeout": "建议超时",
    "late_result": "建议迟到",
    "recommendation_expired": "建议已失效",
    "no_common_cycle": "没有可行公共周期",
}


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[\w.:-]{1,128}", value):
        raise ValueError("invalid identifier")
    return value


def _extract(event, road, decision):
    # 走廊可能已有 recommendation，但逐口仲裁仍可因迟到、人工调整等保留原链。
    item = event["roads"][road]
    routes = item["corridors"]
    if not isinstance(routes, list) or not routes:
        raise ValueError("missing corridor")
    issues = []
    versions = {}
    for route in routes:
        review = event["corridors"][_identifier(route)]
        if not isinstance(review["members"], list) or road not in review["members"]:
            raise ValueError("inconsistent membership")
        versions[route] = _identifier(review["config_version"])
        if not isinstance(review["issues"], list):
            raise ValueError("missing review")
        for issue in review["issues"]:
            reason = _identifier(issue["reason"])
            affected = issue.get("road")
            if affected is not None and (affected not in review["members"] or not re.fullmatch("[0-9]{1,16}", affected)):
                raise ValueError("unknown issue owner")
            issues.append({"corridor_id": route, "road": affected, "reason": reason,
                           "description": _REASONS.get(reason, reason)})
    detail = {"choice": item["choice"], "read_only": True, "config_versions": versions}
    if item["choice"] == "retain_original_path" and issues:
        if any(not event["corridors"][route]["issues"] for route in routes):
            raise ValueError("missing reason for retained path")
        return dict(detail, issues=issues[:8], issue_count=len(issues))
    if item["choice"] != "compare_green_wave" or item["corridor_id"] not in versions:
        raise ValueError("invalid road choice")
    route = item["corridor_id"]
    review = event["corridors"][route]
    before, after = item["original_s"], item["proposed_s"]
    start, cycle = item["green_start_s"], review["common_cycle_seconds"]
    if (review["issues"] or type(start) is not int or type(cycle) is not int or not 0 <= start < cycle
            or not isinstance(before, list) or not isinstance(after, list) or not 0 < len(before) == len(after) <= 8
            or any(type(x) is not int or x < 0 for x in before + after)
            or sum(after) > cycle or before != (decision.get("published") or {}).get("greens")):
        raise ValueError("inconsistent comparison")
    recommendation = review["recommendation"]
    proposal = recommendation["roads"][road]
    if (recommendation["status"] != "recommended" or recommendation["batch_id"] != event["batch_id"]
            or recommendation["corridor_id"] != route or recommendation["config_version"] != versions[route]
            or recommendation["common_cycle_seconds"] != cycle or proposal["green_start_seconds"] != start
            or proposal["before"]["stage_greens_seconds"] != before or proposal["stage_greens_seconds"] != after
            or proposal["program"] != str(decision["published"]["program"])):
        raise ValueError("inconsistent recommendation")
    return dict(detail, corridor_id=route, original_s=before, proposed_s=after,
                green_start_s=start, common_cycle_seconds=cycle)


def lookup(path, road, batch, decision, audit):
    trace = decision.get("trace_id")
    with step("green_wave_lookup", cross_id=road, batch_id=batch, decision_trace_id=trace) as span:
        if not isinstance(batch, str) or not batch:
            audit.update(state="unlinked")
            span["result_status"] = audit["state"]
            return None

        # 对照记录可能先于决策行写入。不能按行相邻、相近时间或走廊级建议关联。
        detail = None
        conflict = False
        awaiting_decision = False
        for row in filtered_records(path, "batch_id", {batch}, marker=b'"aitc.green_wave_shadow"', audit=audit):
            if row.get("event") != "aitc.green_wave_shadow" or row.get("batch_id") != batch:
                continue
            try:
                if road not in row["roads"]:
                    continue
                linked = row["decision_traces"][road]
                if not trace and row["read_only"] is True and isinstance(linked, str) and linked:
                    # 对照先落日志，不能在同批决策写入前认定已经发布或采用。
                    awaiting_decision = True
                    continue
                if row["read_only"] is not True or not trace or linked != trace:
                    conflict = True
                    continue
                current = _extract(row, road, decision)
                if detail is not None and current != detail:
                    conflict = True
                detail = current
            except (KeyError, TypeError, ValueError):
                conflict = True
        if audit["state"] == "read_ok":
            audit["state"] = "matched" if detail else "no_match"
            if conflict:
                audit["state"] = "conflict"
            elif awaiting_decision:
                audit["state"] = "awaiting_decision"
            elif not trace:
                audit["state"] = "unlinked"
        span["result_status"] = audit["state"]
        if audit["state"] == "matched":
            span["choice"] = detail["choice"]
            return detail
        return None


def describe(detail, audit):
    if not detail:
        reason = {
            "unlinked": "缺唯一的同批路口决策 Trace",
            "awaiting_decision": "已见对照记录，尚缺同批决策。如仍在写入，请稍后重查",
            "no_match": "未找到本路口同批对照",
            "conflict": "同批对照记录不完整或相互冲突",
            "parse_failed": "对照日志存在坏行",
            "file_missing": "缺对照日志",
            "read_failed": "对照日志读取失败",
        }[audit["state"]]
        return f"{reason}，无法判定绿波建议。请核对该时段 server.log 中的 aitc.decision 和 aitc.green_wave_shadow。"
    if detail["choice"] == "retain_original_path":
        reasons = "、".join(dict.fromkeys(
            (i["road"] or "走廊") + " " + i["description"] for i in detail["issues"]
        ))
        return f"绿波只读对照保留原方案，原因是{reasons}。"
    return (f"绿波只读对照建议各阶段 {detail['proposed_s']} 秒，公共周期 {detail['common_cycle_seconds']} 秒，"
            f"相对参考口的协调阶段起绿偏移 {detail['green_start_s']} 秒。该建议未改写原方案。")
