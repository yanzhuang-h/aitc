"""平台按信号机方案同步的分时段绿时，随 road_info 整份更新。"""

from datetime import datetime, timedelta
import re
from zoneinfo import ZoneInfo

from chinese_calendar import is_workday


_BEIJING = ZoneInfo("Asia/Shanghai")
_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def _day_windows(rows, phase_count):
    if not isinstance(rows, list):
        raise ValueError("controller_periods day must contain a list of periods")
    starts, next_morning = [], []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("controller_periods entry must be an object")
        start, end, greens = row.get("start"), row.get("end"), row.get("phase_times")
        if not isinstance(start, str) or not _CLOCK.fullmatch(start):
            raise ValueError("controller_periods start must be HH:MM")
        if not isinstance(end, str) or not (_CLOCK.fullmatch(end) or end == "24:00"):
            raise ValueError("controller_periods end must be HH:MM or 24:00")
        if (not isinstance(greens, list) or len(greens) != phase_count
                or any(type(green) is not int or green <= 0 for green in greens)):
            raise ValueError("controller_periods requires a positive integer green time per phase")
        if end == "00:00":
            end = "24:00"
        if start == end:
            raise ValueError("controller_periods interval is empty")
        if end < start:
            next_morning.append(("00:00", end, row))
            end = "24:00"
        starts.append((start, end, row))
    return starts, next_morning


def validate_controller_periods(periods, phase_count):
    if not isinstance(periods, dict) or set(periods) - {"workday", "weekend"}:
        raise ValueError("controller_periods must be an object keyed by workday or weekend")
    days = {day: _day_windows(rows, phase_count) for day, rows in periods.items()}
    # 调休或节假日前后，两种日型都可能相邻。跨午夜的延续段也不能有两种解释。
    for starts, _ in days.values():
        for _, next_morning in days.values():
            windows = sorted(starts + next_morning, key=lambda row: row[0])
            if any(left[1] > right[0] for left, right in zip(windows, windows[1:])):
                raise ValueError("controller_periods intervals overlap")
    return days


def controller_period_at(periods, phase_count, timestamp):
    local = datetime.fromtimestamp(timestamp, _BEIJING)
    minute = local.strftime("%H:%M")
    days = validate_controller_periods(periods, phase_count)
    for offset in (0, 1):
        start_date = local.date() - timedelta(days=offset)
        day = "workday" if is_workday(start_date) else "weekend"
        for start, end, row in days.get(day, ((), ()))[offset]:
            if start <= minute < end:
                return {"day_type": day, "start": row["start"], "end": row["end"],
                        "phase_times": row["phase_times"]}
    return None
