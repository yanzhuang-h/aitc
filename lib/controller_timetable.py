"""平台按信号机方案同步的分时段绿时，随 road_info 整份更新。"""

from datetime import datetime, timedelta
import re
from zoneinfo import ZoneInfo

from chinese_calendar import is_workday

from lib.control_functions.global_processors.phase_adapter import complete_phase_cycle


_BEIJING = ZoneInfo("Asia/Shanghai")
_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def effective_period_bounds(minimums, maximums, static_rules, period_floors=None):
    lows, highs = list(minimums), list(maximums)
    for i, (low, high) in enumerate(zip(minimums, maximums)):
        static_low, static_high = (static_rules or {}).get(str(i), (low, high))
        floor = 0 if period_floors is None else period_floors[i]
        lows[i], highs[i] = max(low, static_low, floor), min(high, static_high)
        if lows[i] > highs[i]:
            raise ValueError(f"period minimum exceeds effective maximum for phase {i}")
    return lows, highs


def validate_fixed_reference(greens, minimums, maximums):
    resolved, cycle = complete_phase_cycle(greens, minimums, maximums)
    if resolved != greens or cycle["unmet_minimum_cycle_seconds"]:
        raise ValueError("scheduled reference conflicts with effective phase or cycle limits")


def _day_windows(rows, phase_count, maximums, static_minimums):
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
        minimums = row.get("min_phase_times")
        if ("phase_times" in row and greens is None) or ("min_phase_times" in row and minimums is None):
            raise ValueError("phase_times and min_phase_times must be arrays when supplied")
        mode = row.get("mode", "adaptive")
        if mode not in ("adaptive", "reference"):
            raise ValueError("controller_periods mode must be adaptive or reference")
        if greens is None and (minimums is None or mode == "reference"):
            raise ValueError("a reference period requires phase_times")
        if greens is not None and (not isinstance(greens, list) or len(greens) != phase_count
                                   or any(type(green) is not int or green <= 0 for green in greens)):
            raise ValueError("controller_periods requires a positive integer green time per phase")
        if minimums is not None:
            if (not isinstance(minimums, list) or len(minimums) != phase_count
                    or any(type(low) is not int or low < 0 for low in minimums)):
                raise ValueError("min_phase_times requires a nonnegative integer per phase")
            if maximums is not None and any(low > high for low, high in zip(minimums, maximums)):
                raise ValueError("min_phase_times exceeds the configured phase maximum")
            if greens is not None and any(low > green for low, green in zip(minimums, greens)):
                raise ValueError("min_phase_times exceeds the reference green")
        if mode == "reference" and maximums is not None:
            validate_fixed_reference(greens, static_minimums or [0] * phase_count, maximums)
        if end == "00:00":
            end = "24:00"
        if start == end:
            raise ValueError("controller_periods interval is empty")
        if end < start:
            next_morning.append(("00:00", end, row))
            end = "24:00"
        starts.append((start, end, row))
    return starts, next_morning


def validate_controller_periods(periods, phase_count, maximums=None, minimums=None):
    if not isinstance(periods, dict) or set(periods) - {"workday", "weekend"}:
        raise ValueError("controller_periods must be an object keyed by workday or weekend")
    days = {day: _day_windows(rows, phase_count, maximums, minimums) for day, rows in periods.items()}
    # 调休或节假日前后，两种日型都可能相邻。跨午夜的延续段也不能有两种解释。
    for starts, _ in days.values():
        for _, next_morning in days.values():
            windows = sorted(starts + next_morning, key=lambda row: row[0])
            if any(left[1] > right[0] for left, right in zip(windows, windows[1:])):
                raise ValueError("controller_periods intervals overlap")
    return days


def controller_period_end(period, timestamp):
    """本次命中时段的结束时刻，断线跨天后不能复用昨天同名时段的批次。"""
    local = datetime.fromtimestamp(timestamp, _BEIJING)
    end = period["end"]
    hour, minute = map(int, end.split(":"))
    deadline = local.replace(hour=hour % 24, minute=minute, second=0, microsecond=0)
    if deadline <= local:
        deadline += timedelta(days=1)
    return deadline.timestamp()


def controller_period_at(periods, phase_count, timestamp):
    local = datetime.fromtimestamp(timestamp, _BEIJING)
    minute = local.strftime("%H:%M")
    days = validate_controller_periods(periods, phase_count)
    for offset in (0, 1):
        start_date = local.date() - timedelta(days=offset)
        day = "workday" if is_workday(start_date) else "weekend"
        for start, end, row in days.get(day, ((), ()))[offset]:
            if start <= minute < end:
                return {"day_type": day, **{key: row[key] for key in
                        ("start", "end", "phase_times", "min_phase_times", "mode") if key in row}}
    return None
