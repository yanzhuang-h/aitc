"""只读区域建议。首版处理一个明确登记的上下游瓶颈断面。"""

from collections.abc import Mapping
from dataclasses import dataclass

from control.synergy.green_wave import _nonnegative_integer, _read_timing, stage_number
from lib.data_ANS.phase_definitions import PHASE_DIRECTION_MAP


@dataclass(frozen=True)
class RegionScope:
    region_id: str
    config_version: str
    road_ids: tuple[str, ...]
    max_feedback_age_seconds: int
    enabled: bool = False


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
    serving = [i for i, stage in enumerate(stages)
               if stage["green_s"] and isinstance(stage.get("phase"), str)
               and movement in PHASE_DIRECTION_MAP.get(stage["phase"], ())]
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
        transfer = max(timing.minimums[other] - seconds,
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
    def recommend(self, batch, scope, *, evaluated_at_ms):
        result = {"batch_id": batch.get("batch_id"), "region_id": scope.region_id,
                  "config_version": scope.config_version, "status": "skipped", "valid_until_ms": None}
        if not scope.enabled:
            return {**result, "reason": "region_disabled"}
        captured = batch.get("captured_at_ms")
        roads = batch.get("roads")
        if (not isinstance(result["batch_id"], str) or not result["batch_id"]
                or not _nonnegative_integer(captured) or not _nonnegative_integer(evaluated_at_ms)
                or evaluated_at_ms < captured or not isinstance(roads, Mapping)):
            return {**result, "reason": "batch_invalid"}
        if (not scope.region_id or not scope.config_version or len(set(scope.road_ids)) != len(scope.road_ids)
                or len(scope.road_ids) < 2 or not _nonnegative_integer(scope.max_feedback_age_seconds)
                or not scope.max_feedback_age_seconds):
            return {**result, "reason": "region_invalid"}

        timings = {}
        for road in scope.road_ids:
            entry = roads.get(road)
            if not isinstance(entry, Mapping):
                return {**result, "road_id": road, "reason": "candidate_missing"}
            try:
                timings[road] = _read_timing(entry, None, captured,
                                             evaluated_at_ms, scope.max_feedback_age_seconds)
            except ValueError as error:
                return {**result, "road_id": road, "reason": str(error)}
            entry = roads[road]
            current = entry["feedback"]["history"][-1]["stage_no"]
            try:
                _stage_index(entry, current)
            except ValueError:
                return {**result, "road_id": road, "reason": "feedback_stage_unusable"}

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
        slack = sum(value - low for i, (value, low) in enumerate(zip(b.greens, b.minimums))
                    if i != d and value)
        downstream_change = max(0, min(queue_target - b.greens[d], b.maximums[d] - b.greens[d], slack))
        proposed_b = _transfer(b, d, downstream_change)
        if upstream_change == downstream_change == 0:
            return {**result, "reason": "no_adjustment_needed"}

        proposals = {upstream: proposed_a, downstream: proposed_b}
        return {**result, "status": "recommended", "reason": "storage_aware_adjustment",
                "valid_until_ms": min(link["valid_until_ms"], *(x.valid_until_ms for x in timings.values())),
                "roads": {road: {"program": timing.program, "config_version": timing.config_version,
                                 "before": {"stage_greens_seconds": list(timing.greens)},
                                 "stage_greens_seconds": proposals.get(road, list(timing.greens))}
                          for road, timing in timings.items()},
                "metrics": {"before": _metrics(link, a.greens[u], b.greens[d]),
                            "after": _metrics(link, proposed_a[u], proposed_b[d])}}
