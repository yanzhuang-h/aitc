"""根据最近几个完整放行阶段微调各阶段秒数，以及一轮的纯绿总时长。"""

import math

from lib.controller_timetable import (
    reference_period_at,
    controller_period_end,
    effective_period_bounds,
    traffic_period_at,
)
from lib.data_ANS.phase_definitions import PHASE_DIRECTION_MAP
from lib.platform_flow_coverage import missing_flow
from lib.platform_timetable import leading_zero
from .phase_adapter import MINIMUM_TOTAL_GREEN_SECONDS, matching_phase_offsets, phase_bounds


# 每阶段以及一整轮新增绿时的单次调整幅度。重复使用同一批观测不会累计秒数。
MAX_GREEN_STEP_SECONDS = 3


def _ordered_stages(phases, service, now):
    if not isinstance(service, dict):
        return None
    until = service.get("valid_until")
    names, stages = service.get("phase_names"), service.get("stages")
    if (
        type(until) not in (int, float)
        or not math.isfinite(until)
        or until <= now
        or not isinstance(names, list)
        or not isinstance(stages, list)
        or len(names) != len(phases)
        or len(stages) != len(phases)
        or any(not isinstance(s, dict) for s in stages)
        or any(not isinstance(p, str) or p not in PHASE_DIRECTION_MAP for p in names)
    ):
        return None
    # 重复同放的两个阶段不能靠方向名称区别，继续使用原方案。
    groups = [frozenset(PHASE_DIRECTION_MAP[p]) for p in names]
    if len(set(groups)) != len(groups):
        return None
    offsets = matching_phase_offsets(phases, names)
    if len(offsets) != 1:
        return None
    offset = offsets[0]
    return (stages[-offset:] + stages[:-offset] if offset else stages), offset


def phase_service_baseline(permission):
    baseline = dict(permission)
    baseline.pop("historical_movements", None)
    return {
        **baseline,
        "mode": permission["baseline_mode"],
        "valid_until": permission["baseline_valid_until"],
        "checked_greens": permission["baseline_greens"],
    }


def _partial_reference_adjustable(permission, observed_until, now):
    """参考方案仍需有实测阶段、且平台未固定该方案时才按阶段反馈微调。"""
    schedule = permission.get("platform_schedule") or {}
    if schedule.get("fixed_only") and str(schedule.get("program")) == str(permission.get("program")):
        return False
    if not observed_until or not permission.get("missing_approaches"):
        return False
    return any(
        observed_until.get(movement, 0) > now
        for phase in permission.get("phases", [])
        for movement in PHASE_DIRECTION_MAP.get(phase, ())
    )


def adjust_phase_service(greens, config, static, permission, service, observed_until, now, *, recent_gap=None):
    """返回已授权的新绿时与发送依据。无可靠调整空间时原方案继续。"""
    phases = permission["phases"]
    schedule = permission.get("platform_schedule") or {}
    expected = schedule.get("stage_numbers")
    first = int(config.get("_skip_first_stage") is True)
    if first:
        # 只有已核对的平台首段占位允许使用短链。占位可能与实际放行阶段同名。
        if (schedule.get("fixed_only") or schedule.get("program") != permission["program"]
                or not leading_zero(expected, schedule.get("phase_times"))
                or len(expected) != len(phases) or len(phases) < 3
                or len(greens) != len(phases) or greens[0] != 0):
            return None
        expected = expected[1:]
    active = phases[first:]
    ordered = _ordered_stages(active, service, now)
    if ordered is None:
        return None
    stages, offset = ordered
    if first or recent_gap:
        # 阶段号与阶段名必须使用同一偏移，不能各自旋转到看似一致。
        numbers = service.get("stage_numbers")
        aligned = numbers[-offset:] + numbers[:-offset] if offset and isinstance(numbers, list) else numbers
        if not aligned or aligned != expected:
            if first:
                return None
            recent_gap = None
    period = permission.get("period") or reference_period_at(
        config, len(phases), now, permission.get("program"), permission.get("platform_schedule"), static=static,
    )
    if (period and period.get("mode") == "reference"
            and not _partial_reference_adjustable(permission, observed_until, now)):
        return None
    _, lows, highs = phase_bounds(config)
    settings = period or {}
    lows, highs = effective_period_bounds(lows, highs, static, settings.get("min_phase_times"))
    lows, highs = [math.ceil(low) for low in lows], [math.floor(high) for high in highs]
    if any(not low <= g <= high for g, low, high in zip(greens, lows, highs)):
        return None
    band = traffic_period_at(period, now)
    total = sum(greens)
    reference_total = sum(settings.get("phase_times", []))
    # 未给额外周期空间时，只在原预算或已确认的参考总量内调配。
    limit = settings.get("max_total_green", max(total, reference_total))
    if total > limit or total < MINIMUM_TOTAL_GREEN_SECONDS:
        return None
    ceiling = min(limit, total + MAX_GREEN_STEP_SECONDS)
    adjusted = list(greens)
    requests = []
    expiries = []
    historical = {}
    for i, (phase, stage) in enumerate(zip(active, stages), start=first):
        missing, _, _ = missing_flow([phase], observed_until, now)
        reporting = [
            observed_until[m] for m in PHASE_DIRECTION_MAP[phase] if observed_until.get(m, 0) > now
        ]
        if not reporting and not recent_gap:
            continue
        idle = stage.get("idle_seconds", 0)
        served = stage.get("service_floor_seconds")
        duration = stage.get("stage_seconds")
        queued = stage.get("residual_queue") is True
        if (
            band == "off_peak"
            and reporting and not missing
            and not queued
            and type(idle) is int
            and idle > 0
            and type(served) is int
            and served > 0
        ):
            cut = min(MAX_GREEN_STEP_SECONDS, idle, greens[i] - max(lows[i], served))
            if cut > 0:
                adjusted[i] -= cut
                expiries.extend(reporting)
        if not queued or type(duration) is not int or duration <= 0:
            continue
        target = min(highs[i], greens[i] + MAX_GREEN_STEP_SECONDS, duration + MAX_GREEN_STEP_SECONDS)
        if target <= greens[i]:
            continue
        if reporting and stage.get("receiving_clear") is True:
            requests.append((i, target))
            expiries.extend(reporting)
        elif recent_gap and permission["mode"] == "reference":
            # 最近一次经验只确定加时上限。断流后仍须有当期排队、放行和下游反馈。
            choices = []
            for movement, deadline in stage.get("queue_discharge_until", {}).items():
                point = recent_gap.get(movement)
                if (not point or movement not in PHASE_DIRECTION_MAP[phase]
                        or sum(movement in PHASE_DIRECTION_MAP[p] for p in active) != 1):
                    continue
                until = min(point["valid_until"], deadline)
                seconds = min(target, point["green"])
                if until > now and seconds > greens[i]:
                    choices.append((seconds, until, movement))
            if choices:
                seconds, until, movement = max(choices)
                requests.append((i, seconds))
                expiries.append(until)
                historical[i] = movement

    # 同时有多个受压方向时轮流分配。先用空放节省的秒数，再动用核准的总量余量。
    for _ in range(MAX_GREEN_STEP_SECONDS):
        for i, target in requests:
            if adjusted[i] < target and sum(adjusted) < ceiling:
                adjusted[i] += 1
    while sum(adjusted) < MINIMUM_TOTAL_GREEN_SECONDS:
        i = max(range(first, len(phases)), key=lambda j: greens[j] - adjusted[j])
        adjusted[i] += 1
    if adjusted == greens:
        return None
    expires = min(permission["valid_until"], service["valid_until"], *expiries)
    if period:
        expires = min(expires, controller_period_end(period, now))
    used_history = [movement for i, movement in historical.items() if adjusted[i] > greens[i]]
    return adjusted, {
        **permission,
        "mode": "phase_service",
        **({"historical_movements": used_history} if used_history else {}),
        "valid_until": expires,
        "period": period,
        "traffic_period": band,
        "baseline_greens": list(greens),
        "checked_greens": adjusted,
        "baseline_mode": permission["mode"],
        "baseline_valid_until": permission["valid_until"],
        **({"adjustment_basis": "partial_reference"} if permission["mode"] == "reference" else {}),
    }
