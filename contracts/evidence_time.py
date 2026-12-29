"""只读取证的时刻解析和发送提示。日志与查询截止点分别沿用各自的时间格式。"""

from datetime import date, datetime, timedelta, timezone
import re
from zoneinfo import ZoneInfo

BJ = ZoneInfo("Asia/Shanghai")
SEND_EVIDENCE_NOTE = "平台接收和信号机执行未核实，请核对平台回执和信号机阶段回读。"


def parse_time(value):
    """数值是 Unix 秒，带偏移的文本保留原时区，无偏移按北京时间解释。"""
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc)
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=BJ)


def local_stamp(value):
    """统一到北京时间。无法定位的记录保留为未知。"""
    try:
        return parse_time(value).astimezone(BJ)
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def observation_moment(day, clock):
    if day is None and clock is None:
        return None
    if not day or not clock:
        raise ValueError("请同时给出北京时间的日期和时刻")
    if not re.fullmatch(r"[0-9]{2}:[0-9]{2}(?::[0-9]{2})?", clock):
        raise ValueError("北京时间格式 HH:MM 或 HH:MM:SS")
    return datetime.fromisoformat(f"{date.fromisoformat(day)}T{clock}").replace(tzinfo=BJ)


def archive_window_end(day, archive_end):
    """只校验跨度，默认包括次日迟到记录。包内可查范围由数据源核对。"""
    last = date.fromisoformat(archive_end) if archive_end else day + timedelta(days=1)
    if not 0 <= (last - day).days <= 31:
        raise ValueError("归档截止日期须在查询日起 31 天内")
    return last
