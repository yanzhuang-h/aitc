"""总控在入仓后与离线回放共用的核对。只比较同批证据，不修改单口候选或产生执行许可。"""

from collections import defaultdict
from datetime import datetime, timedelta, timezone

from lib.data_ANS.phase_service import _recent_overflow
from safety.coordination import check_advice


_SHANGHAI = timezone(timedelta(hours=8))


def _index(records, batch_id, key):
    if not isinstance(records, list):
        raise ValueError(f"{batch_id} 的 {key} 记录须为列表")
    rows = {}
    for row in records:
        if not isinstance(row, dict) or row.get("batch_id") != batch_id:
            raise ValueError(f"{batch_id} 不能混入其他批次的记录")
        road = row.get(key)
        if not isinstance(road, str) or not road or road in rows:
            raise ValueError(f"{batch_id} 缺路口编号或存在重复记录 {road}")
        rows[road] = row
    return rows


def _omitted(value):
    return isinstance(value, dict) and ("trace_summary" in value or "trace_omitted" in value)


def _overflow_reason(events, road, captured):
    # 单口策略用近期溢出告警限制绿时调节。告警方向不能反推哪条上游车道应截流。
    # 决策日志通常为单口切片。若提供聚合快照，不能用邻口的告警或空值代替本口。
    if not isinstance(events, dict) or _omitted(events):
        return "overflow_evidence_missing"
    if events and not any(str(key).startswith("overflow_") for key in events):
        events = events.get(road)
        if not isinstance(events, dict) or _omitted(events):
            return "overflow_evidence_missing"
    now = captured // 1000
    for key, event in events.items():
        if not str(key).startswith("overflow_") or not isinstance(event, dict):
            return "overflow_unverified"
        if _omitted(event) or any(_omitted(value) for value in event.values()):
            return "overflow_evidence_missing"
        raw = str(event.get("createTime", ""))
        if not raw.isdecimal() and str(event.get("state")) != "1":
            continue
        try:
            # 回放地点的时区不能改变历史事件年龄。TCP 预警在 DataHub 已规整为秒。
            reported = int(raw) if raw.isdecimal() else int(datetime.strptime(
                raw, "%Y-%m-%d %H:%M:%S"
            ).replace(tzinfo=_SHANGHAI).timestamp())
        except (ValueError, OverflowError, OSError):
            return "overflow_unverified"
        if reported > now:
            return "overflow_unverified"
        if _recent_overflow({key: {"createTime": str(reported)}}, now):
            return "recent_overflow"
    return None


def _published_matches(road, plan, candidate, permission):
    # formatted_plan 记录最终入仓的 tlLogic，放行方向另取同批许可。仅有协调前向量不足以对照。
    if not isinstance(plan, dict) or plan.get("id") != road or str(plan.get("programID")) != candidate["program"]:
        return False
    phases = plan.get("phase")
    stages = candidate["stages"]
    if not isinstance(phases, list) or len(phases) != len(stages):
        return False
    greens = [s["green_s"] for s in stages]
    return (all(s.get("phase") for s in stages)
            and permission.get("phases") == [s["phase"] for s in stages]
            and permission.get("checked_greens") == greens
            and all(isinstance(p, dict) and type(p.get("duration")) in (int, float)
                    and p["duration"] == green for p, green in zip(phases, greens)))


def _road_issues(road, entry, decision, final, captured):
    candidate = entry["candidate"]
    stages = candidate["stages"]
    if "input_timestamp" in decision:
        stamp = decision["input_timestamp"]
        if (type(stamp) not in (int, float) or not 0 <= stamp < (captured + 1) / 1000
                or _day(stamp * 1000) != _day(captured)):
            yield "decision_day_mismatch"
    permission = decision.get("flow_dispatch")
    if not isinstance(permission, dict):
        permission = {}
    if candidate.get("mode") != "observed_flow" or permission.get("mode") != "observed_flow":
        yield "protected_candidate"
    if (decision.get("status") != "published" or permission.get("program") != candidate["program"]
            or not _published_matches(road, decision.get("formatted_plan"), candidate, permission)):
        yield "publication_unverified"
    snapshot = decision.get("traffic_snapshot") or decision.get("input_request")
    events = snapshot.get("overflow_map") if isinstance(snapshot, dict) else None
    reason = _overflow_reason(events, road, captured)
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
    if received is None or received > now:
        if now >= deadline:
            return "timeout"
        return "recommendation_expired" if now >= expires else "pending"
    if received >= deadline:
        return "late_result"
    if now >= deadline:
        return "deadline_elapsed"
    if now >= expires:
        return "recommendation_expired"
    if _day(now) != _day(captured):
        return "business_day_changed"
    return None


def _day(timestamp_ms):
    # 北京时间的自然日。不要按宿主时区或日志落盘日期关联批次。
    return datetime.fromtimestamp(timestamp_ms / 1000, _SHANGHAI).date()


def arbitrate_shadow(batch, corridors, recommendations, context, *, region=None, clock_ms=None):
    """按走廊整体核对。核对材料 context 结构或时钟无效抛 ValueError，缺单口证据则保留原链。"""
    batch_id, captured = batch["batch_id"], batch["captured_at_ms"]
    if not isinstance(context, dict):
        raise ValueError("影子核对材料须为对象")
    now, deadline = context.get("as_of_ms"), context.get("deadline_ms")
    if (not all(type(t) is int and t >= 0 for t in (captured, now, deadline))
            or now < captured or deadline <= captured):
        raise ValueError("影子核对时间或截止时间无效")
    groups = dict(corridors)
    if region is not None:
        if region.region_id in groups:
            raise ValueError("区域和走廊编号重复")
        groups[region.region_id] = region
    if recommendations.keys() != groups.keys():
        raise ValueError("建议与走廊清单不一致")
    arrivals = context.get("received_at_ms")
    if not isinstance(arrivals, dict) or arrivals.keys() - groups.keys():
        raise ValueError("接收时间须按本次走廊编号提供")
    if any(type(t) is not int or t < captured for t in arrivals.values()):
        raise ValueError("建议接收时间必须是采集之后的毫秒时间戳")
    decisions = _index(context.get("decisions", []), batch_id, "intersection_id")
    finals = _index(context.get("flow_control_final", []), batch_id, "cross_id")
    reviews = {}
    roads = {}
    for route_id, scope in groups.items():
        regional = scope is region
        wave_roads = {} if regional else {r.road_id: r for r in scope.roads}
        members = list(scope.members) if regional else list(wave_roads)
        issues = []
        review = reviews[route_id] = {
            "members": members, "issues": issues, "received_at_ms": arrivals.get(route_id),
            "valid_until_ms": None, "config_version": scope.config_version,
        }
        for road in members:
            item = roads.setdefault(road, {"choice": "retain_original_path", "corridors": []})
            if regional:
                item["region_id"] = route_id
            else:
                item["corridors"].append(route_id)
        result = recommendations[route_id]
        if not scope.enabled:
            issues.append({"reason": "region_disabled" if regional else "corridor_disabled"})
            continue
        if not isinstance(result, dict):
            issues.append({"reason": "strategy_absent" if result is None else "invalid_proposal"})
            continue
        identity = "region_id" if regional else "corridor_id"
        if (result.get("batch_id"), result.get(identity), result.get("config_version")) != (
                batch_id, route_id, scope.config_version):
            issues.append({"reason": "proposal_identity_mismatch"})
            continue
        if result.get("status") == "skipped":
            reason = result.get("reason")
            road = result.get("road_id")
            if not isinstance(reason, str) or not reason or (road is not None and road not in members):
                issues.append({"reason": "invalid_proposal"})
            else:
                issues.append({"reason": reason, "road": road})
            continue
        expires = result.get("valid_until_ms")
        proposals = result.get("roads")
        if (result.get("status") != "recommended" or type(expires) is not int
                or not isinstance(proposals, dict) or set(proposals) != set(members)):
            issues.append({"reason": "invalid_proposal"})
            continue
        review["valid_until_ms"] = expires
        # 被拒绝的建议也可复核。只有 roads 的逐口 choice 表示对照选择。
        review["recommendation"] = result
        reason = _timing_reason(arrivals.get(route_id), captured, now, deadline, expires)
        if reason:
            issues.append({"reason": reason})
            continue
        if not regional:
            current = datetime.fromtimestamp(now / 1000, _SHANGHAI)
            ends = [end for start, end in scope.enabled_periods if start <= current.time() < end]
            if not ends:
                issues.append({"reason": "outside_enabled_period"})
                continue
            if expires > int(datetime.combine(current.date(), max(ends), _SHANGHAI).timestamp() * 1000):
                issues.append({"reason": "validity_exceeds_enabled_period"})
                continue
            if result.get("reference_road_id") != members[0]:
                issues.append({"reason": "reference_road_mismatch"})
                continue
        review["safety"] = {}
        for road in members:
            entry = batch["roads"].get(road)
            decision = decisions.get(road, {})
            check = check_advice(
                entry, proposals[road], captured=captured, expires=expires,
                max_age_s=scope.max_feedback_age_seconds, decision=decision,
                wave_road=wave_roads.get(road), cycle=result.get("common_cycle_seconds"),
                arrival_lead_s=None if regional else scope.arrival_lead_seconds,
            )
            review["safety"][road] = check
            if check["issues"]:
                issues.extend({"road": road, "reason": issue} for issue in check["issues"])
                continue
            for issue in _road_issues(road, entry, decision, finals.get(road, {}), captured):
                issues.append({"road": road, "reason": issue})

    # 逐口复核也耗时。占用共享路口前，按同一时刻剔除刚过期的建议。离线回放沿用给定时刻。
    checked_at = max(now, clock_ms()) if clock_ms is not None else now
    eligible = defaultdict(list)
    for route_id, review in reviews.items():
        if review["issues"]:
            continue
        if checked_at != now:
            reason = _timing_reason(
                review["received_at_ms"], captured, checked_at, deadline, review["valid_until_ms"],
            )
            if reason:
                review["issues"].append({"reason": reason})
                continue
        for road in review["members"]:
            eligible[road].append(route_id)

    # 没有经核准的跨策略优先级。共享路口触发整组退出，不能保留零散的局部建议。
    for road, route_ids in eligible.items():
        if len(route_ids) > 1:
            reason = "strategy_conflict" if region and region.region_id in route_ids else "corridor_conflict"
            for route_id in route_ids:
                reviews[route_id]["issues"].append({"road": road, "reason": reason})
    for route_id, review in reviews.items():
        if review["issues"]:
            continue
        result = recommendations[route_id]
        regional = groups[route_id] is region
        if not regional:
            review["common_cycle_seconds"] = result["common_cycle_seconds"]
        for road in review["members"]:
            proposal = result["roads"][road]
            roads[road].update(original_s=proposal["before"]["stage_greens_seconds"],
                               proposed_s=proposal["stage_greens_seconds"])
            if regional:
                roads[road].update(choice="compare_region")
            else:
                roads[road].update(choice="compare_green_wave", corridor_id=route_id,
                                   green_start_s=proposal["green_start_seconds"])
    report = {"batch_id": batch_id, "business_date": _day(captured).isoformat(), "captured_at_ms": captured,
              "as_of_ms": checked_at, "deadline_ms": deadline, "corridors": reviews, "roads": roads}
    if region:
        report["region"] = {"region_id": region.region_id, **reviews.pop(region.region_id)}
    return report
