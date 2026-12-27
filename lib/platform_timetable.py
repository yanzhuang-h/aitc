"""平台路口所选调度的时段基准。阶段号只在该路口内解释，在已接入路口按生效时段补全方案。"""

from datetime import datetime
import re
from zoneinfo import ZoneInfo

from app import paths
from lib import cross_info_functions
from lib.fine_turn_reference import approved_slot, reference_signature, uses_fine_turn
from lib.control_functions.global_processors.phase_adapter import phase_bounds
from lib.data_ANS.experience_reader import load_json_cached
from lib.data_ANS.platform_phase_semantics import (
    StageIdentityError, canonical_cross_config, canonical_programs, verify_alias_stages,
)
from lib.data_ANS.phase_definitions import PHASE_DIRECTION_MAP
from lib.controller_timetable import bounded_reference_greens, controller_period_at, effective_period_bounds, reference_period_at, traffic_period_at
from lib.intersection_strategy import (
    get_platform_scope, permits_leading_zero, program_id_override,
    requires_schedule, selected_schedule_id, uses_platform_phase_timing,
)


_BEIJING = ZoneInfo("Asia/Shanghai")
_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def beijing_time(timestamp):
    """road_state 接受 struct_time，避免按宿主时区再次换算。"""
    return datetime.fromtimestamp(timestamp, _BEIJING).timetuple()


def _number(value, field):
    if type(value) not in (int, str) or not re.fullmatch(r"[0-9]+", str(value)):
        raise ValueError(f"invalid {field}")
    return int(value)


def leading_zero(stages, greens):
    """首段为平台明确配置的整数 0，后续必须全为正秒。数组尾部填充不属于平台阶段链。"""
    return (
        isinstance(stages, list) and 2 <= len(stages) <= 8
        and all(type(s) in (int, str) and re.fullmatch(r"[0-9]+", str(s)) for s in stages)
        and len({str(s).lstrip("0") for s in stages}) == len(stages)
        and isinstance(greens, list) and len(greens) == len(stages)
        and all(type(g) is int for g in greens)
        and greens[0] == 0 and all(g > 0 for g in greens[1:])
    )


def observed_phases_for_withdrawal(road, permit, timestamp):
    """撤帧时只用同批已验许可，避免在仓锁内读盘。证据不全仍检查全部阶段。"""
    phases = permit["phases"]
    slot = permit.get("platform_schedule")
    if not permits_leading_zero(road) or permit["mode"] != "observed_flow" or not isinstance(slot, dict):
        return phases
    checked = permit.get("checked_greens")
    if not isinstance(checked, list) or not checked or checked[0] != 0:
        return phases

    program = permit.get("program")
    stages = slot.get("stage_numbers")
    if (not isinstance(program, str) or not program.isdecimal() or slot.get("program") != program
            or slot.get("controller_program", program) != program or slot.get("fixed_only")
            or slot.get("schedule_id", "1") != selected_schedule_id(road)
            or len(checked) != len(phases) or not leading_zero(stages, checked)
            or not leading_zero(stages, slot.get("phase_times"))):
        return phases

    expiry = permit.get("valid_until")
    start, end = slot.get("start"), slot.get("end")
    if (type(expiry) not in (int, float) or not timestamp < expiry
            or not isinstance(start, str) or not _CLOCK.fullmatch(start)
            or not isinstance(end, str) or not (end == "24:00" or _CLOCK.fullmatch(end))):
        return phases
    minute = datetime.fromtimestamp(timestamp, _BEIJING).strftime("%H:%M")
    return phases[1:] if _active_slot([slot], minute) else phases


def skips_leading_stage(road, program, timestamp):
    """安全门和报文格式化只认可该口当前生效的方案。"""
    if not permits_leading_zero(road):
        return False
    try:
        minute = datetime.fromtimestamp(timestamp, _BEIJING).strftime("%H:%M")
        slot = _active_slot(timetable_periods(road), minute)
        return bool(slot and slot["program"] == str(program)
                    and leading_zero(slot.get("stage_numbers"), slot.get("phase_times")))
    except (KeyError, TypeError, ValueError):
        return False


def _plan_stages(rows, road=None, program=None):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 8:
        raise ValueError("missing or invalid plan stages")
    ordered = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid stage")
        seq = _number(row.get("seqNo"), "seqNo")
        stage = row.get("stageNo")
        _number(stage, "stageNo")
        seconds = _number(row.get("stageTime"), "stageTime")
        ordered.append((seq, str(stage), seconds))
    ordered.sort()
    if [seq for seq, _, _ in ordered] != list(range(1, len(ordered) + 1)):
        raise ValueError("seqNo must start at 1 and be consecutive")
    stages = [stage for _, stage, _ in ordered]
    greens = [seconds for _, _, seconds in ordered]
    if 0 in greens and (not permits_leading_zero(road) or not leading_zero(stages, greens)):
        raise ValueError("zero stageTime")
    return stages, greens


def compile_timetable(plans, schedules):
    """先按所有切换点划界。坏时段留空，前一个方案不会延伸到这里。"""
    if not isinstance(plans, dict) or not isinstance(schedules, dict):
        raise ValueError("controller configuration must contain two road dictionaries")
    roads, issues, chains, counts = {}, {}, {}, {}
    for road, dispatch in schedules.items():
        schedule_id = selected_schedule_id(road)
        counts[road] = len(dispatch) if isinstance(dispatch, dict) else 0
        ambiguous = _ambiguous_schedule(road, counts[road])
        if (requires_schedule(road) and isinstance(dispatch, dict) and dispatch
                and (ambiguous or schedule_id not in dispatch)):
            # 整表不可用时，只有可信的调度集合才足以撤销旧选择。坏表仍按同步失败处理。
            if not _valid_dispatch(dispatch):
                issues[road] = {"schedule": "invalid_schedule_map"}
                continue
            if not ambiguous:
                issues[road] = {"schedule": "selected_schedule_missing"}
                continue
        if ambiguous:
            issues[road] = {"schedule": "ambiguous_schedule"}
            continue
        day = dispatch.get(schedule_id) if isinstance(dispatch, dict) else None
        if not isinstance(day, dict) or not day or any(not _CLOCK.fullmatch(t) for t in day):
            issues[road] = {"schedule": f"missing schedule {schedule_id} or invalid start time"}
            continue
        starts = sorted(day)
        programs = plans.get(road)
        if not isinstance(programs, dict):
            programs = {}
        parsed, errors = {}, {}
        for number, rows in programs.items():
            try:
                parsed[number] = _plan_stages(rows, road, number)
            except ValueError as error:
                errors[number] = str(error)
        chains[road] = {number: stages for number, (stages, _) in parsed.items()}
        periods = []
        for start, end in zip(starts, starts[1:] + ["24:00"]):
            program = str(day[start]).partition("_")[0]
            if program not in parsed:
                issues.setdefault(road, {})[start] = errors.get(program, f"missing plan {program}")
                continue
            stages, greens = parsed[program]
            periods.append({"start": start, "end": end, "program": program,
                            "stage_numbers": stages, "phase_times": greens, "schedule_id": schedule_id})
        roads[road] = periods
    return {"roads": roads, "issues": issues, "stage_chains": chains, "schedule_counts": counts}


def _valid_dispatch(dispatch):
    """只证明调度集合的结构，不选择或借用其他调度的方案。"""
    for key, day in dispatch.items():
        if not isinstance(key, str) or not key.isascii() or not key.isdigit() or not isinstance(day, dict) or not day:
            return False
        for start, value in day.items():
            program = str(value).partition("_")[0]
            if (not isinstance(start, str) or not _CLOCK.fullmatch(start)
                    or not program.isascii() or not program.isdigit()):
                return False
    return True


def _ambiguous_schedule(road, count):
    # 既有口沿用原约定；追加口无显式调度来源时仅接受唯一的调度 1。
    return (requires_schedule(road) and road not in get_platform_scope().schedule_ids
            and (type(count) is not int or count != 1))


def _active_slot(periods, minute):
    return next((row for row in periods if row["start"] <= minute < row["end"]), None)


def _road_periods(snapshot, road):
    roads = snapshot["roads"]
    rows = roads.get(road) if isinstance(roads, dict) else None
    counts = snapshot.get("schedule_counts", {})
    if not isinstance(rows, list) or not isinstance(counts, dict) or _ambiguous_schedule(road, counts.get(road)):
        return ()
    expected = selected_schedule_id(road)
    # 未记录调度号的旧快照只编译了调度 1，仅对既有口兼容。
    legacy = None if requires_schedule(road) else "1"
    return [row for row in rows if isinstance(row, dict) and row.get("schedule_id", legacy) == expected]


def timetable_periods(road):
    try:
        return _road_periods(load_json_cached(paths.CONTROLLER_TIMETABLE_PATH), str(road))
    except (KeyError, TypeError, ValueError, OSError):
        return ()


def observation_patterns(patterns, phases, periods, start, end):
    """补充观测范围内生效的阶段链。实际灯态仍须构成完整周期。"""
    if not periods or not isinstance(phases, dict) or start > end:
        return patterns
    first = datetime.fromtimestamp(start, _BEIJING)
    last = datetime.fromtimestamp(end, _BEIJING)
    try:
        slot = _active_slot(periods, first.strftime("%H:%M"))
        if not slot or first.date() != last.date() or last.strftime("%H:%M") >= slot["end"]:
            return patterns
        stages = slot["stage_numbers"]
        if (not isinstance(stages, list) or not 2 <= len(stages) <= 8
                or len(set(stages)) != len(stages)
                or any(phases.get(s) not in PHASE_DIRECTION_MAP for s in stages)):
            return patterns
        # 先验全链映射。零秒没有对应的绿灯观测，只有正秒阶段构成现场周期。
        if leading_zero(stages, slot.get("phase_times")):
            stages = stages[1:]
            if len(stages) < 2:
                return patterns
    except (KeyError, TypeError):
        return patterns
    if any(stages[i:] + stages[:i] in patterns for i in range(len(stages))):
        return patterns
    return sorted([*patterns, stages], key=len, reverse=True)


def _complete_active_program(road, programs, chains, slot, directions, static_programs, timestamp):
    """只借用同一路口、同一阶段链的边界。未核准可调范围的阶段锁定为平台原值。"""
    program = slot["program"]
    indexes = {str(i) for i in range(len(directions))}
    rules = static_programs.get(program, {})
    if not isinstance(rules, dict) or rules.keys() - indexes:
        raise ValueError("stage count conflicts with the scheduled program limits")
    matching = [key for key, state in programs.items()
                if chains.get(key) == slot["stage_numbers"]
                and [name for name in state["phase"][:8] if name] == directions]
    state = {"phase": directions}
    complete_rules = rules.keys() == indexes
    origin = {} if complete_rules else {"fixed_only": True}
    if matching:
        if len(matching) != 1:
            raise ValueError("ambiguous configured bounds for the same physical stages")
        source = matching[0]
        state = programs[source]
        _, lows, highs = phase_bounds(state)
        source_rules = static_programs.get(source, {})
        if not isinstance(source_rules, dict) or source_rules.keys() - indexes:
            raise ValueError("stage count conflicts with the source program limits")
        lows, highs = effective_period_bounds(lows, highs, source_rules)
        origin["bounds_program"] = source
        # 旧版完整车流下可用这一已登记方案自适应；其可调权限只对原编号有效。
        if not rules and str(program_id_override(road)) == source:
            origin["adaptive_program"] = source
    else:
        if requires_schedule(road) and not complete_rules:
            raise ValueError("missing_platform_bounds")
        lows, highs = zip(*(rules.get(str(i), (green, green))
                            for i, green in enumerate(slot["phase_times"])))

    lows, highs = effective_period_bounds(lows, highs, rules)
    state = {**state, "min_pass_time": lows, "max_pass_time": highs}
    _, lows, highs = phase_bounds(state)
    if not complete_rules and lows != highs:
        periods = state.get("controller_periods")
        local = controller_period_at(periods, len(directions), timestamp) if periods else None
        greens = bounded_reference_greens(slot["phase_times"], lows, highs, period=local)
        state = {**state, "min_pass_time": greens, "max_pass_time": greens}
    return {**programs, program: state}, {**slot, **origin}


def match_timetable_slot(road, programs, timestamp, snapshot, slot, cross, static_programs):
    """按同一份配置匹配物理阶段及边界。供在线解析和离线时段预检共用。"""
    verify_alias_stages(road, slot["program"], slot["stage_numbers"], programs, cross)
    programs = canonical_programs(road, programs)
    cross = canonical_cross_config(road, cross)
    program = slot["program"]
    if requires_schedule(road) and (program not in programs or not uses_fine_turn(road)):
        # 新口需有独立动态资格、当前调度及本方案自身边界，不能继承同链方案的资格。
        slot = {**slot, "fixed_only": True}
    stages, greens = slot["stage_numbers"], slot["phase_times"]
    if (str(_number(program, "program")) != program or not 1 <= len(stages) <= 8
            or len(greens) != len(stages) or any(type(g) is not int or g < 0 for g in greens)):
        raise ValueError("invalid_timetable_slot")
    chains = snapshot.get("stage_chains", {})
    road_chains = chains.get(road, {}) if isinstance(chains, dict) else None
    if not isinstance(road_chains, dict):
        raise ValueError("invalid_stage_chains")
    skipped = 0 in greens
    if skipped and (not permits_leading_zero(road) or not leading_zero(stages, greens)
                    or road_chains.get(program) != stages):
        raise ValueError("zero stageTime")
    try:
        directions = [cross["phase"][stage] for stage in stages]
    except KeyError as error:
        raise ValueError("missing_stage_mapping") from error
    if skipped:
        if any(name not in PHASE_DIRECTION_MAP for name in directions):
            raise ValueError("unknown_stage_mapping")
        if program not in programs:
            # 仅补当期平台原值。即使有同链的其他方案，也不能借它的调节权限。
            rules = (static_programs or {}).get(program, {})
            if not isinstance(rules, dict) or rules.keys() - {str(i) for i in range(len(stages))}:
                raise ValueError("stage count conflicts with the scheduled program limits")
            if requires_schedule(road) and len(rules) != len(stages):
                raise ValueError("missing_platform_bounds")
            state = {"phase": directions, "min_pass_time": greens, "max_pass_time": greens}
            slot = {**slot, "fixed_only": True}
        else:
            state = programs[program]
        programs = {**programs, program: {**state, "_skip_first_stage": True}}
    if program in programs:
        phases, _, _ = phase_bounds(programs[program])
        if phases != directions:
            raise ValueError("direction_conflict")
        return programs, slot
    if not uses_platform_phase_timing(road):
        raise ValueError("missing_program")
    return _complete_active_program(road, programs, road_chains,
                                    slot, directions, static_programs or {}, timestamp)


def resolve_timetable(road, programs, timestamp, static_programs=None, *, audit=None):
    """返回本次有效的路口配置和时段。补全只在该路口、该时段生效。"""
    road = str(road)
    original = programs
    programs = canonical_programs(road, programs)
    if audit is None:
        audit = {}
    audit.update(decision_timestamp=timestamp, schedule_id=selected_schedule_id(road),
                 scope_revision=get_platform_scope().revision)
    if timestamp is None or not programs:
        audit["issue"] = "missing_decision_timestamp" if timestamp is None else "missing_road_info"
        return programs, None
    try:
        snapshot = load_json_cached(paths.CONTROLLER_TIMETABLE_PATH)
        audit["revisions"] = snapshot.get("revisions")
        minute = datetime.fromtimestamp(timestamp, _BEIJING).strftime("%H:%M")
        periods = _road_periods(snapshot, road)
        slot = _active_slot(periods, minute)
        if slot is None:
            issues = snapshot.get("issues", {}).get(road, {})
            audit["issue"] = issues.get("schedule") or ("schedule_gap" if periods else "no_selected_schedule")
            return programs, None
        audit.update(start=slot["start"], end=slot["end"], base_program=slot["program"])
        cross = load_json_cached(cross_info_functions.CROSS_INFO_PATH)[road]
        matched, slot = match_timetable_slot(road, original, timestamp, snapshot, slot, cross, static_programs)
        program = slot["program"]
        audit.update(bounds_program=slot.get("bounds_program", program if program in programs else None),
                     adaptive_program=slot.get("adaptive_program"), fixed_only=bool(slot.get("fixed_only")))
        if program in programs and uses_fine_turn(road):
            state = matched[program]
            static = (static_programs or {}).get(program)
            phases, lows, highs = phase_bounds(state)
            try:
                period = reference_period_at(state, len(phases), timestamp, program, slot, static=static)
            except (ValueError, TypeError, KeyError, NotImplementedError):
                # 保留原时段及方案号，让既有发送校验记录无效参考的具体原因。
                return matched, slot
            if period and period.get("mode") != "reference":
                lows, highs = effective_period_bounds(lows, highs, static, period.get("min_phase_times"))
                signature = reference_signature([road, slot, phases, lows, highs, period,
                                                 cross.get("jtll_ddbh"), cross.get("LaneNo")])
                slot = approved_slot(road, slot, minute, signature, lows, highs, period,
                                     traffic_period_at(period, timestamp))
        return matched, slot
    except StageIdentityError as error:
        # 已知物理阶段冲突不能退回本地默认号，也不能凭齐全车流恢复这套边界。
        audit["issue"] = str(error)
        return {}, None
    except (KeyError, IndexError, TypeError, ValueError, OSError) as error:
        if isinstance(error, OSError):
            audit["issue"] = "timetable_or_cross_unavailable"
        else:
            audit["issue"] = str(error) if isinstance(error, ValueError) else "invalid_timetable_or_cross"
        return programs, None


def schedule_for_program(slot, program):
    """已有自适应方案仅在物理阶段相同时借用时段基准，报文仍携带核准编号。"""
    if slot and slot.get("adaptive_program") == program:
        return {**slot, "controller_program": slot["program"], "program": program, "fixed_only": False}
    return slot


def scheduled_period_at(road, programs, timestamp):
    return resolve_timetable(road, programs, timestamp)[1]
