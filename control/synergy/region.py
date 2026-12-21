"""只读区域建议。首版处理一个明确登记的上下游瓶颈断面。"""

from collections.abc import Mapping

from control.dispatch.scheduler import RegionScope
from control.synergy.green_wave import _nonnegative_integer, _read_timing, stage_number
from lib.data_ANS.phase_definitions import PHASE_DIRECTION_MAP
from safety.coordination import check_advice


def _stage_index(entry, stage_no):
    number = stage_number(stage_no)
    if number is None:
        raise ValueError("link_stage_unmapped")
    stages = entry["candidate"]["stages"]
    matches = [i for i, stage in enumerate(stages) if stage_number(stage.get("stage_no")) == number]
    if len(matches) != 1 or not stages[matches[0]]["green_s"]:
        raise ValueError("link_stage_unmapped")
    return matches[0]


def _link_stage(entry, link, side):
    index = _stage_index(entry, link.get(f"{side}_stage_no"))
    movement = link.get(f"{side}_movement")
    stages = entry["candidate"]["stages"]
    serving = []
    for i, stage in enumerate(stages):
        if not stage["green_s"]:
            continue
        phase = stage.get("phase")
        # 其他放行段也可能服务同一流向，方向未知时无法证明截流上限。
        if not isinstance(phase, str) or phase not in PHASE_DIRECTION_MAP:
            raise ValueError("link_phase_unknown")
        if movement in PHASE_DIRECTION_MAP[phase]:
            serving.append(i)
    if serving != [index]:
        raise ValueError("link_movement_mismatch")
    return index


def _transfer(timing, index, change):
    """变动目标阶段，其余相位按既有顺序让渡或接收，保持总纯绿不变。"""
    greens = list(timing.greens)
    proposed = greens[index] + change
    if not max(1, timing.minimums[index]) <= proposed <= timing.maximums[index]:
        return None
    greens[index] = proposed
    for other, seconds in enumerate(greens):
        if other == index or not seconds:
            continue
        # 零秒仅留给原方案锁定的占位，不能把正常放行段扣成零秒。
        transfer = max(max(1, timing.minimums[other]) - seconds,
                       min(timing.maximums[other] - seconds, -change))
        greens[other] += transfer
        change += transfer
    return greens if change == 0 else None


def _metrics(link, upstream_s, downstream_s):
    """车辆数以一个配时轮次的服务量表示，保留排队观测时的蓄车上限。"""
    incoming = upstream_s * link["upstream_vehicles_per_hour"] / 3600
    discharged = min(link["queue_vehicles"], downstream_s * link["downstream_vehicles_per_hour"] / 3600)
    return {
        "arrival_service_vehicles": round(incoming, 3),
        "queue_discharge_vehicles": round(discharged, 3),
        "storage_excess_vehicles": round(max(0, link["queue_vehicles"] + incoming - link["capacity_vehicles"]), 3),
        "estimated_residual_queue_vehicles": round(link["queue_vehicles"] - discharged + incoming, 3),
    }


class RegionController:
    def recommend(self, batch, scope: RegionScope, *, evaluated_at_ms):
        batch_id = batch.get("batch_id") if isinstance(batch, Mapping) else None
        result = {"batch_id": batch_id, "region_id": scope.region_id,
                  "config_version": scope.config_version, "status": "skipped", "valid_until_ms": None}
        if not scope.enabled:
            return {**result, "reason": "region_disabled"}
        if not isinstance(batch_id, str) or not batch_id.strip():
            return {**result, "reason": "batch_invalid"}
        captured = batch.get("captured_at_ms")
        roads = batch.get("roads")
        if (not _nonnegative_integer(captured) or not _nonnegative_integer(evaluated_at_ms)
                or evaluated_at_ms < captured or not isinstance(roads, Mapping)):
            return {**result, "reason": "batch_invalid"}
        if len(scope.members) < 2:
            return {**result, "reason": "region_invalid"}

        timings = {}
        for road in scope.members:
            entry = roads.get(road)
            if not isinstance(entry, Mapping):
                return {**result, "road_id": road, "reason": "candidate_missing"}
            try:
                timings[road] = _read_timing(entry, None, captured,
                                             evaluated_at_ms, scope.max_feedback_age_seconds)
            except ValueError as error:
                return {**result, "road_id": road, "reason": str(error)}

        link = batch.get("region_link")
        if not isinstance(link, Mapping):
            return {**result, "reason": "link_inputs_missing"}
        upstream, downstream = link.get("upstream"), link.get("downstream")
        facts = ("queue_vehicles", "capacity_vehicles", "upstream_vehicles_per_hour",
                 "downstream_vehicles_per_hour", "observed_at_ms", "valid_until_ms")
        if (not isinstance(upstream, str) or not isinstance(downstream, str)
                or upstream == downstream or upstream not in timings or downstream not in timings
                or not all(_nonnegative_integer(link.get(key)) for key in facts)
                or not all(link[key] for key in facts[1:4])
                or link["observed_at_ms"] > captured or link["valid_until_ms"] <= link["observed_at_ms"]):
            return {**result, "reason": "link_inputs_invalid"}
        if link["valid_until_ms"] <= evaluated_at_ms:
            return {**result, "reason": "link_inputs_expired"}

        try:
            if (link.get("upstream_program") != timings[upstream].program
                    or link.get("downstream_program") != timings[downstream].program):
                raise ValueError("link_program_mismatch")
            u = _link_stage(roads[upstream], link, "upstream")
            d = _link_stage(roads[downstream], link, "downstream")
        except ValueError as error:
            return {**result, "reason": str(error)}

        a, b = timings[upstream], timings[downstream]
        # 不预支本轮尚未确认发生的下游放行，入口只使用观测时已有的剩余空间。
        headroom = max(0, link["capacity_vehicles"] - link["queue_vehicles"])
        limit = headroom * 3600 // link["upstream_vehicles_per_hour"]
        upstream_change = min(0, limit - a.greens[u])
        proposed_a = _transfer(a, u, upstream_change)
        if proposed_a is None:
            return {**result, "road_id": upstream, "reason": "storage_constraint_conflict"}
        discharge_rate = link["downstream_vehicles_per_hour"]
        queue_target = (link["queue_vehicles"] * 3600 + discharge_rate - 1) // discharge_rate
        slack = sum(value - max(1, low) for i, (value, low) in enumerate(zip(b.greens, b.minimums))
                    if i != d and value)
        downstream_change = max(0, min(queue_target - b.greens[d], b.maximums[d] - b.greens[d], slack))
        proposed_b = _transfer(b, d, downstream_change)
        if upstream_change == downstream_change == 0:
            return {**result, "reason": "no_adjustment_needed"}

        expires = min(link["valid_until_ms"], *(x.valid_until_ms for x in timings.values()))
        changes = {upstream: proposed_a, downstream: proposed_b}
        proposals = {}
        for road, timing in timings.items():
            advice = {
                "program": timing.program, "config_version": timing.config_version,
                "before": {"stage_greens_seconds": list(timing.greens)},
                "stage_greens_seconds": changes.get(road, list(timing.greens)),
            }
            # 离线也检查灯态历史、阶段、零秒占位和整轮边界。发布证据由总控另行复核。
            check = check_advice(roads[road], advice, captured=captured, expires=expires,
                                 max_age_s=scope.max_feedback_age_seconds, decision={})
            if check["issues"]:
                return {**result, "road_id": road, "reason": check["issues"][0]}
            proposals[road] = advice
        return {**result, "status": "recommended", "reason": "storage_aware_adjustment",
                "valid_until_ms": expires, "roads": proposals,
                "metrics": {"before": _metrics(link, a.greens[u], b.greens[d]),
                            "after": _metrics(link, proposed_a[u], proposed_b[d])}}
