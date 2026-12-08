"""将方向累计绿灯需求转换为平台方案顺序的相位时间。

沿用训练侧的相位映射：单放相位同时服务直行和专用左转方向。
重复相位共同承担累计需求，不能简单重排方向向量或逐相位复制总时长。
"""

import math

from lib.data_ANS.phase_definitions import PHASE_DIRECTION_MAP


def matching_phase_offsets(configured, observed):
    """返回配置周期转到反馈起点的偏移，同义相位按放行方向匹配。"""
    if len(configured) != len(observed):
        return []
    configured = [frozenset(PHASE_DIRECTION_MAP.get(name, ())) for name in configured]
    observed = [frozenset(PHASE_DIRECTION_MAP[name]) for name in observed]
    if configured == observed:
        return [0]
    return [i for i in range(1, len(configured))
            if configured[i:] + configured[:i] == observed]


def project_observed_green(phase_plan, selected_phases):
    """只累计当前方案也有的放行阶段，无法对应的方向沿用观测前估算。"""
    observed = [frozenset(PHASE_DIRECTION_MAP[name]) for name in phase_plan["phase_names"]]
    selected = [frozenset(PHASE_DIRECTION_MAP[name]) for name in selected_phases]
    repeats, remainder = divmod(len(observed), len(selected))
    if repeats <= 1 or remainder or not matching_phase_offsets(selected_phases * repeats, phase_plan["phase_names"]):
        repeats = 1
    common = {group for group in selected if selected.count(group) * repeats == observed.count(group)}
    times = dict(phase_plan["base_direction_times"])
    for direction in times:
        required = {group for group in selected if direction in group}
        if required and required <= common:
            total = sum(seconds for group, seconds in zip(observed, phase_plan["observed_phase_times"])
                        if group in required)
            # 反馈为当前完整周期的多次重复时，取每圈平均绿时，按整秒四舍五入。
            times[direction] = (total + repeats // 2) // repeats
    return times


def phase_flow_evidence(phase, movement_flows):
    """返回有记录的最大受控流量，以及当前阶段缺少观测的放行方向。"""
    movements = PHASE_DIRECTION_MAP[phase]
    # 单放可以只配置直行或专用左转。共放的每个进口均需有观测。
    required = []
    for approach in dict.fromkeys(d[0] for d in movements):
        served = [d for d in movements if d[0] == approach]
        required.extend([d for d in served if d in movement_flows] or served[:1])
    missing = [d for d in required if movement_flows.get(d, 0) <= 0]
    return max((movement_flows.get(d, 0) for d in required), default=0), missing


def phase_bounds(state_config):
    phases = list(state_config["phase"][:8])
    active = [index for index, name in enumerate(phases) if name]
    if not active or active != list(range(len(active))):
        raise ValueError("platform phases must be nonempty and contiguous")
    phases = phases[:len(active)]
    minimums, maximums = [], []
    for index, phase in enumerate(phases):
        if phase not in PHASE_DIRECTION_MAP:
            raise ValueError(f"unsupported platform phase: {phase}")
        if index == 0 and state_config.get("_skip_first_stage"):
            minimums.append(0)
            maximums.append(0)
            continue
        lows, highs = [], []
        for key in ("min_pass_time", "platform_min_pass_time"):
            values = state_config.get(key) or []
            lows.append(float(values[index]) if index < len(values) else 0)
        for key in ("max_pass_time", "platform_max_pass_time"):
            values = state_config.get(key) or []
            if index < len(values):
                value = float(values[index])
                if not math.isfinite(value) or value < 0:
                    raise ValueError(f"invalid phase maximum at {index}")
                if value > 0:
                    highs.append(value)
        if not all(math.isfinite(value) and value >= 0 for value in lows):
            raise ValueError(f"invalid phase minimum at {index}")
        # 下发协议在首个零值处结束，启用相位必须保持正时长。
        low = max(1, math.ceil(max(lows)))
        if not highs:
            raise ValueError(f"missing phase maximum at {index}")
        high = math.floor(min(highs))
        if low > high:
            raise ValueError(f"conflicting phase bounds at {index}: {low}>{high}")
        minimums.append(low)
        maximums.append(high)
    return phases, minimums, maximums


MINIMUM_TOTAL_GREEN_SECONDS = 60


def complete_phase_cycle(times, minimums, maximums, minimum_cycle=MINIMUM_TOTAL_GREEN_SECONDS):
    """沿用最小周期规则，但逐相位受有效上下界约束；容量不足时明确记录缺口。"""
    times = [max(low, min(high, int(value)))
             for value, low, high in zip(times, minimums, maximums)]
    added = 0
    while sum(times) < minimum_cycle:
        eligible = [i for i, value in enumerate(times) if value < maximums[i]]
        if not eligible:
            break
        index = min(eligible, key=lambda i: (times[i] - minimums[i], i))
        times[index] += 1
        added += 1
    return times, {"cycle_extension_seconds": added,
                   "unmet_minimum_cycle_seconds": max(0, minimum_cycle-sum(times))}


def shared_phase_indexes(movements, borrowed, limited, shared):
    """两次放行都服务 shared，另两个方向各自只能在其中一个阶段通行。"""
    donors = [i for i, group in enumerate(movements) if borrowed in group]
    receivers = [i for i, group in enumerate(movements) if limited in group]
    if len(donors) == len(receivers) == 1:
        donor, receiver = donors[0], receivers[0]
        if (set(movements[donor]) == {borrowed, shared}
                and set(movements[receiver]) == {limited, shared} and donor != receiver):
            return donor, receiver
    return None


def allocate_phase_times(demand, state_config, *, phase_plan=None):
    """在平台和信号机上下界内分配方向累计时间。

    从各相位最小绿开始，优先给能够同时覆盖最多未满足方向的相位加时，
    然后比较剩余缺口。同类重复相位按已增加的时间均衡分担需求。
    ponytail: 当前最多八个相位、单相位配置上限为数百秒，逐秒有界分配足够；
    若将来扩大规模，再替换为批量求解。这是确定性分配，不假设存在唯一反解。
    """
    phases, minimums, maximums = phase_bounds(state_config)
    movements = [PHASE_DIRECTION_MAP[name] for name in phases]
    targets = {}
    for direction, value in demand.items():
        number = float(value)
        if not math.isfinite(number) or number < 0:
            raise ValueError(f"invalid movement demand: {direction}")
        targets[direction] = math.ceil(number)
    proposed = (phase_plan or {}).get("phase_times")
    use_phase_plan = (
        proposed is not None
        and phase_plan["phase_names"] == phases
        and len(proposed) == len(phases)
        and all(low <= seconds <= high for seconds, low, high in zip(proposed, minimums, maximums))
    )
    if use_phase_plan:
        times = proposed
    else:
        times = list(minimums)
        served = {direction: sum(times[i] for i, dirs in enumerate(movements)
                                 if direction in dirs) for direction in targets}
        while True:
            remaining = {direction: max(0, value - served[direction])
                         for direction, value in targets.items()}
            candidates = [i for i, dirs in enumerate(movements)
                          if times[i] < maximums[i]
                          and any(remaining.get(d, 0) for d in dirs)]
            if not candidates:
                break
            def priority(index):
                dirs = movements[index]
                return (sum(remaining.get(d, 0) > 0 for d in dirs),
                        sum(remaining.get(d, 0) for d in dirs),
                        -(times[index] - minimums[index]), -index)
            index = max(candidates, key=priority)
            times[index] += 1
            for direction in movements[index]:
                if direction in served:
                    served[direction] += 1
    times, cycle_audit = complete_phase_cycle(times, minimums, maximums)
    if use_phase_plan:
        cycle_audit["timing_source"] = "cold_start_phase_budget"
    for pair in (phase_plan or {}).get("shared_phase_demands", []):
        borrowed, limited, shared = pair["borrowed"], pair["limited"], pair["shared"]
        # 使用实际选中方案的阶段顺序和当前上下限，允许反馈周期从另一阶段起始。
        indexes = shared_phase_indexes(movements, borrowed, limited, shared)
        if indexes is None:
            continue
        donor, receiver = indexes
        pair_times, _ = allocate_phase_budget(pair["critical_lane_flows"], {
            "phase": [phases[donor], phases[receiver]],
            "min_pass_time": [minimums[donor], times[receiver]],
            "max_pass_time": [times[donor], maximums[receiver]],
        }, times[donor] + times[receiver])
        transferred = times[donor] - pair_times[0]
        if transferred:
            times[donor], times[receiver] = pair_times
            # 借用值是本次修正的估算，不能继续充当专用转向的刚性目标。
            targets[borrowed] = min(targets[borrowed], times[donor])
            cycle_audit["timing_source"] = "shared_phase_flow_budget"
            cycle_audit.setdefault("shared_phase_transfers", []).append({**pair, "seconds": transferred})
    served = {direction: sum(times[i] for i, dirs in enumerate(movements)
                             if direction in dirs) for direction in targets}
    return times, {
        **cycle_audit,
        "phase_names": phases,
        "minimums": minimums,
        "maximums": maximums,
        "served_movement_times": served,
        "unmet_movement_times": {d: targets[d] - served[d] for d in targets
                                 if targets[d] > served[d]},
        "unmapped_movements": [d for d in targets if targets[d] > 0
                               and not any(d in dirs for dirs in movements)],
    }


def allocate_phase_budget(weights, state_config, budget):
    """在同一绿灯预算和既有阶段上下界内按受控流量分配整数秒。"""
    phases, lows, highs = phase_bounds(state_config)
    if len(weights) != len(phases):
        raise ValueError("phase weights must match configured phases")
    weights = [float(value) for value in weights]
    if any(not math.isfinite(value) or value < 0 for value in weights):
        raise ValueError("phase weights must be finite and non-negative")
    if not math.isfinite(budget) or budget < 0:
        raise ValueError("phase budget must be finite and non-negative")
    target = max(sum(lows), min(sum(highs), int(budget)))
    times = list(lows)
    while sum(times) < target:
        eligible = [i for i, weight in enumerate(weights)
                    if weight > 0 and times[i] < highs[i]]
        if not eligible:
            break
        index = max(eligible, key=lambda i: (weights[i] / (times[i] + 1), -i))
        times[index] += 1
    return times, {"requested_budget": int(budget), "bounded_budget": target,
                   "allocated_budget": sum(times), "unallocated_budget": target - sum(times)}
