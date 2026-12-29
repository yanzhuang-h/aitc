"""总控问句中的显式北京时间。只规范写法，不推断缺失日期，也不选择候选轮次。"""

import re
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

BJ = ZoneInfo("Asia/Shanghai")


def observation_moment(day, clock):
    if day is None and clock is None:
        return None
    if not day or not clock:
        raise ValueError("请同时给出北京时间的日期和时刻")
    if not re.fullmatch(r"[0-9]{2}:[0-9]{2}(?::[0-9]{2})?", clock):
        raise ValueError("北京时间格式 HH:MM 或 HH:MM:SS")
    return datetime.fromisoformat(f"{date.fromisoformat(day)}T{clock}").replace(tzinfo=BJ)


_WIDTH = str.maketrans("０１２３４５６７８９／．－", "0123456789/.-")
_DIGITS = str.maketrans("零〇一二两三四五六七八九", "001223456789")
_NUM = r"(?:[0-9]{1,2}|[零〇一二两三四五六七八九十]{1,3})"
_DAY = re.compile(
    rf"(?<![0-9])([0-9零〇一二三四五六七八九]{{4}})\s*年\s*({_NUM})\s*月\s*({_NUM})\s*[日号]"
)
# 不拆开批次标识或 2026-11-25_flow.txt#L1 等文件定位符。
_NUMERIC_DAY = re.compile(
    r"(?:批次(?:号|\s*ID)?|batch_id)\s*[=:：]?\s*[A-Za-z0-9_-]+"
    r"|(?<![A-Za-z0-9_-])([0-9]{4})([-./])([0-9]{1,2})\2([0-9]{1,2})(?![A-Za-z0-9_-])",
    re.I,
)
_CLOCK = re.compile(
    r"(?:(?P<period>凌晨|早上|早晨|上午|中午|下午|傍晚|晚上|(?<!最)[早晚])\s*"
    r"|(?<![第A-Za-z0-9零〇一二两三四五六七八九十]))"
    rf"(?P<hour>{_NUM})\s*(?:"
    r"[:：](?P<mm>[0-9]{2})(?:[:：](?P<ss>[0-9]{2}))?(?:(?![0-9]|[:：][0-9])|(?=[0-9]{7}号?路口))"
    rf"|(?:点|时(?=\s*{_NUM}\s*分))"
    rf"(?:\s*(?P<mark>整|半|一刻|三刻)(?:\s*(?P<mark_second>{_NUM})\s*秒)?"
    rf"|\s*(?P<minute>{_NUM})(?:\s*分(?!钟)(?:\s*(?P<second>{_NUM})\s*秒)?"
    r"|\s*(?P<ambiguous>分钟|秒)|(?=$|[\s，。！？,!?这那的到至]|开始|发|实际|查询|下发|过车|查)))?"
    r")"
)


def _number(value: str) -> int:
    digits = value.translate(_DIGITS)
    if "十" in digits:
        if not re.fullmatch("[1-9]?十[1-9]?", digits):
            raise ValueError("请核对北京时间的数字写法。")
        tens, ones = digits.split("十")
        return int(tens or "1") * 10 + int(ones or "0")
    return int(digits)


def _day(match: re.Match) -> str:
    year, *_, month, day = match.groups()
    if not year:  # 批次号
        return match[0]
    return f" {date(_number(year), _number(month), _number(day))} "


def _clock(match: re.Match) -> str:
    if match[0] == "一点" and match.start() and not match.string[match.start() - 1].isspace():
        return match[0]  # “详细一点”等程度词
    if match["ambiguous"]:
        raise ValueError("请明确给出北京时间的时、分、秒。")
    hour = _number(match["hour"])
    period = match["period"]
    if period in ("下午", "傍晚", "晚上", "晚", "中午"):
        if hour == 0 or (period == "中午" and hour not in (1, 2, 11, 12, 13, 14)):
            raise ValueError("请核对北京时间的时段与小时。")
        if period in ("晚上", "晚") and hour == 12:
            raise ValueError("请明确午夜对应的日期和时刻。")
        if hour < 12 and not (period == "中午" and hour == 11):
            hour += 12
    elif period and hour > 12:
        raise ValueError("请核对北京时间的时段与小时。")
    elif period == "凌晨" and hour == 12:
        hour = 0
    if match["mark"]:
        minute = {"整": 0, "一刻": 15, "半": 30, "三刻": 45}[match["mark"]]
    else:
        minute = _number(match["mm"] or match["minute"] or "0")
    second = match["ss"] or match["second"] or match["mark_second"]
    stamp = time(hour, minute, _number(second or "0"))
    return f" {stamp.isoformat(timespec='seconds' if second else 'minutes')} "


def normalize_time(text: str, *, allow_restatement=False) -> str:
    """返回带空格分隔的 YYYY-MM-DD、HH:MM[:SS]。无效日期或时刻抛出 ValueError。"""
    text = _NUMERIC_DAY.sub(_day, text.translate(_WIDTH))
    text = _DAY.sub(_day, text)

    def resolve(match):
        nonlocal prior
        stamp = _clock(match)
        # 允许在后一句复述同一中文时刻。新时段、数字钟面及“或/到”仍是独立限定。
        if allow_restatement and prior and not match["period"] and not match["mm"]:
            phrase, value, end = prior
            between = text[end:match.start()]
            if match[0] == phrase and re.search(r"[。！？]", between) and not re.search(r"或|还是|改成|换成", between):
                return value
        prior = None
        if match["period"] and not match["mm"]:
            prior = match[0][len(match["period"]):].strip(), stamp, match.end()
        return stamp

    prior = None
    text = _CLOCK.sub(resolve, text)
    return " ".join(text.split())
