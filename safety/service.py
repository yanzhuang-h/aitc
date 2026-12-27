"""全局协调后的确定性安全门，不依赖模型或共享路口决策状态。"""

from __future__ import annotations

from collections import Counter
import copy
import logging
import math
import re
import time
from typing import Any, Callable

from pydantic import ValidationError

from control.adapters import signal_plan_from_legacy, signal_plan_to_legacy
from infra.logging import decision_batch_id
from lib.platform_timetable import skips_leading_stage
from lib.intersection_strategy import requires_schedule, resolve_output_program_id
from .coverage import bounds_check
from .schemas import PlanSafetyResult


class ControlSafetyEngine:
    """保留既有时长修正；结构错误与修正后仍不合法的方案进入原策略 fallback。"""

    def __init__(
        self, *, config_supplier: Callable[[], dict], phase_check: Callable,
        fallback_loader: Callable[[str, float], Any] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.config_supplier = config_supplier
        self.phase_check = phase_check
        self.fallback_loader = fallback_loader
        self.logger = logger or logging.getLogger("aitc.control.safety")

    def check(self, intersection_id: str, raw_plan: Any, *, config: dict | None = None) -> PlanSafetyResult:
        """只读检查；不取整、不修正、不调用模型，缺规则返回 partial。"""
        try:
            plan = signal_plan_from_legacy(intersection_id, raw_plan)
        except (ValueError, ValidationError):
            return PlanSafetyResult(intersection_id=intersection_id, status="invalid", issues=["invalid_signal_plan_contract"])
        issues = []
        if plan.reserved != 0:
            issues.append("reserved_slot_must_be_zero")
        program = plan.program_id
        if isinstance(program, str):
            if not re.fullmatch(r"[0-9]+", program):
                issues.append("invalid_program_id")
            else:
                try:
                    program = int(program)
                except ValueError:
                    issues.append("invalid_program_id")
        elif program < 0 or program != int(program):
            issues.append("invalid_program_id")
        else:
            program = int(program)
        skip_first = skips_leading_stage(intersection_id, program, time.time())
        ended = False
        for index, duration in enumerate(plan.phase_times):
            if index == 0 and skip_first:
                if duration != 0:
                    issues.append("skipped_stage_must_be_zero")
                continue
            if duration == 0:
                ended = True
            elif ended:
                issues.append(f"phase_{index}_after_zero_terminator")
        if issues:
            return PlanSafetyResult(intersection_id=intersection_id, status="invalid", plan=plan, issues=issues)
        if not any(plan.phase_times):
            if program == 0:
                return PlanSafetyResult(intersection_id=intersection_id, status="no_action", plan=plan)
            return PlanSafetyResult(intersection_id=intersection_id, status="invalid", plan=plan, issues=["empty_active_program"])

        config = self.config_supplier() if config is None else config
        if intersection_id not in config:
            return PlanSafetyResult(intersection_id=intersection_id, status="partial", plan=plan, missing_rules=["intersection_config"])
        programs = config[intersection_id]
        if not isinstance(programs, dict):
            return PlanSafetyResult(intersection_id=intersection_id, status="invalid", plan=plan, issues=["invalid_static_config"])
        rules = programs.get(str(program))
        if rules is None:
            return PlanSafetyResult(intersection_id=intersection_id, status="partial", plan=plan, missing_rules=["program_config"])
        if not isinstance(rules, dict) or not rules:
            return PlanSafetyResult(intersection_id=intersection_id, status="invalid", plan=plan, issues=["invalid_static_config"])
        for key, bounds in rules.items():
            if (not isinstance(key, str) or not re.fullmatch(r"[0-8]", key)
                    or not isinstance(bounds, (list, tuple)) or len(bounds) != 2
                    or any(isinstance(v, bool) or not isinstance(v, (int, float))
                           or isinstance(v, float) and not math.isfinite(v) or v < 0 for v in bounds)
                    or bounds[0] > bounds[1]):
                return PlanSafetyResult(intersection_id=intersection_id, status="invalid", plan=plan, issues=["invalid_static_config"])
        missing = []
        for index, duration in enumerate(plan.phase_times):
            if index == 0 and skip_first:
                continue
            bounds = rules.get(str(index))
            if bounds is None:
                if duration > 0:
                    missing.append(f"phase_{index}_bounds")
            elif duration == 0 and bounds[0] > 0:
                issues.append(f"phase_{index}_required_by_config")
            elif not bounds[0] <= duration <= bounds[1]:
                issues.append(f"phase_{index}_out_of_bounds")
        return PlanSafetyResult(
            intersection_id=intersection_id, status="invalid" if issues else "partial" if missing else "valid",
            plan=plan, issues=issues, missing_rules=missing,
        )

    def finalize(self, plans: dict[str, Any], *, fallback_plans: dict[str, Any] | None = None,
                 configured_roads: set[str] | None = None) -> tuple[dict, dict]:
        """同一批次固定配置快照，逐路口检查；所有 fallback 重新过同一道安全门。"""
        config = copy.deepcopy(self.config_supplier())
        now = time.time()
        final, reports = {}, {}
        partial_sources = Counter()
        unchecked = {}
        for road, raw_plan in plans.items():
            result, legacy_report, corrections = self._prepare(road, raw_plan, config, configured_roads)
            source, reason = None, None
            invalid = result.status == "invalid"
            scheduled = requires_schedule(road)
            empty_with_program = result.status == "no_action" and (
                scheduled or resolve_output_program_id(road, None) is not None
            )
            if invalid or empty_with_program:
                reason = list(result.issues) or ["empty_phase_plan"]
                if invalid:
                    fallback, report, changes = self._prepare(
                        road, (fallback_plans or {}).get(road), config, configured_roads)
                    # 沿用旧候选可回退到 partial 的兼容策略。
                    if fallback.status in {"valid", "partial"}:
                        result, legacy_report, corrections, source = fallback, report, changes, "baseline_candidate"
                if source is None and self.fallback_loader is not None and not scheduled:
                    timetable = self.fallback_loader(road, now)
                    fallback, report, changes = self._prepare(road, timetable, config, configured_roads)
                    if fallback.status in {"valid", "partial"}:
                        result, legacy_report, corrections, source = fallback, report, changes, "timetable"
                    elif timetable is not None:
                        reason.extend(f"timetable:{issue}" for issue in fallback.issues)
                if source is None:
                    # 复用旧 selector 的无动作标记；不是新造的全红或绿灯方案。
                    result = self.check(road, [0] * 10, config=config)
                    legacy_report, corrections, source = {"check_status": 2, "msg": "Unsafe plan blocked", "modifications": []}, [], "no_action"
            final[road] = signal_plan_to_legacy(result.plan)
            reports[road] = dict(legacy_report, safety_status=result.status, safe=result.safe,
                                 issues=result.issues, missing_rules=result.missing_rules,
                                 safety_modifications=corrections, fallback_source=source, fallback_reason=reason)
            if result.status == "no_action":
                reports[road]["bounds_check"] = bounds_check([], [], [], [])
            if source is not None:
                self.logger.warning("Safety fallback intersection=%s source=%s reason=%s", road, source, reason)
            if result.status == "partial":
                evidence = reports[road].get("bounds_check", {})
                state = evidence.get("status", "unknown")
                partial_sources[f"{evidence.get('source', 'unknown')}/{state}"] += 1
                if state != "checked":
                    unchecked[road] = (result.plan.program_id, evidence.get("missing_indexes"))
        if partial_sources:
            self.logger.warning(
                "Safety coverage incomplete batch=%s 独立配置缺项按实际检查来源统计=%s "
                "未覆盖或待核实=%d 路口(方案,阶段下标)前10项=%s",
                decision_batch_id.get(), dict(partial_sources), len(unchecked), dict(list(unchecked.items())[:10]),
            )
        return final, reports

    def _prepare(self, road: str, raw_plan: Any, config: dict, configured_roads: set[str] | None = None):
        original = self.check(road, raw_plan, config=config)
        if original.plan is not None and any(original.plan.phase_times) and "invalid_program_id" not in original.issues:
            selected = original.plan.program_id
            program = resolve_output_program_id(road, selected)
            if type(program) is not type(selected) or program != selected:
                plan = signal_plan_to_legacy(original.plan)
                plan[9] = program
                original = self.check(road, plan, config=config)
        # 只有单纯越界才允许沿用旧 phase_check 的确定性边界修正。
        correctable = original.status != "invalid" or all(issue.endswith("_out_of_bounds") for issue in original.issues)
        if not correctable:
            return original, {"check_status": 2, "msg": "Invalid signal plan", "modifications": []}, []
        extra = {"configured_roads": configured_roads} if configured_roads else {}
        checked, report = self.phase_check(
            {road: signal_plan_to_legacy(original.plan)}, config_snapshot=config, **extra)
        result = self.check(road, checked.get(road), config=config)
        phase_report = report[road]
        if phase_report.get("issues"):
            result = PlanSafetyResult(intersection_id=road, status="invalid", plan=result.plan,
                                      issues=phase_report["issues"])
        return result, phase_report, phase_report["modifications"]
