"""平台流量方案的进口观测和发送依据。FLOW 每条表示一次过车。"""

from hashlib import sha256
import json

from lib.controller_timetable import (
    reference_period_at,
    controller_period_end,
    controller_period_start,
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


def flow_observed_until(last_passages, window_seconds, cross_config, lane_count, *, movement_timestamps=None):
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
    last_by_camera, last_by_lane = {}, {}
    for (camera, approach, lane), timestamp in last_passages.items():
        lane_type = lanes.get(approach, {}).get(str(lane))
        if cameras.get(camera) == approach and classify_lane_type(lane_type)["control"] != "unverified":
            last_by_camera[camera] = max(last_by_camera.get(camera, 0), timestamp)
            if movement_timestamps is not None:
                key = (approach, lane)
                last_by_lane[key] = max(last_by_lane.get(key, 0), timestamp)

    by_approach = {}
    for camera, approach in cameras.items():
        last = last_by_camera.get(camera)
        by_approach.setdefault(approach, []).append(last + window_seconds if last is not None else 0)
    coverage = {}
    for approach, deadlines in by_approach.items():
        for movement in (approach, approach + "TL"):
            eligible = configured_movement_lane_policy(cross_config, movement, lane_count)["eligible"]
            if eligible:
                coverage[movement] = min(deadlines)
                if movement_timestamps is not None:
                    last = max((last_by_lane.get((approach, lane), 0) for lane in eligible), default=0)
                    if last:
                        movement_timestamps[movement] = last
    return coverage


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


def recent_flow_experience(road, context, permission, period, evidence, observed_until, now):
    """每个方向只保留当期实测需求命中的经验点，过车窗口结束后最多再参考一轮。"""
    previous = context.pop("recent_flow_experience", {})
    window = context.get("flow_window_seconds")
    layout = context.get("flow_layout_sha256")
    revision = evidence.get("experience_revision")
    if (not window or not layout or not revision or not period or not period.get("phase_times")
            or period.get("mode") == "reference" or permission.get("mode") not in ("observed_flow", "reference")):
        return {}
    key = [str(road), permission["program"], permission["phases"], permission.get("platform_schedule"),
           period, layout, revision, evidence.get("experience_lane_masks_sha256"), window]
    entries = {}
    if isinstance(previous, dict) and previous.get("key") == key and previous["as_of"] <= now:
        entries = {m: point for m, point in previous["movements"].items() if now < point["valid_until"]}
    start, end = controller_period_start(period, now), controller_period_end(period, now)
    matched = evidence.get("matched_green_times", {})
    cycle = sum(period["phase_times"])
    for movement, deadline in observed_until.items():
        if deadline <= now:
            continue
        old = entries.get(movement)
        source = context.get("movement_last_passage", {}).get(movement)
        if old and (source is None or source == old["source_at"]):
            continue  # 其他车道新来车不能延长这个经验点。
        entries.pop(movement, None)
        target = matched.get(movement)
        if (type(target) is int and target > 0 and not evidence.get("input_issue")
                and source is not None and start <= now - window <= source <= now):
            entries[movement] = {"green": target, "source_at": source, "coverage_until": deadline,
                                 "valid_until": min(end, min(deadline, source + window) + cycle)}
    if entries:
        context["recent_flow_experience"] = {"key": key, "as_of": now, "movements": entries}
    gaps = {m: point for m, point in entries.items()
            if max(point["coverage_until"], observed_until.get(m, 0)) <= now}
    heartbeat_deadline = context.get("heartbeat_valid_until")
    if heartbeat_deadline is not None:
        gaps = {m: {**p, "valid_until": min(p["valid_until"], heartbeat_deadline)}
                for m, p in gaps.items() if now < heartbeat_deadline}
    return gaps


def flow_dispatch_permission(program, config, observed_until, now, *, schedule=None, static=None):
    phases, lows, highs = phase_bounds(config)
    # 首段占位仍随报文发送，只有实际放行的阶段才要求观测。
    active = [phase for phase, high in zip(phases, highs) if high > 0]
    missing, unmapped, expiry = missing_flow(active, observed_until, now)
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
            end = controller_period_end(schedule, now)
            expiry = end if expiry is None else min(expiry, end)
        return {**permission, "mode": "observed_flow", "valid_until": expiry}
    try:
        period = reference_period_at(config, len(phases), now, str(program), schedule, static=static)
        if not period:
            return {**permission, "mode": "withheld", "reason": "no_matching_controller_reference"}
        if "phase_times" not in period:
            return {
                **permission,
                "mode": "withheld",
                "reason": "controller_period_has_no_phase_times",
                "period": period,
            }
        lows, highs = effective_period_bounds(lows, highs, static, period.get("min_phase_times"))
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


def within_expiry(plan, permission, now):
    expiry = permission.get("valid_until")
    if expiry is None or now < expiry:
        return True
    # select_flow_frame 已复核并可能换成同批原参考，微调到期不等于参考到期。
    if permission.get("mode") not in ("phase_service", "configured"):
        return False
    greens = [p["duration"] for p in plan["phase"]]
    limit = permission["baseline_valid_until"]
    return greens == permission["baseline_greens"] and (limit is None or now < limit)
