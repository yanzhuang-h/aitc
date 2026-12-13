"""总控离线核对。只比较同批证据，不修改单口候选或产生执行许可。"""

from collections import defaultdict
from datetime import datetime, timedelta, timezone

from lib.data_ANS.phase_service import _recent_overflow


def _index(records, batch_id, key):
    rows = {}
    for row in records:
        if not isinstance(row, dict) or row.get("batch_id") != batch_id:
            raise ValueError(f"{batch_id} 不能混入其他批次的记录")
        road = row.get(key)
        if not isinstance(road, str) or not road or road in rows:
            raise ValueError(f"{batch_id} 缺路口编号或存在重复记录 {road}")
        rows[road] = row
    return rows


def _overflow_reason(events, captured):
    # 单口策略用近期溢出告警限制绿时调节。告警方向不能反推哪条上游车道应截流。
    if not isinstance(events, dict) or "trace_summary" in events or "trace_omitted" in events:
        return "overflow_evidence_missing"
    now = captured // 1000
    for key, event in events.items():
        if not key.startswith("overflow_"):
            continue
        if not isinstance(event, dict):
            return "overflow_unverified"
        raw = str(event.get("createTime", ""))
        if not raw.isdecimal() and str(event.get("state")) != "1":
            continue
        try:
            # 回放地点的时区不能改变历史事件年龄。TCP 预警在 DataHub 已规整为秒。
            reported = int(raw) if raw.isdecimal() else int(datetime.strptime(
                raw, "%Y-%m-%d %H:%M:%S"
            ).replace(tzinfo=timezone(timedelta(hours=8))).timestamp())
        except (ValueError, OverflowError, OSError):
            return "overflow_unverified"
        if reported > now:
            return "overflow_unverified"
        if _recent_overflow({key: {"createTime": str(reported)}}, now):
            return "recent_overflow"
    return None


def _road_issues(entry, decision, final, captured):
    candidate = entry["candidate"]
    stages = candidate["stages"]
    latest = entry["feedback"]["history"][-1].get("stage_no")
    # 推荐是原策略的输出。影子核对还须证明反馈阶段属于本路口本批的阶段链。
    if latest is None or str(latest) in ("", "-1") or not any(
        stage.get("stage_no") is not None and str(stage["stage_no"]) == str(latest) for stage in stages
    ):
        yield "feedback_stage_unverified"
    permission = decision.get("flow_dispatch")
    if not isinstance(permission, dict):
        permission = {}
    if candidate.get("mode") != "observed_flow" or permission.get("mode") != "observed_flow":
        yield "protected_candidate"
    if decision.get("status") != "published" or permission.get("program") != candidate["program"]:
        yield "publication_unverified"
    snapshot = decision.get("traffic_snapshot") or decision.get("input_request")
    events = snapshot.get("overflow_map") if isinstance(snapshot, dict) else None
    reason = _overflow_reason(events, captured)
    if reason:
        yield reason
    # flow_control_final 中的两份向量包围人工调整步骤。不能拿单口与最终值的差代替。
    if final.get("state") != candidate["program"] or final.get("phase_names") != [
        stage.get("phase") for stage in stages
    ]:
        yield "final_layout_unverified"
        return
    before = final.get("before_floating")
    after = final.get("after_floating_before_bounds")
    if not all(isinstance(v, list) and len(v) == 10 and all(type(t) is int for t in v)
               and str(v[9]) == candidate["program"] for v in (before, after)):
        yield "manual_evidence_missing"
    elif before != after:
        yield "manual_adjustment"
    elif before[:len(stages)] != [stage["green_s"] for stage in stages]:
        yield "other_adjustment"


def _timing_reason(received, captured, now, deadline, expires):
    if received is None:
        return "timeout" if now >= deadline else "pending"
    if type(received) is not int or received < captured:
        raise ValueError("建议接收时间必须是采集之后的毫秒时间戳")
    if received > now:
        return "timeout" if now >= deadline else "pending"
    if received >= deadline:
        return "late_result"
    if now >= deadline:
        return "deadline_elapsed"
    if now >= expires:
        return "recommendation_expired"
    return None


def arbitrate_shadow(batch, corridors, recommendations, context):
    """按走廊整体保留或放弃对照。冲突时展示原因，不假定某个策略可以覆盖另一策略。"""
    batch_id, captured = batch["batch_id"], batch["captured_at_ms"]
    now, deadline = context["as_of_ms"], context["deadline_ms"]
    if (not all(type(t) is int and t >= 0 for t in (captured, now, deadline))
            or now < captured or deadline <= captured):
        raise ValueError("影子核对时间或截止时间无效")
    if recommendations.keys() != corridors.keys():
        raise ValueError("建议与走廊清单不一致")
    arrivals = context["received_at_ms"]
    if not isinstance(arrivals, dict) or arrivals.keys() - corridors.keys():
        raise ValueError("接收时间须按本次走廊编号提供")
    decisions = _index(context.get("decisions", ()), batch_id, "intersection_id")
    finals = _index(context.get("flow_control_final", ()), batch_id, "cross_id")
    reviews = {}
    eligible = defaultdict(list)
    roads = {}
    for route_id, corridor in corridors.items():
        result = recommendations[route_id]
        if (result["batch_id"], result["corridor_id"], result["config_version"]) != (
            batch_id, route_id, corridor.config_version
        ):
            raise ValueError("绿波建议与批次或走廊版本不符")
        members = [r.road_id for r in corridor.roads]
        issues = []
        reviews[route_id] = {"members": members, "issues": issues, "received_at_ms": arrivals.get(route_id),
                             "valid_until_ms": result["valid_until_ms"], "config_version": corridor.config_version}
        for road in members:
            roads.setdefault(road, {"choice": "retain_original_path", "corridors": []})["corridors"].append(route_id)
        if result["status"] != "recommended":
            issues.append({"reason": result["reason"], "road": result.get("road_id")})
            continue
        reason = _timing_reason(arrivals.get(route_id), captured, now, deadline, result["valid_until_ms"])
        if reason:
            issues.append({"reason": reason})
            continue
        for road in members:
            entry = batch["roads"][road]
            if result["roads"][road]["config_version"] != entry["candidate"]["config_version"]:
                issues.append({"road": road, "reason": "candidate_version_mismatch"})
                continue
            for issue in _road_issues(entry, decisions.get(road, {}), finals.get(road, {}), captured):
                issues.append({"road": road, "reason": issue})
        if not issues:
            for road in members:
                eligible[road].append(route_id)

    # 共享路口没有已确认的取舍规则。整条走廊同时退出，避免保留失去共同周期的局部结果。
    for road, route_ids in eligible.items():
        if len(route_ids) > 1:
            for route_id in route_ids:
                reviews[route_id]["issues"].append({"road": road, "reason": "corridor_conflict"})
    for route_id, review in reviews.items():
        if review["issues"]:
            continue
        result = recommendations[route_id]
        review["common_cycle_seconds"] = result["common_cycle_seconds"]
        for road in review["members"]:
            proposal = result["roads"][road]
            roads[road].update(choice="compare_green_wave", corridor_id=route_id,
                               original_s=proposal["before"]["stage_greens_seconds"],
                               proposed_s=proposal["stage_greens_seconds"],
                               green_start_s=proposal["green_start_seconds"])
    return {"batch_id": batch_id, "captured_at_ms": captured, "as_of_ms": now,
            "deadline_ms": deadline, "corridors": reviews, "roads": roads}
