"""通州平台路口的方向底数。时段表保留阶段身份，方向经验只影响当前批次。"""

import math
from datetime import datetime
from zoneinfo import ZoneInfo

from lib.controller_timetable import (
    controller_period_end, effective_period_bounds, reference_period_at, traffic_period_at,
)
from lib.data_ANS.phase_definitions import PHASE_DIRECTION_MAP
from lib.platform_flow_coverage import missing_flow
from .phase_adapter import MINIMUM_TOTAL_GREEN_SECONDS, phase_bounds
from .phase_demand import adjust_phase_service


_BEIJING = ZoneInfo("Asia/Shanghai")
_MATCHED = "方向经验"
_OVER_CAPACITY = "超出经验容量，只加不减"


def fine_turn_plan(config, static, permission, vector, evidence, observed, now, *, allow_phase_adjustment):
    phases, lows, highs = phase_bounds(config)
    slot = permission["platform_schedule"]
    program = permission["program"]
    period = permission.get("period") or reference_period_at(config, len(phases), now, program, slot, static=static)
    if not period or "phase_times" not in period or len(vector) != 10:
        return None
    baseline = period["phase_times"]
    lows, highs = effective_period_bounds(lows, highs, static, period.get("min_phase_times"))
    lows, highs = list(map(math.ceil, lows)), list(map(math.floor, highs))
    groups = [PHASE_DIRECTION_MAP[p] for p in phases]
    indexes = {}
    for i, group in enumerate(groups):
        if highs[i] == 0:
            continue
        for movement in group:
            indexes.setdefault(movement, []).append(i)
    base = {m: sum(baseline[i] for i in stages) for m, stages in indexes.items()}
    extra = {m: base[m] - sum(lows[i] for i in stages) for m, stages in indexes.items()}

    evidence = evidence or {}
    input_issue = evidence.get("input_issue")
    cold_start_issue = None
    # 上游只为通过质量校验且已选中的新向量提供方向目标。周期不足只阻断冷启动，
    # 不清空同批已核实的经验，也不改写普通配时和中断恢复共用的原始证据。
    if input_issue == "insufficient_stable_stage_feedback" and evidence.get("experience_revision"):
        cold_start_issue, input_issue = input_issue, None
    aligned = vector == evidence.get("direction_vector") and not input_issue
    flows = evidence.get("movement_flows", {}) if aligned else {}

    def current_targets(key):
        return {m: green for m, green in evidence.get(key, {}).items()
                if m in indexes and type(green) is int and green > 0 and flows.get(m, 0) > 0
                and observed.get(m, 0) > now}

    hits = current_targets("matched_green_times")
    limited = current_targets("over_capacity_green_times")
    # 最高有效档只给本轮提供保底目标，不写入阈值命中或底数学习样本。
    targets = {**hits, **limited}
    fixed = slot.get("fixed_only") or period.get("mode") == "reference"
    band = traffic_period_at(period, now)
    times = list(baseline)
    sources, deadlines = [], []
    for i, group in enumerate(groups):
        local_targets = [m for m in group if m in targets]
        gaps = missing_flow([phases[i]], observed, now)[0]
        if fixed or lows[i] == highs[i] or not group:
            sources.append("固定阶段")
        elif not allow_phase_adjustment:
            sources.append("协调保护，守底数")
        elif not any(observed.get(m, 0) > now for m in group):
            sources.append("缺测守底数")
        elif not local_targets:
            sources.append("缺经验守底数")
        elif any(len(indexes[m]) != 1 for m in group):
            sources.append("多阶段共用方向，保留原分段")
        else:
            # 单放兼顾直行和左转，共放兼顾各进口，目标取同时放行所需的最长时间。
            over_capacity = any(m in limited for m in local_targets)
            delta = max(targets[m] - base[m] for m in local_targets)
            if over_capacity or gaps or band == "peak" or any(flows.get(m, 0) > 0 and m not in targets for m in group):
                delta = max(0, delta)
            times[i] = max(lows[i], min(highs[i], baseline[i] + delta))
            sources.append(_OVER_CAPACITY if over_capacity else _MATCHED)
            deadlines.extend(observed[m] for m in local_targets)
            if times[i] < baseline[i]:
                deadlines.append(missing_flow([phases[i]], observed, now)[2])

    limit = period.get("max_total_green")
    if sum(times) < MINIMUM_TOTAL_GREEN_SECONDS or (limit is not None and sum(times) > limit):
        # 整轮无法满足时还原有效基准，不从缺测或重复放行阶段借秒。
        times = list(baseline)
        sources = ["整轮约束守底数" if s in (_MATCHED, _OVER_CAPACITY) else s for s in sources]

    if permission["mode"] == "observed_flow":
        permission = {**permission, "valid_until": min(permission["valid_until"], controller_period_end(period, now),
                                                        *deadlines)}
    proof = permission
    partial = permission["mode"] == "reference"
    if partial and not evidence.get("experience_revision"):
        times = list(baseline)
        sources = ["协调或经验来源未确认，守底数" if s in (_MATCHED, _OVER_CAPACITY) else s for s in sources]
    if partial and times != baseline:
        proof = {**permission, "mode": "phase_service", "traffic_period": band,
                 "baseline_mode": "reference", "baseline_valid_until": permission["valid_until"],
                 "baseline_greens": list(baseline), "checked_greens": times,
                 "adjustment_basis": "partial_reference", "valid_until": min(permission["valid_until"], *deadlines)}

    service = evidence.get("phase_service")
    if aligned and not cold_start_issue and service and "缺经验守底数" in sources:
        # 固定阶段和协调保护在上方已有各自的原因，只对缺经验阶段使用现场反馈。
        active = {frozenset(group) for group, source in zip(groups, sources) if source == "缺经验守底数"}
        names, rows = service.get("phase_names", []), service.get("stages", [])
        if len(names) == len(rows) and all(isinstance(n, str) for n in names):
            filtered = {**service, "stages": [row if frozenset(PHASE_DIRECTION_MAP.get(n, ())) in active else {}
                                               for n, row in zip(names, rows)]}
            adjusted = adjust_phase_service(times, config, static, permission, filtered, observed, now)
            if adjusted:
                new_times, adjusted_proof = adjusted
                sources = ["冷启动阶段反馈" if a != b else s for a, b, s in zip(times, new_times, sources)]
                if partial:
                    adjusted_proof.update(baseline_greens=list(baseline),
                                          valid_until=min(proof["valid_until"], adjusted_proof["valid_until"]))
                times, proof = new_times, adjusted_proof
    if proof["mode"] == "observed_flow":
        proof = {**proof, "checked_greens": list(times)}
    local = datetime.fromtimestamp(now, _BEIJING)
    return times, proof, {
        "period": [period["start"], period["end"]], "stage_numbers": slot["stage_numbers"],
        "observed_at": local.isoformat(timespec="seconds"), "traffic_period": band,
        "sample_bucket": local.replace(minute=local.minute // 30 * 30, second=0, microsecond=0).isoformat(),
        "max_total_green": limit, "phase_reference": baseline, "minimums": lows, "maximums": highs,
        "source_signature": slot.get("base_signature"), "baseline_version": slot.get("baseline_version", "平台"),
        "baseline_issue": slot.get("baseline_issue"), "direction_base": base, "above_minimum": extra,
        "experience_revision": evidence.get("experience_revision"), "matched_targets": hits,
        "experience_lane_masks_sha256": evidence.get("experience_lane_masks_sha256"),
        "unverified_capacity_movements": evidence.get("unverified_capacity_movements", []),
        "over_capacity_targets": limited,
        "movement_flows": flows, "missing_approaches": permission["missing_approaches"],
        "input_issue": input_issue or (None if aligned else "无匹配的本批车流候选"),
        "cold_start_issue": cold_start_issue, "stage_reasons": sources, "phase_candidate": times,
    }
