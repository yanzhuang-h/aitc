"""平台调度 1 的时段基准。阶段号只在该路口内解释，输出沿用已登记的 AITC 方案。"""

from datetime import datetime
import re
from zoneinfo import ZoneInfo

from app import paths
from lib import cross_info_functions
from lib.control_functions.global_processors.phase_adapter import phase_bounds
from lib.data_ANS.experience_reader import load_json_cached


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
    roads, issues = {}, {}
    for road, dispatch in schedules.items():
        day = dispatch.get("1") if isinstance(dispatch, dict) else None
        if not isinstance(day, dict) or not day or any(not _CLOCK.fullmatch(t) for t in day):
            issues[road] = {"schedule": "missing schedule 1 or invalid start time"}
            continue
        starts = sorted(day)
        programs = plans.get(road)
        periods = []
        for start, end in zip(starts, starts[1:] + ["24:00"]):
            program = str(day[start]).partition("_")[0]
            try:
                if not isinstance(programs, dict) or program not in programs:
                    raise ValueError(f"missing plan {program}")
                stages, greens = _plan_stages(programs[program])
            except ValueError as error:
                issues.setdefault(road, {})[start] = str(error)
                continue
            periods.append({"start": start, "end": end, "program": program,
                            "stage_numbers": stages, "phase_times": greens})
        roads[road] = periods
    return {"roads": roads, "issues": issues}


def scheduled_period_at(road, programs, timestamp):
    """只返回当前时段、同号且阶段顺序一致的本地方案可用的基准。"""
    if timestamp is None or not programs:
        return None
    try:
        snapshot = load_json_cached(paths.CONTROLLER_TIMETABLE_PATH)
        periods = snapshot["roads"].get(str(road), ())
        if not periods:
            return None
        minute = datetime.fromtimestamp(timestamp, _BEIJING).strftime("%H:%M")
        slot = next((row for row in periods if row["start"] <= minute < row["end"]), None)
        if slot is None or slot["program"] not in programs:
            return None
        program = slot["program"]
        state = programs[program]
        stages = load_json_cached(cross_info_functions.CROSS_INFO_PATH)[str(road)]["phase"]
        directions = [stages[stage] for stage in slot["stage_numbers"]]
        phases, _, _ = phase_bounds(state)
        return slot if directions == phases else None
    except (KeyError, TypeError, ValueError, OSError):
        return None
