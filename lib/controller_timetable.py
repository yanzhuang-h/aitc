"""平台按信号机方案同步的分时段绿时，随 road_info 整份更新。"""

from datetime import datetime, timedelta
import math
import re
from zoneinfo import ZoneInfo

from chinese_calendar import is_workday

from lib.control_functions.global_processors.phase_adapter import (
    MINIMUM_TOTAL_GREEN_SECONDS, complete_phase_cycle, phase_bounds,
)


_BEIJING = ZoneInfo("Asia/Shanghai")
_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def effective_period_bounds(minimums, maximums, static_rules, period_floors=None):
    lows, highs = list(minimums), list(maximums)
    for i, (low, high) in enumerate(zip(minimums, maximums)):
        if low == high == 0:
            continue
        static_low, static_high = (static_rules or {}).get(str(i), (low, high))
        floor = 0 if period_floors is None else period_floors[i]
        lows[i], highs[i] = max(low, static_low, floor), min(high, static_high)
        if lows[i] > highs[i]:
            raise ValueError(f"period minimum exceeds effective maximum for phase {i}")
    return lows, highs


def bounded_reference_greens(greens, minimums, maximums, *, static=None, period=None):
    """按核准的阶段范围和时段总量修正平台基准；秒数始终取整。"""
    period = period or {}
    lows, highs = effective_period_bounds(minimums, maximums, static, period.get("min_phase_times"))
    lows, highs = [math.ceil(low) for low in lows], [math.floor(high) for high in highs]
    if any(low > high for low, high in zip(lows, highs)):
        raise ValueError("phase limits allow no integer green time")
    resolved, cycle = complete_phase_cycle(greens, lows, highs)
    if cycle["unmet_minimum_cycle_seconds"]:
        raise ValueError("phase limits cannot meet the minimum total green")
    return limit_period_total(resolved, lows, period.get("max_total_green"))


def validate_fixed_reference(greens, minimums, maximums):
    resolved, cycle = complete_phase_cycle(greens, minimums, maximums)
    if resolved != greens or cycle["unmet_minimum_cycle_seconds"]:
        raise ValueError("scheduled reference conflicts with effective phase or cycle limits")


def traffic_period_at(period, timestamp):
    """路口自己的时段优先，未标注时沿用通州回放的早晚高峰保护窗口。"""
    if period and period.get("traffic_period"):
        return period["traffic_period"]
    hour = datetime.fromtimestamp(timestamp, _BEIJING).hour
    return "peak" if 7 <= hour < 9 or 17 <= hour < 19 else "off_peak"


def limit_period_total(greens, minimums, maximum_total):
    """按各阶段高出下限的余量分摊，把整轮纯绿时限制在核准总量内。"""
    if maximum_total is None or sum(greens) <= maximum_total:
        return list(greens)
    minimums = [math.ceil(low) for low in minimums]
    greens = [max(low, math.floor(green)) for low, green in zip(minimums, greens)]
    available = maximum_total - sum(minimums)
    if maximum_total < MINIMUM_TOTAL_GREEN_SECONDS or available < 0:
        raise ValueError("period total green limit conflicts with effective minimums")
    if sum(greens) <= maximum_total:
        return greens
    slack = [green - low for green, low in zip(greens, minimums)]
    total_slack = sum(slack)
    shares = [divmod(extra * available, total_slack) for extra in slack]
    result = [low + share for low, (share, _) in zip(minimums, shares)]
    remaining = maximum_total - sum(result)
    for i in sorted(range(len(shares)), key=lambda i: -shares[i][1])[:remaining]:
        result[i] += 1
    return result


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
        band = row.get("traffic_period")
        limit = row.get("max_total_green")
        source = row.get("reference_source")
        if "traffic_period" in row and band not in ("peak", "off_peak"):
            raise ValueError("traffic_period must be peak or off_peak")
        if "max_total_green" in row and (type(limit) is not int or limit < MINIMUM_TOTAL_GREEN_SECONDS):
            raise ValueError("max_total_green must be a positive integer at least as large as the minimum cycle")
        if "reference_source" in row and (source not in ("controller", "verified_history") or greens is None):
            raise ValueError("reference_source requires phase_times and a known source")
        if greens is None and (mode == "reference" or minimums is None and band is None and limit is None):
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
        if limit is not None:
            lows = [max(a, b) for a, b in zip(static_minimums or [0] * phase_count,
                                               minimums or [0] * phase_count)]
            if sum(lows) > limit or (greens is not None and sum(greens) > limit):
                raise ValueError("max_total_green is smaller than the reference or effective minimums")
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


def reference_period_at(config, phase_count, timestamp, program, slot, *, static=None):
    """平台给出纯绿秒数，本地显式固定方案及各时段的安全限制继续生效。"""
    periods = config.get("controller_periods")
    local = controller_period_at(periods, phase_count, timestamp) if periods else None
    if not slot or slot["program"] != program:
        return local
    if local and local.get("mode") == "reference":
        if slot.get("fixed_only") and local["phase_times"] != slot["phase_times"]:
            raise ValueError("local fixed period conflicts with the controller timetable")
        return local
    _, lows, highs = phase_bounds(config)
    greens = bounded_reference_greens(slot["phase_times"], lows, highs, static=static, period=local)
    period = {**(local or {}), "start": slot["start"], "end": slot["end"],
              "phase_times": greens, "reference_source": "controller",
              "controller_program": slot.get("controller_program", slot["program"]), "stage_numbers": slot["stage_numbers"],
              "schedule_id": slot.get("schedule_id", "1")}
    if slot.get("fixed_only"):
        period["mode"] = "reference"
    if local:
        minute = datetime.fromtimestamp(timestamp, _BEIJING).strftime("%H:%M")
        # 本地策略可以跨午夜，平台切换点是当日时间。取当前共同有效的一段。
        if local["start"] <= minute:
            period["start"] = max(period["start"], local["start"])
        if minute < local["end"]:
            period["end"] = min(period["end"], local["end"])
    return period


def controller_period_start(period, timestamp):
    """当前时段的起点，跨午夜的本地时段可以从前一天开始。"""
    local = datetime.fromtimestamp(timestamp, _BEIJING)
    hour, minute = map(int, period["start"].split(":"))
    start = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return (start if start <= local else start - timedelta(days=1)).timestamp()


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
    if not any(starts or spill for starts, spill in days.values()):
        return None
    for offset in (0, 1):
        start_date = local.date() - timedelta(days=offset)
        day = "workday" if is_workday(start_date) else "weekend"
        for start, end, row in days.get(day, ((), ()))[offset]:
            if start <= minute < end:
                return {"day_type": day, **{key: row[key] for key in
                        ("start", "end", "phase_times", "min_phase_times", "mode",
                         "traffic_period", "max_total_green", "reference_source") if key in row}}
    return None
