"""缺经验时复用稳定反馈周期，不估造容量，也不写经验表。"""

from statistics import median

from lib.control_functions.global_processors.phase_adapter import (
    allocate_phase_budget, allocate_phase_times, complete_phase_cycle, matching_phase_offsets,
    phase_bounds, phase_flow_evidence, shared_phase_indexes,
)
from lib.data_ANS.lane_policy import configured_movement_lane_policy
from lib.data_ANS.phase_definitions import PHASE_DIRECTION_MAP


def _matching_program_bounds(names, road_programs):
    exact, rotated = [], []
    for program, config in road_programs.items():
        phases = list(config.get("phase", [])[:8])
        while phases and not phases[-1]:
            phases.pop()
        for offset in matching_phase_offsets(phases, names):
            (exact if offset == 0 else rotated).append((str(program), config, offset))

    # 优先沿用同起点方案。循环起点不同时，时长上下限随对应阶段一起移动。
    matches = []
    for program, config, offset in exact or rotated:
        _, lows, highs = phase_bounds(config)
        matches.append((program, lows[offset:] + lows[:offset], highs[offset:] + highs[:offset]))
    return matches


def _shared_phase_demands(movements, decisions, flow):
    """识别借用绿时与已用尽经验表的两个方向，两者各自占用一个阶段。"""
    pairs = []
    for borrowed, decision in decisions.items():
        source = decision.get("fallback_source", "")
        if not source.startswith("related_direction:"):
            continue
        shared = source.split(":", 1)[1]
        if not decisions[shared]["requested_flow"]:
            continue
        for limited, other in decisions.items():
            if other["status"] != "over_capacity_at_max_time":
                continue
            if shared_phase_indexes(movements, borrowed, limited, shared) is None:
                continue
            weights = [max((flow[d][i] for i in decisions[d]["lane_indexes"]), default=0)
                       for d in (borrowed, limited)]
            if all(weights):
                pairs.append({"borrowed": borrowed, "limited": limited, "shared": shared,
                              "critical_lane_flows": weights})
    return pairs


def observed_cycle_fallback(cycles, cross_config, road_programs, flow, decisions, min_green_time=1, max_green_time=150):
    """用稳定反馈分配缺经验阶段的预算，并标出可在共放阶段之间调整的借用时间。"""
    names = [str(cross_config["phase"][stage]).upper() for stage in cycles[0]["pattern"]]
    movements = [set(PHASE_DIRECTION_MAP.get(name, ())) for name in names]
    if any(not directions for directions in movements):
        return {}, {"status": "non_vehicle_phase_requires_program_plan"}
    matches = _matching_program_bounds(names, road_programs)
    if not matches:
        return {}, {"status": "no_matching_program_bounds"}
    lows = [max(item[1][i] for item in matches) for i in range(len(names))]
    highs = [min(item[2][i] for item in matches) for i in range(len(names))]
    if any(low > high for low, high in zip(lows, highs)):
        return {}, {"status": "conflicting_matching_program_bounds"}

    lanes = {direction: sorted(configured_movement_lane_policy(cross_config, direction)["eligible"])
             for direction in decisions}
    protected = {direction for direction, decision in decisions.items()
                 if decision.get("experience_profile", {}).get("positive_capacity_points", 0) > 0}
    # 单放与共放相位可能相互覆盖；同一连通部分有可靠经验时整体保留原解。
    while True:
        expanded = protected | set().union(*(dirs for dirs in movements if dirs & protected))
        if expanded == protected:
            break
        protected = expanded
    cold = [i for i, dirs in enumerate(movements) if not dirs & protected]
    pairs = _shared_phase_demands(movements, decisions, flow)
    program_ids = list(dict.fromkeys(item[0] for item in matches))
    shared_audit = {"shared_phase_demands": pairs} if pairs else {}
    if not cold:
        if pairs:
            # 反馈确认阶段布局。实际可转移的秒数取自本批选中方案，保留其余阶段的配时。
            return {}, {"status": "shared_phase_demand_available", "matching_programs": program_ids,
                        "phase_names": names, **shared_audit}
        return {}, {"status": "usable_experience_preserved"}
    if not any(decision.get("requested_flow", 0) > 0 for decision in decisions.values()):
        return {}, {"status": "no_positive_controlled_flow"}

    reference = [max(lows[i], min(highs[i], int(median(
        cycle["items"][i]["duration"] for cycle in cycles
    )))) for i in range(len(names))]
    reference, cycle_audit = complete_phase_cycle(reference, lows, highs)
    lane_peaks = {d: max(flow[d][lane] for lane in indexes) for d, indexes in lanes.items() if indexes}
    weights, held, partial = [], [], []
    effective_lows, effective_highs = reference.copy(), reference.copy()
    for i, name in enumerate(names):
        weight, missing = phase_flow_evidence(name, lane_peaks)
        if i not in cold or not weight:
            held.append(i)
            weights.append(0)
            continue
        weights.append(weight)
        effective_highs[i] = highs[i]
        if missing:
            # 已观测的一侧可以请求更多绿时，缺测的一侧不能据此被削减。
            partial.append(i)
        else:
            effective_lows[i] = lows[i]
    times, budget_audit = allocate_phase_budget(
        weights, {"phase": names, "min_pass_time": effective_lows, "max_pass_time": effective_highs},
        sum(reference),
    )
    targets = {direction: sum(times[i] for i, dirs in enumerate(movements) if direction in dirs)
               for direction in set().union(*movements)}
    updates = {direction: targets[direction] for direction in set().union(*(movements[i] for i in cold))}
    if any(not min_green_time <= green <= max_green_time for green in updates.values()):
        return {}, {"status": "reference_exceeds_direction_time_bounds"}
    projected, _projection = allocate_phase_times(
        targets, {"phase": names, "min_pass_time": lows, "max_pass_time": highs},
    )
    if sum(projected) != sum(times):
        return {}, {"status": "direction_projection_changes_cycle_budget"}
    return updates, {
        "status": "observed_cycle_flow_budget", "reference_cycle_count": len(cycles),
        "matching_programs": program_ids, "phase_names": names,
        "reference_phase_times": reference, "allocated_phase_times": times,
        "minimums": lows, "maximums": highs, "flow_weights": weights,
        "held_phase_indexes": held, "partial_phase_indexes": partial, "cold_phase_indexes": cold,
        "adjustable_phase_count": sum(weight > 0 for weight in weights),
        "reallocation_headroom_seconds": sum(reference[i] - effective_lows[i] for i in cold),
        "direction_targets": updates, **cycle_audit, **budget_audit, **shared_audit,
    }
