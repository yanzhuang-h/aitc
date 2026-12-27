import logging
from Lambdas import intersection_list
import copy
import json
import math
import os
import tempfile
import threading
import time
from pathlib import Path
# -*- coding: utf-8 -*-

from app.paths import PLATFORM_ONLY, INTERSECTION_RESULT_CONFIG_PATH as INTERSECTION_CONFIG_PATH
from lib.control_functions.global_processors.phase_adapter import phase_bounds
from lib.control_functions.global_processors.phase_demand import phase_service_baseline
from lib.platform_timetable import beijing_time, skips_leading_stage, resolve_timetable, schedule_for_program
from lib.road_state import get_forced_state
from lib.floating_value import current_floating_rule, floating_changes_greens
from lib.controller_timetable import (
    reference_period_at,
    controller_period_at, effective_period_bounds, limit_period_total, traffic_period_at,
    validate_controller_periods, validate_fixed_reference,
)
from lib.cross_info_functions import CROSS_INFO_PATH
from lib.data_ANS.experience_reader import load_json_cached
from lib.data_ANS.platform_phase_semantics import canonical_program, canonical_programs
from lib.fine_turn_reference import uses_fine_turn
from lib.intersection_strategy import get_platform_scope, requires_schedule, uses_platform_phase_timing
from lib.platform_flow_coverage import sensor_layout_digest
from safety.coverage import bounds_check
_config_lock = threading.RLock()
LOGGER = logging.getLogger(__name__)


def validate_intersection_result_config(data):
    if not isinstance(data, dict) or not data:
        raise ValueError("intersection result config must be a non-empty object")

    normalized = {}
    for raw_intersection_id, raw_plans in data.items():
        intersection_id = str(raw_intersection_id)
        if not intersection_id.isdigit():
            raise ValueError(f"invalid intersection ID: {intersection_id}")
        if not isinstance(raw_plans, dict) or not raw_plans:
            raise ValueError(
                f"intersection {intersection_id} must contain at least one plan"
            )

        plans = {}
        for raw_plan_id, raw_phases in raw_plans.items():
            plan_id = str(raw_plan_id)
            if not plan_id.isdigit():
                raise ValueError(
                    f"invalid plan ID {plan_id} for intersection {intersection_id}"
                )
            if not isinstance(raw_phases, dict) or not raw_phases:
                raise ValueError(
                    f"plan {plan_id} for intersection {intersection_id} "
                    "must contain at least one phase"
                )

            phases = {}
            for raw_phase_id, raw_range in raw_phases.items():
                phase_id = str(raw_phase_id)
                if not phase_id.isdigit() or not 0 <= int(phase_id) <= 8:
                    raise ValueError(
                        f"invalid phase ID {phase_id} for intersection "
                        f"{intersection_id}, plan {plan_id}"
                    )
                if not isinstance(raw_range, list) or len(raw_range) != 2:
                    raise ValueError(
                        f"phase {phase_id} range for intersection {intersection_id}, "
                        f"plan {plan_id} must be [min, max]"
                    )

                min_value, max_value = raw_range
                for value in (min_value, max_value):
                    if (
                        isinstance(value, bool)
                        or not isinstance(value, (int, float))
                        or not math.isfinite(value)
                    ):
                        raise ValueError(
                            f"phase {phase_id} range for intersection "
                            f"{intersection_id}, plan {plan_id} must be numeric"
                        )
                if min_value > max_value:
                    raise ValueError(
                        f"phase {phase_id} range for intersection {intersection_id}, "
                        f"plan {plan_id} has min greater than max"
                    )
                phases[phase_id] = [min_value, max_value]
            plans[plan_id] = phases
        normalized[intersection_id] = plans

    return normalized


def load_intersection_result_config(path=INTERSECTION_CONFIG_PATH):
    with open(path, "r", encoding="utf-8-sig") as config_file:
        value = json.load(config_file)
        if PLATFORM_ONLY and value == {} and path == INTERSECTION_CONFIG_PATH:
            # 仅允许纯平台空实例引导。登记预检拒绝缺少独立边界的路口，更新仍走原校验。
            return {}
        return validate_intersection_result_config(value)


def get_intersection_result_config():
    with _config_lock:
        return intersection_result_config


def replace_intersection_result_config(data, path=INTERSECTION_CONFIG_PATH):
    from app.config_store import transaction
    with transaction("local.bounds"):
        return _replace_intersection_result_config(data, path)


def _replace_intersection_result_config(data, path):
    global intersection_result_config

    normalized = validate_intersection_result_config(data)
    target_dir = os.path.dirname(os.path.abspath(path))
    os.makedirs(target_dir, exist_ok=True)

    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=target_dir,
            delete=False,
        ) as temp_file:
            temp_path = temp_file.name
            json.dump(normalized, temp_file, ensure_ascii=False, indent=2)
            temp_file.write("\n")
            temp_file.flush()
            os.fsync(temp_file.fileno())
            os.chmod(temp_file.name, 0o644)
        os.replace(temp_path, path)
    finally:
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)

    with _config_lock:
        intersection_result_config = normalized
    return normalized


intersection_result_config = load_intersection_result_config()

_road_info_lock = threading.Lock()
_ROAD_INFO_CACHE = {"signature": None, "data": {}}


def _load_road_info_config(*, raw=False):
    from app.paths import ROAD_INFO_PATH

    path = Path(ROAD_INFO_PATH)
    key = "raw" if raw else "data"
    with _road_info_lock:
        if _ROAD_INFO_CACHE.get("path") != path:
            _ROAD_INFO_CACHE.update(path=path, signature=None, data={}, raw={}, error=None, rejected_signature=None)
        signature = None
        try:
            stat = path.stat()
            signature = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
            if signature == _ROAD_INFO_CACHE.get("rejected_signature"):
                return _ROAD_INFO_CACHE[key]
            if signature != _ROAD_INFO_CACHE["signature"]:
                data = json.loads(path.read_text(encoding="utf-8-sig"))
                if not isinstance(data, dict):
                    raise ValueError("road_info must be a JSON object")
                # 同一快照保留原标签用于发送前阶段身份校验，归一副本只供容量及规则计算。
                original = data
                data = {road: canonical_programs(road, programs) for road, programs in original.items()}
                for programs in data.values():
                    if not isinstance(programs, dict):
                        raise ValueError("road programs must be a JSON object")
                    for state in programs.values():
                        if not isinstance(state, dict):
                            raise ValueError("road program must be a JSON object")
                        if "controller_periods" in state:
                            phases, lows, highs = phase_bounds(state)
                            validate_controller_periods(state["controller_periods"], len(phases), highs, lows)
                _ROAD_INFO_CACHE.update(signature=signature, data=data, raw=original, rejected_signature=None)
            _ROAD_INFO_CACHE["error"] = None
        except (KeyError, TypeError, ValueError, OSError) as error:
            if isinstance(error, (KeyError, TypeError, ValueError)):
                _ROAD_INFO_CACHE["rejected_signature"] = signature
            if str(error) != _ROAD_INFO_CACHE.get("error"):
                LOGGER.warning("road_info_unavailable path=%s error=%s", path, error)
                _ROAD_INFO_CACHE["error"] = str(error)
        return _ROAD_INFO_CACHE[key]


def _road_info_plan_rules(inter_id, plan_id, *, road_info=None):
    """用 road_info 的 min/max 兜底生成安全规则（Nacos 配置优先）。"""
    if road_info is None:
        road_info = _load_road_info_config()
    states = road_info.get(str(inter_id))
    if not isinstance(states, dict):
        return None
    state = states.get(str(plan_id))
    if not isinstance(state, dict):
        return None
    state = canonical_program(str(inter_id), state)
    if uses_platform_phase_timing(inter_id):
        _, minimums, maximums = phase_bounds(state)
        return {str(i): [low, high] for i, (low, high) in enumerate(zip(minimums, maximums))}

    phases = state.get("phase") or []
    minimums = state.get("min_pass_time") or []
    maximums = state.get("max_pass_time") or []
    rules = {}
    for index, phase in enumerate(phases[:9]):
        if not phase:
            continue
        low = int(minimums[index]) if index < len(minimums) else 0
        high = int(maximums[index]) if index < len(maximums) else 0
        if high < low:
            high = low
        rules[str(index)] = [low, high]
    return rules or None


def _period_phase_rules(states, plan_id, rules, timestamp):
    """按选中的方案、时段和阶段顺序，合并放行下限与已有安全边界。"""
    state = states.get(str(plan_id)) if isinstance(states, dict) else None
    periods = state.get("controller_periods") if isinstance(state, dict) else None
    if not periods:
        return None
    if not isinstance(periods, dict):
        raise ValueError("invalid controller periods")
    if not any(isinstance(row, dict) and ("min_phase_times" in row or "max_total_green" in row or row.get("mode") == "reference")
               for rows in periods.values() if isinstance(rows, list) for row in rows):
        return None
    phases, lows, highs = phase_bounds(state)
    period = controller_period_at(periods, len(phases), timestamp)
    if not period or not ("min_phase_times" in period or "max_total_green" in period or period.get("mode") == "reference"):
        return None
    lows, highs = effective_period_bounds(lows, highs, rules, period.get("min_phase_times"))
    if "max_total_green" in period and sum(math.ceil(low) for low in lows) > period["max_total_green"]:
        raise ValueError("period total green limit conflicts with current minimums")
    if period.get("mode") == "reference":
        validate_fixed_reference(period["phase_times"], lows, highs)
        lows = highs = period["phase_times"]
    effective = {str(i): [low, high] for i, (low, high) in enumerate(zip(lows, highs))}
    return effective, period, len(phases)


_conflict_cache = (None, frozenset(), frozenset())


def _conflicting_detectors(cross_info):
    """相邻路口也能抢占本口设备。每份只读配置快照统一检查一次，不在每帧全表扫描。"""
    global _conflict_cache
    from Lambdas import aibi_to_xinkongji, location_to_intersection_lambda
    from lib.platform_registration import platform_detectors

    with _config_lock:
        dynamic = get_platform_scope().dynamic_ids
        if _conflict_cache[0] is not cross_info or _conflict_cache[2] != dynamic:
            roads = {road for road in intersection_list if uses_platform_phase_timing(road)}
            prior, issues = platform_detectors(roads, cross_info, location_to_intersection_lambda, aibi_to_xinkongji)
            if dynamic:
                protected = {**location_to_intersection_lambda, **prior}
                _, conflicts = platform_detectors(dynamic, cross_info, protected, aibi_to_xinkongji)
                issues.update(conflicts)
            _conflict_cache = (cross_info, frozenset(r for r, issue in issues.items()
                                                     if issue == "detector_conflict"), dynamic)
        return _conflict_cache[1]


class PhaseServiceExpired(ValueError):
    """本批微调过期；同批原方案仍须独立验证。"""


def verify_floating_frame(road, plan, permission, now, *, bounds=None):
    """复核人工规则本身；同一方案号不能证明同一时段的人工授权。"""
    program = permission["program"]
    latest = current_floating_rule(road, program, now)
    expected = permission.get("floating_rule")
    if expected is not None:
        if expected != latest:
            raise ValueError("floating_value_changed")
        return
    if latest is None or not any(latest["offsets"]):
        return
    greens = [s["duration"] for s in plan["phase"]]
    if permission["mode"] == "phase_service" and permission.get("baseline_mode") == "observed_flow":
        # 原计算先对基准施加人工浮动，基准没有变化才恢复观测微调。
        greens = permission["baseline_greens"]
    if bounds is None:
        states, _ = resolve_timetable(road, _load_road_info_config(raw=True).get(road, {}), now,
                                      get_intersection_result_config().get(road, {}))
        _, lows, highs = phase_bounds(states[program])
    else:
        lows, highs = bounds
    if floating_changes_greens(greens, latest["offsets"], lows, highs):
        raise ValueError("floating_value_changed")


def verify_flow_frame(road, plan, permission, now, *, states=None, static=None):
    """核对实际报文、当前有效时段和本批的进口观测依据。失败仅拦截该路口。"""
    if not permission or permission["mode"] == "withheld":
        raise ValueError("no_current_flow_permission")
    if not isinstance(plan, dict) or not isinstance(plan.get("phase"), list):
        raise ValueError("invalid_flow_frame")
    program = permission["program"]
    if str(plan.get("id")) != road or str(plan.get("programID")) != program:
        raise ValueError("flow_dispatch_program_changed")
    static_programs = {program: static} if static is not None else {}
    if states is None:
        states = _load_road_info_config(raw=True).get(road, {})
        static_programs = get_intersection_result_config().get(road, {})
        static = static_programs.get(program)
    states, schedule = resolve_timetable(road, states, now, static_programs)
    state = states.get(program, {})
    schedule = schedule_for_program(schedule, program)
    if schedule != permission.get("platform_schedule"):
        raise ValueError("controller_schedule_changed")
    # 旧许可没有人工字段也必须重查，期间可能刚出现新的生效规则。
    selected, rule = get_forced_state(road, program, {road: states}, current_time=beijing_time(now))
    manual = selected if (rule or {}).get("forced") else None
    if manual != permission.get("manual_program") or (manual is not None and manual != program):
        raise ValueError("manual_program_changed")
    if requires_schedule(road):
        if permission["mode"] not in ("reference", "configured") and (
            not schedule or program != schedule["program"] or schedule.get("fixed_only")
            or not uses_fine_turn(road)
        ):
            raise ValueError("unapproved_adaptive_program")
        if not schedule or program != schedule["program"]:
            if manual != program or permission.get("period", {}).get("mode") != "reference":
                raise ValueError("no_independent_fixed_reference")
    phases, lows, highs = phase_bounds(state)
    greens = [s["duration"] for s in plan["phase"]]
    if any(type(green) not in (int, float) or not math.isfinite(green) for green in greens):
        raise ValueError("invalid_flow_green")
    if phases != permission["phases"] or len(greens) != len(phases):
        raise ValueError("flow_dispatch_phases_changed")
    verify_floating_frame(road, plan, permission, now, bounds=(lows, highs))
    if permission["mode"] in ("observed_flow", "phase_service", "configured"):
        if permission["mode"] == "phase_service":
            period = reference_period_at(state, len(phases), now, program, schedule, static=static)
            if period != permission["period"] or traffic_period_at(period, now) != permission["traffic_period"]:
                raise ValueError("phase_service_period_changed")
        try:
            cross_info = load_json_cached(CROSS_INFO_PATH)
            live_layout = cross_info.get(road, {})
        except (OSError, ValueError, TypeError) as error:
            raise ValueError("flow_sensor_layout_unavailable") from error
        if road in _conflicting_detectors(cross_info):
            raise ValueError("flow_detector_conflict")
        if sensor_layout_digest(live_layout) != permission["flow_layout_sha256"]:
            raise ValueError("flow_sensor_layout_changed")
        if greens != permission["checked_greens"]:
            raise ValueError("formatted_greens_differ_from_checked_plan")
        expiry = permission["valid_until"]
        if expiry is not None and now >= expiry:
            if permission["mode"] == "phase_service":
                raise PhaseServiceExpired("phase_service_expired")
            if permission["mode"] == "configured":
                raise PhaseServiceExpired("configured_timing_expired")
            raise ValueError("flow_observations_expired")
        timed = _period_phase_rules(states, program, static, now)
        if timed and (permission["mode"] == "configured"
                      or permission.get("adjustment_basis") == "partial_reference"):
            # 人工浮动值或部分缺测下的阶段微调已偏离控制器时段表，但平台边界与总绿上限仍然生效。
            lows, highs = effective_period_bounds(lows, highs, static)
            bounds = zip(lows, highs)
            limit = timed[1].get("max_total_green")
            if limit is not None and sum(greens) > limit:
                raise ValueError("flow_total_green_exceeds_period_limit")
        elif timed:
            limit = timed[1].get("max_total_green")
            if limit is not None and sum(greens) > limit:
                raise ValueError("flow_total_green_exceeds_period_limit")
            bounds = [timed[0][str(i)] for i in range(len(phases))]
        else:
            lows, highs = effective_period_bounds(lows, highs, static)
            bounds = zip(lows, highs)
        if any(not low <= green <= high for green, (low, high) in zip(greens, bounds)):
            raise ValueError("flow_greens_outside_current_bounds")
        return
    if permission["mode"] != "reference":
        raise ValueError("unknown_flow_permission")
    if now >= permission["valid_until"]:
        raise ValueError("controller_reference_expired")
    period = reference_period_at(state, len(phases), now, program, schedule, static=static)
    if period != permission["period"]:
        raise ValueError("controller_reference_changed")
    lows, highs = effective_period_bounds(lows, highs, static, period.get("min_phase_times"))
    validate_fixed_reference(period["phase_times"], lows, highs)
    if greens != period["phase_times"]:
        raise ValueError("formatted_greens_differ_from_controller_reference")


def select_flow_frame(road, plan, permission, now, *, states=None, static=None):
    """复核实际报文。仅微调过期时尝试同批、同方案、仍有效的原配时。"""
    try:
        verify_flow_frame(road, plan, permission, now, states=states, static=static)
        return plan, permission
    except PhaseServiceExpired:
        greens = permission["baseline_greens"]
        base = phase_service_baseline(permission)
        stages = [{**stage, "duration": green} for stage, green in zip(plan["phase"], greens)]
        baseline = {**plan, "phase": stages}
        verify_flow_frame(road, baseline, base, now, states=states, static=static)
        return baseline, base


class PeriodDispatchGuard:
    """逐帧复核，已过期的路口批次在本次决策的整个生命周期内失效。"""

    def __init__(self, flow_permission=None):
        self._rejected = {}
        self._flow_permission = flow_permission

    def allows(self, payload, batch_id=None, *, checked_at=None):
        return self.select_frame(payload, batch_id, checked_at=checked_at) is payload

    def select_frame(self, payload, batch_id=None, *, checked_at=None):
        from app.config_store import read_lock
        with read_lock():
            return self._select_frame(payload, batch_id, checked_at=checked_at)

    def _select_frame(self, payload, batch_id=None, *, checked_at=None):
        try:
            plan = payload["additional"]["tlLogic"]
            road, program = str(plan["id"]), str(plan["programID"])
            stages = plan.get("phase") or []
            if not isinstance(stages, list) or any(not isinstance(stage, dict) for stage in stages):
                return None
        except (KeyError, TypeError):
            return None
        checked_flow = self._flow_permission is not None and uses_platform_phase_timing(road)
        if requires_schedule(road) and not checked_flow:
            return None
        if not stages and program == "0" and not checked_flow:
            return payload
        identity = batch_id or payload.get("AITC_PLAN_SHA256")
        if identity is None:
            identity = (program, tuple(stage.get("duration") for stage in stages))
        if self._rejected.get(road) == identity:
            return None
        try:
            now = time.time() if checked_at is None else checked_at
            if checked_flow:
                permission = self._flow_permission(road, batch_id)
                selected, _ = select_flow_frame(road, plan, permission, now)
                # 校验配置期间也可能发布或撤销批次，最后一次读取决定此帧是否准入发送。
                if self._flow_permission(road, batch_id) is not permission:
                    raise ValueError("flow_batch_withdrawn")
                if selected is not plan:
                    return {**payload, "additional": {**payload["additional"], "tlLogic": selected}}
                return payload
            road_info = _load_road_info_config()
            if uses_platform_phase_timing(road) and program not in road_info.get(road, {}):
                raise ValueError("no verified road program configuration")
            static = get_intersection_result_config().get(road, {}).get(program)
            timed = _period_phase_rules(road_info.get(road), program, static, now)
            if timed:
                rules, _, count = timed
                limit = timed[1].get("max_total_green")
                if limit is not None and sum(stage["duration"] for stage in stages) > limit:
                    raise ValueError("flow_total_green_exceeds_period_limit")
                if len(stages) != count or any(not rules[str(i)][0] <= stage["duration"] <= rules[str(i)][1]
                                               for i, stage in enumerate(stages)):
                    raise ValueError("stages violate the active controller period")
        except (KeyError, TypeError, ValueError, NotImplementedError) as error:
            self._rejected[road] = identity
            LOGGER.warning("period_dispatch_rejected road=%s program=%s batch=%s reason=%s",
                           road, program, batch_id, error)
            return None
        return payload


def phase_check(current_result, *, config_snapshot=None, checked_at=None, configured_roads=()):
    """
    适配平铺字典格式的数据校验
    输入格式: { "路口ID": [相位1, 相位2, ..., 相位9, 方案号] }
    """
    report = {}
    if checked_at is None:
        checked_at = time.time()
    if config_snapshot is None:
        config_snapshot = get_intersection_result_config()

    road_info = _load_road_info_config()
    for inter_id, phase_list in current_result.items():
        # 初始化当前路口的报告状态
        res = {
            "check_status": 0, 
            "msg": "OK",
            "modifications": []
        }

        # 1. 先提取方案号（数组第10位，即索引9）
        # 使用 int() 转换是为了防止 0.0 这种浮点数导致 Key 匹配失败
        try:
            plan_id = str(int(phase_list[9]))
        except (IndexError, ValueError):
            res["check_status"] = 2
            res["msg"] = "Invalid plan ID format"
            report[inter_id] = res
            continue

        # 2. 空方案直接判无效，交给安全门走时刻表兜底，避免下发全零相位
        if not any(value != 0 for value in phase_list[:8]):
            res["check_status"] = 2
            res["msg"] = "Empty phase plan"
            report[inter_id] = res
            continue

        # 3. 优先用 Nacos 配置；缺失时用 road_info 的 min/max 兜底
        plan_rules = None
        if inter_id in config_snapshot:
            plan_rules = config_snapshot[inter_id].get(plan_id)
        platform = uses_platform_phase_timing(inter_id)
        states = road_info.get(str(inter_id), {})
        skipped = skips_leading_stage(str(inter_id), plan_id, checked_at)
        synthesized = platform and plan_id not in states
        if synthesized or (platform and skipped):
            states, slot = resolve_timetable(inter_id, states, checked_at, config_snapshot.get(inter_id))
            if skipped and (not slot or slot["program"] != plan_id or not states[plan_id].get("_skip_first_stage")):
                res.update(check_status=2, msg="Skipped stage no longer matches active program",
                           issues=["invalid_platform_program_config"])
                report[inter_id] = res
                continue
        try:
            road_rules = _road_info_plan_rules(inter_id, plan_id, road_info={str(inter_id): states}) if platform or not plan_rules else None
        except (KeyError, TypeError, ValueError):
            if not platform:
                raise
            road_rules = None
        if platform:
            phase_count = len(road_rules or ())
            if not phase_count:
                res.update(check_status=2, msg="Missing or invalid platform program",
                           issues=["invalid_platform_program_config"])
            elif (skipped and phase_list[0] != 0) or not all(phase_list[int(skipped):phase_count]) or any(phase_list[phase_count:8]):
                res.update(check_status=2, msg="Phase count differs from platform program",
                           issues=["platform_phase_count_mismatch"])
            if res["check_status"] == 2:
                report[inter_id] = res
                continue

        static_rules = plan_rules or {}
        if not plan_rules:
            plan_rules = road_rules
            if plan_rules:
                res["msg"] = "OK (road_info fallback)"
        elif platform:
            # 未单独配置的阶段沿用平台规则，Nacos 边界仍优先。
            plan_rules = {**road_rules, **plan_rules}

        try:
            # 运维浮动值已授权的方案按平台边界检查，不再被控制器时段表钉死。
            timed = None if str(inter_id) in configured_roads else _period_phase_rules(
                states, plan_id, plan_rules, checked_at)
            if timed is not None:
                plan_rules, res["controller_period"], phase_count = timed
                if not all(phase_list[int(skipped):phase_count]) or any(phase_list[phase_count:8]):
                    raise ValueError("period requires a matching phase layout")
        except (TypeError, ValueError, KeyError, NotImplementedError) as error:
            res.update(check_status=2, msg=str(error), issues=["invalid_period_phase_bounds"])
            report[inter_id] = res
            continue

        if not plan_rules:
            if inter_id not in config_snapshot:
                res["check_status"] = 1
                res["msg"] = "Intersection missing in config"
            else:
                res["check_status"] = 2
                res["msg"] = f"Plan {plan_id} not found for this intersection"
            plan_rules = {}

        # 只记录本次真正比较过的边界。保留原下标，首段跳过与结尾补零都不算漏查。
        checked, missing, from_road, zero_minimum = [], [], [], []
        for i in range(int(skipped), 9):
            val = phase_list[i]
            if val == 0:
                break
            phase_key = str(i)
            if phase_key not in plan_rules:
                missing.append(i)
                continue

            min_val, max_val = plan_rules[phase_key]
            checked.append(i)
            if timed is None and phase_key not in static_rules:
                from_road.append(i)
            if min_val == 0:
                zero_minimum.append(i)
            if val < min_val:
                phase_list[i] = min_val
                res["modifications"].append(f"Phase {i}: {val} -> {min_val}")
            elif val > max_val:
                phase_list[i] = max_val
                res["modifications"].append(f"Phase {i}: {val} -> {max_val}")
        combined = "controller_period" if timed is not None else None
        if synthesized and from_road:
            # 平台临时补全的边界可能锁定为时段原值，不声称已在 road_info 登记。
            combined, from_road = "platform_timetable", []
        res["bounds_check"] = bounds_check(checked, missing, from_road, zero_minimum, combined=combined)
        if platform:
            LOGGER.info(
                "phase_bounds cross_id=%s plan_id=%s source=%s bounds=%s",
                inter_id, plan_id, res["bounds_check"]["source"],
                {str(i): copy.deepcopy(plan_rules[str(i)]) for i in range(9) if str(i) in plan_rules},
            )

        if timed is not None and "max_total_green" in res["controller_period"]:
            greens = phase_list[:phase_count]
            lows = [plan_rules[str(i)][0] for i in range(phase_count)]
            if skipped:
                lows[0] = 0
            bounded = limit_period_total(greens, lows, res["controller_period"]["max_total_green"])
            if bounded != greens:
                res["modifications"].append(f"Period total green: {sum(greens)} -> {sum(bounded)}")
                phase_list[:phase_count] = bounded
        report[inter_id] = res

    # 返回修改后的数据字典和详细报告
    return current_result, report

phase_check_report={
    intersection_id:{
        ## check_status:
        ## -1 : invalid/error
        ##  0 : checked/valid
        ##  1 : unchecked：
        
        ## phase_no:
        ## -1 : invalid/error
        ##  0 : valid
        
        ## phase_len:
        ## -1 : invalid/error
        ## 0 : valid
        
        ## phase_duration:
        ## -1 : invalid/error
        ## 0 : valid
        ## 1 : adjusted
        
        "intersection_id": intersection_id,
        "check_status": 0,
        "phase_no": 0,
        "phase_len": 0,
        "phase_duration": 0,
    }for intersection_id in intersection_list
}.copy()

def phase_adjust(current_result,report):
  
    return current_result
