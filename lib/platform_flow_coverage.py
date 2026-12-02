"""平台流量方案的进口观测和发送依据。FLOW 每条表示一次过车。"""

from hashlib import sha256
import json

from lib.controller_timetable import (
    reference_period_at,
    controller_period_end,
    effective_period_bounds,
    validate_fixed_reference,
)
from lib.control_functions.global_processors.phase_adapter import phase_bounds
from lib.data_ANS.phase_definitions import PHASE_DIRECTION_MAP
from lib.data_ANS.lane_policy import classify_lane_type, configured_movement_lane_policy


def sensor_layout_digest(config):
    if not isinstance(config, dict):
        return None
    layout = [config.get("jtll_ddbh", {}), config.get("LaneNo", {}), config.get("phase", {}), config.get("Cycle", [])]
    return sha256(json.dumps(layout, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def flow_observed_until(last_passages, window_seconds, cross_config, lane_count):
    """只用实际进入配时窗口的过车。无车道映射或没有观测时不能证明零流量。"""
    if not isinstance(cross_config, dict):
        return {}
    cameras = cross_config.get("jtll_ddbh", {})
    lanes = cross_config.get("LaneNo", {})
    if (
        not isinstance(cameras, dict)
        or not isinstance(lanes, dict)
        or any(d not in ("L", "R", "U", "D") for d in cameras.values())
        or any(not isinstance(entry, dict) for entry in lanes.values())
    ):
        return {}
    last_by_camera = {}
    for (camera, approach, lane), timestamp in last_passages.items():
        lane_type = lanes.get(approach, {}).get(str(lane))
        if cameras.get(camera) == approach and classify_lane_type(lane_type)["control"] != "unverified":
            last_by_camera[camera] = max(last_by_camera.get(camera, 0), timestamp)

    by_approach = {}
    for camera, approach in cameras.items():
        last = last_by_camera.get(camera)
        by_approach.setdefault(approach, []).append(last + window_seconds if last is not None else 0)
    return {
        movement: min(deadlines)
        for approach, deadlines in by_approach.items()
        for movement in (approach, approach + "TL")
        if configured_movement_lane_policy(cross_config, movement, lane_count)["eligible"]
    }


def missing_flow(phases, observed_until, now):
    """共放逐进口核对所需车流；单放可由本进口已配置的直行或左转车道覆盖。"""
    missing, unmapped, deadlines = set(), set(), []
    for phase in phases:
        movements = PHASE_DIRECTION_MAP[phase]
        for approach in {m[0] for m in movements}:
            served = [m for m in movements if m[0] == approach]
            mapped = [observed_until[m] for m in served if m in observed_until]
            if not mapped:
                unmapped.update(served)
            expiry = max(mapped, default=0)
            if expiry <= now:
                missing.add(approach)
            deadlines.append(expiry)
    return sorted(missing), sorted(unmapped), min(deadlines, default=None)


def flow_dispatch_permission(program, config, observed_until, now, *, schedule=None):
    phases, lows, highs = phase_bounds(config)
    missing, unmapped, expiry = missing_flow(phases, observed_until, now)
    permission = {
        "program": str(program),
        "phases": phases,
        "missing_approaches": missing,
        "unobservable_movements": unmapped,
    }
    if schedule:
        permission["platform_schedule"] = schedule
    fixed_only = schedule and schedule["program"] == str(program) and schedule.get("fixed_only")
    if not missing and not fixed_only:
        if schedule:
            expiry = min(expiry, controller_period_end(schedule, now))
        return {**permission, "mode": "observed_flow", "valid_until": expiry}
    try:
        period = reference_period_at(config, len(phases), now, str(program), schedule)
        if not period:
            return {**permission, "mode": "withheld", "reason": "no_matching_controller_reference"}
        if "phase_times" not in period:
            return {
                **permission,
                "mode": "withheld",
                "reason": "controller_period_has_no_phase_times",
                "period": period,
            }
        lows, highs = effective_period_bounds(lows, highs, None, period.get("min_phase_times"))
        validate_fixed_reference(period["phase_times"], lows, highs)
        if "max_total_green" in period and sum(period["phase_times"]) > period["max_total_green"]:
            raise ValueError("reference exceeds the configured total green limit")
    except (ValueError, TypeError, KeyError, NotImplementedError) as error:
        return {
            **permission,
            "mode": "withheld",
            "reason": "invalid_controller_reference",
            "detail": str(error),
        }
    deadline = controller_period_end(period, now)
    if schedule:
        deadline = min(deadline, controller_period_end(schedule, now))
    return {**permission, "mode": "reference", "period": period, "valid_until": deadline}
