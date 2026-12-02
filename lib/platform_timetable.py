"""平台调度 1 的时段基准。阶段号只在该路口内解释，输出沿用已登记的 AITC 方案。"""

from datetime import datetime
import re
from zoneinfo import ZoneInfo

from app import paths
from lib import cross_info_functions
from lib.control_functions.global_processors.phase_adapter import phase_bounds
from lib.data_ANS.experience_reader import load_json_cached
from lib.data_ANS.phase_definitions import PHASE_DIRECTION_MAP
from lib.intersection_strategy import program_id_override


_BEIJING = ZoneInfo("Asia/Shanghai")
_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def _number(value, field):
    if type(value) not in (int, str) or not re.fullmatch(r"[0-9]+", str(value)):
        raise ValueError(f"invalid {field}")
    return int(value)


def _plan_stages(rows):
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
        if seconds == 0:
            raise ValueError("zero stageTime")
        ordered.append((seq, str(stage), seconds))
    ordered.sort()
    if [seq for seq, _, _ in ordered] != list(range(1, len(ordered) + 1)):
        raise ValueError("seqNo must start at 1 and be consecutive")
    return [stage for _, stage, _ in ordered], [seconds for _, _, seconds in ordered]


def compile_timetable(plans, schedules):
    """先按所有切换点划界。坏时段留空，前一个方案不会延伸到这里。"""
    if not isinstance(plans, dict) or not isinstance(schedules, dict):
        raise ValueError("controller configuration must contain two road dictionaries")
    roads, issues, chains = {}, {}, {}
    for road, dispatch in schedules.items():
        day = dispatch.get("1") if isinstance(dispatch, dict) else None
        if not isinstance(day, dict) or not day or any(not _CLOCK.fullmatch(t) for t in day):
            issues[road] = {"schedule": "missing schedule 1 or invalid start time"}
            continue
        starts = sorted(day)
        programs = plans.get(road)
        if not isinstance(programs, dict):
            programs = {}
        parsed, errors = {}, {}
        for number, rows in programs.items():
            try:
                parsed[number] = _plan_stages(rows)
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
                            "stage_numbers": stages, "phase_times": greens})
        roads[road] = periods
    return {"roads": roads, "issues": issues, "stage_chains": chains}


def _active_slot(periods, minute):
    return next((row for row in periods if row["start"] <= minute < row["end"]), None)


def timetable_periods(road):
    try:
        roads = load_json_cached(paths.CONTROLLER_TIMETABLE_PATH)["roads"]
        rows = roads.get(str(road)) if isinstance(roads, dict) else None
        return rows if isinstance(rows, list) else ()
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
    except (KeyError, TypeError):
        return patterns
    if any(stages[i:] + stages[:i] in patterns for i in range(len(stages))):
        return patterns
    return sorted([*patterns, stages], key=len, reverse=True)


def scheduled_period_at(road, programs, timestamp):
    """优先同号。异号只借用绿时，平台两方案的阶段号及顺序须逐项相同。"""
    if timestamp is None or not programs:
        return None
    try:
        snapshot = load_json_cached(paths.CONTROLLER_TIMETABLE_PATH)
        periods = snapshot["roads"][str(road)]
        slot = _active_slot(periods, datetime.fromtimestamp(timestamp, _BEIJING).strftime("%H:%M"))
        if slot is None:
            return None
        program = slot["program"]
        if program not in programs:
            program = str(program_id_override(road))
            chain = snapshot["stage_chains"][str(road)][program]
            if program not in programs or chain != slot["stage_numbers"]:
                return None
            slot = {**slot, "controller_program": slot["program"], "program": program}
        state = programs[program]
        stages = load_json_cached(cross_info_functions.CROSS_INFO_PATH)[str(road)]["phase"]
        directions = [stages[stage] for stage in slot["stage_numbers"]]
        phases, _, _ = phase_bounds(state)
        return slot if directions == phases else None
    except (KeyError, TypeError, ValueError, OSError):
        return None
