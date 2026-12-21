"""只读复核协调策略的改动。只认本批单口的有效边界，绝不修正或批准下发。"""

from math import isfinite

from control.synergy.green_wave import stage_number
from lib.control_functions.global_processors.phase_adapter import MINIMUM_TOTAL_GREEN_SECONDS
from .coverage import read_bounds_check


def _seconds(values, count):
    return (isinstance(values, list) and len(values) == count
            and all(type(n) is int and n >= 0 for n in values))


def check_advice(entry, advice, *, captured, expires, max_age_s, decision,
                 wave_road=None, cycle=None):
    """区域与绿波共用逐口复查。未知的现场规则始终留空，不能据此宣称完整安全。"""
    issues, checked = [], []
    missing = {name: "no_authoritative_rule" for name in (
        "pedestrian_min_green", "conflict_matrix", "yellow_all_red",
    )}
    report = {"status": "invalid", "issues": issues, "checked": checked, "missing_rules": missing}

    def reject(reason):
        issues.append(reason)
        return report

    if not isinstance(entry, dict) or entry.get("candidate_status") != "available":
        return reject("candidate_missing")
    candidate = entry.get("candidate")
    if not isinstance(candidate, dict) or not isinstance(advice, dict):
        return reject("invalid_proposal")
    version = candidate.get("config_version")
    if not isinstance(version, str) or not version or advice.get("config_version") != version:
        return reject("candidate_version_mismatch")
    program = candidate.get("program")
    if not isinstance(program, str) or not program or advice.get("program") != program:
        return reject("candidate_program_mismatch")
    stages = candidate.get("stages")
    if (not isinstance(stages, list) or not 1 <= len(stages) <= 8
            or not all(isinstance(stage, dict) and stage.get("phase") for stage in stages)):
        return reject("candidate_layout_invalid")
    greens = advice.get("stage_greens_seconds")
    before = advice.get("before")
    base = before.get("stage_greens_seconds") if isinstance(before, dict) else None
    original = [stage.get("green_s") for stage in stages]
    if (not _seconds(base, len(stages)) or not _seconds(original, len(stages)) or base != original):
        return reject("candidate_greens_mismatch")
    if not _seconds(greens, len(stages)):
        return reject("invalid_stage_greens")
    checked.append("candidate_identity_and_layout")

    feedback = entry.get("feedback")
    history = feedback.get("history") if isinstance(feedback, dict) else None
    if (not isinstance(history, list) or not history or not isinstance(history[-1], dict)
            or feedback.get("status") != "observed"):
        return reject("feedback_unverified")
    latest = history[-1]
    observed = latest.get("observed_at_ms")
    until = candidate.get("valid_until_s")
    if (type(observed) is not int or not 0 <= observed <= captured
            or type(until) not in (int, float) or type(until) is float and not isfinite(until)
            or expires > min(until * 1000, observed + max_age_s * 1000)):
        return reject("validity_unverified")
    if latest.get("program") != program:
        return reject("feedback_program_mismatch")
    current = stage_number(latest.get("stage_no"))
    if current is None or not any(stage_number(stage.get("stage_no")) == current for stage in stages):
        return reject("feedback_stage_unverified")
    checked.append("feedback_and_validity")

    safety_report = decision.get("safety_report")
    if isinstance(safety_report, dict):
        if safety_report.get("fallback_source") is not None:
            issues.append("safety_fallback")
        coverage = read_bounds_check(safety_report)
        report["published_bounds"] = coverage
        active = [i for i, n in enumerate(base) if n]
        if (safety_report.get("safe") is False or safety_report.get("safety_status") in ("invalid", "no_action")
                or coverage["status"] != "checked" or coverage["checked_indexes"] != active):
            issues.append("published_bounds_unverified")
    else:
        # 早期离线样例只有许可、入仓报文和候选边界。
        missing["published_bounds"] = "no_safety_report"
        if "safety_report" in decision:
            issues.append("published_bounds_unverified")

    for i, (stage, old, new) in enumerate(zip(stages, base, greens)):
        low, high = stage.get("min_green_s"), stage.get("max_green_s")
        if low is None or high is None:
            missing[f"phase_{i}_bounds"] = "not_in_candidate"
            issues.append(f"phase_{i}_bounds_missing")
            continue
        if type(low) is not int or type(high) is not int or not 0 <= low <= high:
            issues.append(f"phase_{i}_bounds_invalid")
            continue
        checked.append(f"phase_{i}_bounds")
        # 首段零秒只允许沿用单口已明确锁定的占位。其他零值会截断配时。
        if (not old or not new) and not (i == 0 and old == new == low == high == 0):
            issues.append(f"phase_{i}_unexpected_zero")
        if not low <= new <= high or not low <= old <= high:
            issues.append(f"phase_{i}_out_of_bounds")
    total = sum(greens)
    checked.append("minimum_total_green")
    if total < MINIMUM_TOTAL_GREEN_SECONDS:
        issues.append("below_minimum_total_green")
    limit = candidate.get("max_total_green_s")
    if limit is None:
        missing["max_total_green_s"] = "not_in_candidate"
    elif type(limit) is not int or limit < 0:
        issues.append("invalid_total_green_limit")
    else:
        checked.append("max_total_green_s")
        if total > limit or sum(base) > limit:
            issues.append("exceeds_total_green_limit")
    if wave_road is not None:
        index = advice.get("coordination_stage_index")
        start = advice.get("green_start_seconds")
        if (type(index) is not int or index != wave_road.stage_index or not 0 <= index < len(stages)
                or stages[index]["phase"] != wave_road.phase or greens[index] == 0):
            return reject("coordination_stage_mismatch")
        # clearance_seconds 是走廊提供的合计间隔，无法据此拆出黄灯或全红。
        if type(cycle) is not int or total + wave_road.clearance_seconds != cycle:
            return reject("common_cycle_mismatch")
        if type(start) is not int or not 0 <= start < cycle or (wave_road.travel_seconds == 0 and start):
            return reject("invalid_green_start")
        checked.append("wave_stage_cycle_offset")
    if not issues:
        report["status"] = "partial"
    return report
