"""Pure-flow intersection state selection."""

import json
import logging
from infra.logging import decision_batch_id

from lib.controller_timetable import reference_period_at
from lib.platform_timetable import resolve_timetable, schedule_for_program
from lib.platform_flow_coverage import flow_dispatch_permission, missing_flow, recent_flow_experience
from lib.fine_turn_reference import uses_fine_turn
from .fine_turn import fine_turn_plan
from .phase_demand import adjust_phase_service
from lib.data_ANS.phase_definitions import PHASE_DIRECTION_MAP
from lib.instance_roads import road_group
from lib.intersection_strategy import requires_schedule, uses_platform_phase_timing, program_id_override
from lib.control_functions.global_processors.phase_adapter import (
    allocate_phase_budget, allocate_phase_times, complete_phase_cycle, matching_phase_offsets,
    phase_bounds, phase_flow_evidence, project_observed_green,
)

LOGGER = logging.getLogger("FlowControl")


def select_flow_control_state(cross_id, demand, road_config, hour):
    if uses_platform_phase_timing(cross_id):
        # 平台方案号不对应旧的 0/1/2 方向状态语义。
        # 使用配置中的默认方案，仍允许 road_state 显式指定其他方案。
        state = str(program_id_override(cross_id))
        if state in road_config:
            return state
        raise ValueError(f"Configured default platform program {state} is missing")
    differences = [demand["R"] - demand["L"], demand["L"] - demand["R"], demand["D"] - demand["U"], demand["U"] - demand["D"]]
    state, maximum = "0", 0
    for index, value in enumerate(differences):
        if str(index + 1) in road_config and value > maximum:
            state, maximum = str(index + 1), value
    if maximum > 15:
        return state
    if hour < 5 and "5" in road_config:
        state = "5"
    # 与 V2.65 保持一致：部分路口的高峰强制状态带尾逗号（tuple）。
    # tuple 在后续 road_config[state] 查表时会抛 KeyError，整体回退到
    # 时段表方案（Get_time_map），这正是 V2.65 的原始行为，不能去掉。
    overrides = {
        "1300306": (((7, 8), "21"), ((17, 18), "21")),
        "1300255": (((6, 8), ("21",)),),
        "1300364": (((7, 8), ("4",)), ((16, 18), ("4",))),
        "1300039": (((7, 8), ("2",)),),
        "1300108": (((16, 19), ("1",)),),
        "1300120": (((8, 11), ("2",)),),
    }
    for window, value in overrides.get(str(cross_id), ()):
        if window[0] <= hour <= window[1]:
            state = value
    return state


def generate_flow_phase_plan(plan, demand, state_config):
    """Generate flow phases using the legacy dedicated half-phase rules."""
    phases = state_config["phase"]
    # 两套下限逐相位取大（详见 mixed_control 同款说明），只增不减地兜底。
    signal_minimums = state_config.get("min_pass_time") or []
    platform_minimums = state_config.get("platform_min_pass_time") or []
    mins = [
        max(
            signal_minimums[i] if i < len(signal_minimums) else 0,
            platform_minimums[i] if i < len(platform_minimums) else 0,
        )
        for i in range(8)
    ]
    maxs = state_config["max_pass_time"]
    marks = {name: -1 for name in ("L", "R", "U", "D", "LR", "UD")}
    for i, name in enumerate(phases[:8]):
        if name in marks: marks[name] = i
    l, r, u, d = (demand[k] for k in ("L", "R", "U", "D"))
    for i, name in enumerate(phases[:8]):
        if name == "UD": value = max(u, d) if marks["U"] == marks["D"] == -1 else min(u, d) - (10 if marks["U"] != -1 and marks["D"] != -1 else 0)
        elif name in ("UD1", "UD2"): value = max(u, d) // 2
        elif name == "LR": value = max(l, r) if marks["L"] == marks["R"] == -1 else min(l, r) - (10 if marks["L"] != -1 and marks["R"] != -1 else 0)
        elif name in ("LR1", "LR2"): value = max(l, r) // 2
        elif name == "LRL": value = max(demand["LTL"], demand["RTL"]) + max(l, r) * .05
        elif name == "UDL": value = max(demand["UTL"], demand["DTL"]) + max(u, d) * .05
        elif name == "L": value = max(max(l-r, 0)+10, 15) if marks["R"] != -1 and marks["LR"] != -1 else (max(l-r, 15) if marks["LR"] != -1 else l)
        elif name == "R": value = max(max(r-l, 0)+10, 15) if marks["L"] != -1 and marks["LR"] != -1 else (max(r-l, 15) if marks["LR"] != -1 else r)
        elif name in ("U", "D"):
            own, other, other_mark = (u, d, marks["D"]) if name == "U" else (d, u, marks["U"])
            value = max(max(u-d, 0)+10, 15, max(d-u, 0)+10) if other_mark != -1 and marks["UD"] != -1 else (max(own-other, 15) if marks["UD"] != -1 else own)
        elif name == "P":
            plan[i] = sum(plan[:10]) * .25 + mins[i]
            continue
        else: continue
        plan[i] = max(min(value, maxs[i]), mins[i])
    return plan


def _process_legacy_flow_intersection(cross_id, current_plan, road_config, hour,
                              forced_state_selector, schedule_loader):
    """Run one complete pure-flow intersection branch."""
    report = {"success": False, "cross_id": str(cross_id), "state": None,
              "fallback": None, "error": None}
    try:
        if current_plan == [0] * 10:
            plan = schedule_loader(int(cross_id))[str(hour)]
            report.update({"success": True, "fallback": "time_schedule"})
            return plan, report
        demand = {"L": max(current_plan[2], 0), "R": max(current_plan[3], 0),
                  "U": max(current_plan[0], 0), "D": max(current_plan[1], 0),
                  "UTL": current_plan[4], "DTL": current_plan[5],
                  "LTL": current_plan[6], "RTL": current_plan[7]}
        for index in range(8):
            current_plan[index] = 0
        state = select_flow_control_state(cross_id, demand, road_config, hour)
        report["computed_state"] = state
        state = forced_state_selector(str(cross_id), state)
        generate_flow_phase_plan(current_plan, demand, road_config[state])
        current_plan[9] = int(state)
        report.update({"success": True, "state": state})
        return current_plan, report
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
        # 与 V2.65 的内层 try/except 语义一致：状态计算或相位生成
        # 异常时保持当前 plan（已清零，交由后续最小周期等公共处理），
        # 不在这里回退时段表。
        return current_plan, report


def _controller_timing(config, current_plan, evidence, phase_plan, timestamp, report, *,
                       coverage_known, schedule, static, demand, unresolved):
    phases, lows, highs = phase_bounds(config)
    period = None
    if timestamp is not None:
        try:
            period = reference_period_at(config, len(phases), timestamp, report["state"], schedule, static=static)
        except (ValueError, TypeError, NotImplementedError) as error:
            report["controller_period_error"] = str(error)
    missing = {}
    if period and period.get("mode") == "reference":
        reason = "scheduled_reference"
    elif not any(current_plan[:8]):
        reason = "empty_direction_plan"
    elif evidence is None:
        reason = "flow_evidence_unavailable"
    elif current_plan == evidence["direction_vector"]:
        # 未携带进口观测的旧回放仅有方向需求。现场已有观测时，零需求是有效结果。
        if not coverage_known:
            for index, phase in enumerate(phases):
                _, gaps = phase_flow_evidence(phase, evidence["movement_flows"])
                if gaps:
                    missing[str(index + 1)] = gaps
        reason = evidence.get("input_issue") or ("incomplete_phase_flow" if missing else None)
        # 跳过首段后的灯态可以证明周期，未必能匹配冷启动边界。缺经验的占位秒数不能替代参考。
        if not reason and config.get("_skip_first_stage"):
            reason = evidence.get("cold_start_issue")
        if not reason and not (phase_plan or {}).get("flow_weights"):
            # 普通路径可能借全口最长档。若本方向仅有残缺档，改用同方案对应阶段的底数。
            # 多次放行不能从一个方向总秒数还原原分段，直接保留整套时段参考。
            if unresolved and period and period.get("phase_times"):
                replacements = {}
                for movement in sorted(unresolved):
                    stages = [i for i, name in enumerate(phases)
                              if highs[i] > 0 and movement in PHASE_DIRECTION_MAP[name]]
                    if len(stages) > 1:
                        reason = "unverified_repeated_phase_capacity"
                        break
                    if stages:
                        replacements[movement] = period["phase_times"][stages[0]]
                if replacements and not reason:
                    demand.update(replacements)
                    report["unverified_capacity_reference"] = replacements
            if not reason:
                return None
    else:
        return None
    if period is None or "phase_times" not in period:
        if reason:
            report["reference_unavailable"] = {"reason": reason, "missing_movements": missing}
        return None
    times, cycle = complete_phase_cycle(period["phase_times"], lows, highs)
    audit = {"phase_names": phases, "minimums": lows, "maximums": highs, **cycle,
             "controller_period": period, "missing_movements": missing}
    if not reason and len({frozenset(PHASE_DIRECTION_MAP[p]) for p in phases}) < len(phases):
        # 同一组方向在一圈放行多次，整窗车流无法区分各次放行的需求。
        reason = "repeated_phase_movements"
    if not reason:
        # 反馈周期的起点可以不同；把权重移到选中方案的阶段顺序。
        offset = matching_phase_offsets(phases, phase_plan["phase_names"])[0]
        weights = phase_plan["flow_weights"]
        if offset:
            weights = weights[-offset:] + weights[:-offset]
        # 过车权重为零不足以证明该阶段可以减绿。有实际空放证据时仍由阶段微调处理。
        if any(weight == 0 and maximum > 0 for weight, maximum in zip(weights, highs)):
            reason = "zero_phase_flow_weight"
    if reason:
        return times, {**audit, "fallback": "controller_period", "timing_source": "controller_period",
                       "reference_reason": reason}
    times, budget = allocate_phase_budget(weights, config, sum(times))
    return times, {**audit, **budget, "timing_source": "controller_period_flow_budget"}


def _process_platform_intersection(cross_id, current_plan, road_config, hour,
                                  forced_state_selector, schedule_loader, cold_start_phase_plan,
                                  flow_evidence, decision_timestamp, observed_until, schedule, static_programs, allow_phase_adjustment):
    report = {"success": False, "cross_id": str(cross_id), "state": None,
              "fallback": None, "error": None}
    try:
        if schedule:
            default_state = schedule["program"]
        elif requires_schedule(cross_id):
            # 找不到合法时段时只能匹配独立的人工指定，不能猜方案或使用旧小时表。
            default_state = None
        elif observed_until is not None and road_group(cross_id) == "tongzhou":
            # 通州重编方案号后，旧默认号可能已失效。先匹配人工规则，再校验选中方案和观测覆盖。
            default_state = str(program_id_override(cross_id))
        else:
            default_state = select_flow_control_state(cross_id, {}, road_config, hour)
        adaptive = (schedule or {}).get("adaptive_program")
        if adaptive and observed_until:
            phases = phase_bounds(road_config[adaptive])[0]
            if not missing_flow(phases, observed_until, decision_timestamp)[0]:
                default_state = adaptive
        report["computed_state"] = default_state
        state = str(forced_state_selector(str(cross_id), default_state))
        if default_state is None and state not in road_config:
            report.update(timing_source="withheld", flow_dispatch={
                "mode": "withheld", "reason": "no_selected_schedule", "program": None,
            })
            return None, report
        report["state"] = state
        if state not in road_config:
            raise ValueError(f"selected platform program {state} is missing")
        schedule = schedule_for_program(schedule, state)
        static = static_programs.get(state)
        mandatory = requires_schedule(cross_id)
        if observed_until is not None or mandatory:
            manual = mandatory and state != default_state
            permission = flow_dispatch_permission(
                state, road_config[state], {} if manual else observed_until or {}, decision_timestamp,
                schedule=schedule, static=static,
            )
            if manual and permission.get("period", {}).get("mode") != "reference":
                permission.update(mode="withheld", reason="no_independent_fixed_reference")
            report["flow_dispatch"] = permission
            if permission["mode"] == "withheld":
                report["timing_source"] = "withheld"
                return None, report
            if (schedule and schedule["program"] == state and uses_fine_turn(str(cross_id))
                    and not (mandatory and schedule.get("fixed_only"))):
                try:
                    fine = fine_turn_plan(road_config[state], static, permission, current_plan,
                                          flow_evidence, observed_until, decision_timestamp,
                                          allow_phase_adjustment=allow_phase_adjustment)
                except (ValueError, KeyError, TypeError, NotImplementedError) as error:
                    report.update(timing_source="withheld", error=str(error),
                                  flow_dispatch={**permission, "mode": "withheld", "reason": "invalid_fine_turn_basis"})
                    return None, report
                if fine is not None:
                    times, proof, trace = fine
                    report.update(success=True, timing_source="fine_turn", fine_turn=trace,
                                  flow_dispatch=proof, phase_names=permission["phases"])
                    return times + [0] * (9 - len(times)) + [int(state)], report
            if permission["mode"] == "reference":
                times = permission["period"]["phase_times"]
                fixed_only = schedule and schedule.get("fixed_only") and schedule["program"] == state
                report.update(success=True, timing_source="controller_period", fallback="controller_period",
                              reference_reason="fixed_platform_program" if fixed_only else "missing_flow_approaches",
                              controller_period=permission["period"])
                return times + [0] * (9 - len(times)) + [int(state)], report
        if len(current_plan) != 10:
            raise ValueError("direction vector must contain ten slots")
        directions = ("U", "D", "L", "R", "UTL", "DTL", "LTL", "RTL")
        demand = dict(zip(directions, current_plan[:8]))
        phase_plan = None
        unresolved = set((flow_evidence or {}).get("unverified_capacity_movements", ()))
        if cold_start_phase_plan and current_plan == cold_start_phase_plan["direction_vector"]:
            observed = cold_start_phase_plan
            phases, _, _ = phase_bounds(road_config[state])
            if state in observed["program_ids"] and matching_phase_offsets(phases, observed["phase_names"]):
                phase_plan = observed
                unresolved.difference_update(observed.get("base_direction_times", {}))
            elif "base_direction_times" in observed:
                projected = project_observed_green(observed, phases)
                demand.update(observed["base_direction_times"])
                demand.update(projected)
                unresolved.difference_update(projected)
                report.update(timing_source="selected_program_stage_projection",
                              cold_start_programs=observed["program_ids"])
        reference = _controller_timing(road_config[state], current_plan, flow_evidence, phase_plan,
                                       decision_timestamp, report, coverage_known=observed_until is not None,
                                       schedule=schedule, static=static, demand=demand, unresolved=unresolved)
        if reference is not None:
            times, audit = reference
        elif not any(current_plan[:8]):
            # 时刻表按默认方案排列，不能将其位置时间套给相位顺序不同的强制方案。
            if state == default_state:
                vector = (schedule_loader(int(cross_id)) or {}).get(str(hour))
                if vector is not None and len(vector) != 10:
                    raise ValueError("timetable vector must contain ten slots")
                phases, lows, highs = phase_bounds(road_config[state])
                times = lows if vector is None else vector[:len(phases)]
                times, cycle_audit = complete_phase_cycle(times, lows, highs)
                audit = {"phase_names": phases, "minimums": lows, "maximums": highs,
                         **cycle_audit}
                report["fallback"] = "validated_default_minimums" if vector is None else "time_schedule"
            else:
                times, audit = allocate_phase_times(demand, road_config[state])
                report["fallback"] = "forced_program_minimums"
        else:
            times, audit = allocate_phase_times(demand, road_config[state], phase_plan=phase_plan)
        plan = times + [0] * (10 - len(times))
        plan[9] = int(state)
        report.update(audit)
        report["quality_issues"] = []
        if audit.get("unmapped_movements"):
            report["quality_issues"].append("program_does_not_cover_all_movements")
        if audit.get("unmet_movement_times"):
            report["quality_issues"].append("movement_targets_not_fully_met")
        report["success"] = True
        return plan, report
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
        if requires_schedule(cross_id) or (observed_until is not None and "flow_dispatch" not in report):
            report.update(timing_source="withheld", flow_dispatch={
                "mode": "withheld", "reason": "flow_program_not_verified", "program": report["state"],
            })
            return None, report
        # 转换失败时只允许回退至经过边界校验的默认方案；不把方向向量当相位下发。
        try:
            default = select_flow_control_state(cross_id, {}, road_config, hour)
            phases, lows, highs = phase_bounds(road_config[default])
            try:
                vector = list(schedule_loader(int(cross_id))[str(hour)])
                if len(vector) != 10:
                    raise ValueError("invalid fallback timetable")
                times = vector[:len(phases)]
                fallback = "validated_default_timetable"
            except (KeyError, TypeError, ValueError, OSError):
                times = lows
                fallback = "validated_default_minimums"
            times, cycle_audit = complete_phase_cycle(times, lows, highs)
            plan = times + [0] * (10-len(times))
            plan[9] = int(default)
            report.update({"success": True, "state": default, "fallback": fallback,
                           "phase_names": phases, "minimums": lows, "maximums": highs,
                           **cycle_audit})
            return plan, report
        except Exception as fallback_error:
            report["fallback_error"] = f"{type(fallback_error).__name__}: {fallback_error}"
            return [0] * 10, report


def process_flow_intersection(cross_id, current_plan, road_config, hour,
                              forced_state_selector, schedule_loader, *, cold_start_phase_plan=None,
                              flow_evidence=None, decision_timestamp=None, observed_until=None,
                              allow_phase_adjustment=True, static_programs=None, resolved_timetable=None,
                              history_context=None, timetable_audit=None):
    original = list(current_plan)
    platform = uses_platform_phase_timing(cross_id)
    if platform:
        static_programs = static_programs or {}
        if timetable_audit is None:
            timetable_audit = {}
        road_config, schedule = resolved_timetable or resolve_timetable(
            cross_id, road_config, decision_timestamp, static_programs, audit=timetable_audit,
        )
        if requires_schedule(cross_id) and (
            not schedule or schedule.get("fixed_only") or not uses_fine_turn(cross_id)
        ):
            allow_phase_adjustment = False
        plan, report = _process_platform_intersection(
            cross_id, current_plan, road_config, hour, forced_state_selector, schedule_loader,
            cold_start_phase_plan, flow_evidence, decision_timestamp, observed_until, schedule, static_programs,
            allow_phase_adjustment,
        )
        service = (flow_evidence or {}).get("phase_service")
        permission = report.get("flow_dispatch")
        recent_gap = {}
        if history_context is not None:
            if plan and permission and flow_evidence and history_context.get("flow_window_seconds"):
                state = permission["program"]
                try:
                    period = permission.get("period") or reference_period_at(
                        road_config[state], len(permission["phases"]), decision_timestamp, state,
                        permission.get("platform_schedule"), static=static_programs.get(state),
                    )
                    recent_gap = recent_flow_experience(cross_id, history_context, permission, period,
                                                       flow_evidence, observed_until, decision_timestamp)
                except (ValueError, TypeError, KeyError, NotImplementedError):
                    history_context.pop("recent_flow_experience", None)
                if recent_gap:
                    permission["recent_flow_gap"] = recent_gap
            else:
                history_context.pop("recent_flow_experience", None)
        issue = (flow_evidence or {}).get("input_issue")
        if ("fine_turn" not in report and allow_phase_adjustment and plan and permission and service
                and (not issue or (issue == "runtime_flow_data_empty" and recent_gap))
                and flow_evidence.get("direction_vector") == original):
            count = len(permission["phases"])
            state = permission["program"]
            try:
                adaptive = (schedule or {}).get("adaptive_program")
                if (adaptive and observed_until and state == schedule["program"]
                        and str(forced_state_selector(str(cross_id), adaptive)) == adaptive):
                    # 部分缺测时，仅在旧方案确实能安全微调时才换号；没有调整仍发平台原表。
                    alternate = flow_dispatch_permission(
                        adaptive, road_config[adaptive], observed_until, decision_timestamp,
                        schedule=schedule_for_program(schedule, adaptive), static=static_programs.get(adaptive),
                    )
                    if alternate["mode"] == "reference" and alternate["period"]["phase_times"] == plan[:count]:
                        state, permission = adaptive, alternate
                adjustment = adjust_phase_service(plan[:count], road_config[state], static_programs.get(state),
                                                  permission, service, observed_until if not issue else {}, decision_timestamp,
                                                  recent_gap=recent_gap if state == report["state"] else None)
            except (ValueError, TypeError, KeyError, NotImplementedError) as error:
                # 保留本路口原有的发送校验，单个过期或不一致的时段不能打断整批决策。
                report["phase_service_error"] = str(error)
                adjustment = None
            if adjustment:
                plan[:count], report["flow_dispatch"] = adjustment
                plan[9] = int(state)
                report.update(state=state, timing_source="phase_service", base_timing_source=report.get("timing_source"))
    else:
        plan, report = _process_legacy_flow_intersection(
            cross_id, current_plan, road_config, hour, forced_state_selector, schedule_loader,
        )
    report["road_group"] = road_group(cross_id)
    report["input_direction_vector"] = original
    report["adapted_phase_vector"] = list(plan) if plan is not None else None
    report["is_final"] = False
    if platform:
        report["batch_id"] = decision_batch_id.get()
        report["timetable"] = timetable_audit
        permit = report.get("flow_dispatch")
        if permit and timetable_audit.get("manual_program") is not None:
            permit["manual_program"] = timetable_audit["manual_program"]
        if requires_schedule(cross_id) and permit and permit["mode"] == "withheld" and not schedule:
            permit["reason"] = timetable_audit.get("issue", "no_selected_schedule")
        state_config = road_config.get(str(report["state"]), {}) if isinstance(road_config, dict) else {}
        if not isinstance(state_config, dict):
            state_config = {}
        report["selected_program"] = {
            key: state_config[key] for key in ("phase", "min_pass_time", "max_pass_time",
                                               "platform_min_pass_time", "platform_max_pass_time")
            if key in state_config
        }
        LOGGER.info("flow_control %s", json.dumps(report, separators=(",", ":")))
    return plan, report
