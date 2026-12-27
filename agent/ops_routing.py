"""只读查询的范围解析。只处理用户条件和同会话引用，不执行工具或调用模型。"""

from dataclasses import dataclass, field
from datetime import datetime
import re

from agents.observation_contract import (
    BJ, FIELDS, GENERATED, KINDS, LATEST, LEARNING, PASSAGES, SENT, TOOLS,
)
from agents.tools import DataQueryTools

SEND = "query_round_send"
WHY = "diagnose_round"
WAVE = "query_round_green_wave"
DIAGNOSTICS = TOOLS.keys() | DataQueryTools.ROUND_TOOLS.keys()
ROUND_FIELDS = set(DataQueryTools.ROUND_PARAMS["properties"])
MERGED_FIELDS = ROUND_FIELDS | {key for _, fields, _ in TOOLS.values() for key in fields}


@dataclass(slots=True)
class QueryTurn:
    """宿主独享本次查证的定位信息，生命周期到本轮会话提交为止。"""

    trace_id: str = ""
    scope_ref: str | None = None
    route: dict = field(default_factory=dict)
    tool: str | None = None
    tool_call_id: str | None = None
    arguments: dict = field(default_factory=dict)
    resume: dict | None = None
    confirmed: dict | None = None
    approved_until: float | None = None
    cutoff: dict | None = None
    pending_plan: dict | None = None
    remaining_plan: dict | None = None
    # 由会话宿主在认领后绑定。只在当前请求内核对，不接受工具、模型或 HTTP 输入。
    approval_ref: str | None = None
    review_receipt: tuple | None = None


def linked_send_batch(data):
    """可展示的发送行未必足以证明唯一批次。同轮和跨轮共用这个判断。"""
    scan = data.get("files_checked", {}).get("send", {})
    if data.get("status") != "sent" or scan.get("state") != "matched":
        return None
    ids = {row.get("batch_id") for row in data.get("sent", [])}
    return ids.pop() if len(ids) == 1 else None


def report_kinds(text):
    kinds = {k for k in KINDS if re.search(r"\b" + k + r"\b", text, re.I | re.ASCII)}
    labels = (("车流", "flow"), ("过车", "flow"), ("灯态", "extend"), ("排队", "queue"), ("心跳", "heartbeat"))
    return kinds | {k for word, k in labels if word in text}


_CLOCK = r"(?<![0-9])(\d{2}:\d{2}(?::\d{2})?)(?![0-9])"


# 只接受完整的全档表达。去掉时间和已支持的查询用语后若仍有范围限定，必须补问。
_ARCHIVE = re.compile(r"全部路口|所有路口|全路口|全量路口|(?:整个|全量|全部|全)归档")
_MINUTE_PROMPT = "过车查询仅支持连续一分钟，请明确起始时刻。"
_DURATION = re.compile(
    r"(\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千万半几]+)\s*(?:个\s*)?"
    r"(分钟半?|分半?|小时|秒|刻钟?|minutes?|mins?|seconds?|secs?|hours?|hrs?)(?![a-z])", re.I,
)


def _unsupported_passage_window(text, name):
    # 过车工具只查起点后一分钟。先排除钟点本身，再核对持续时间。
    if name != PASSAGES and not (name is None and re.search("过车|车流|flow", text, re.I)):
        return False
    for value, unit in _DURATION.findall(re.sub(_CLOCK, " ", text.lower())):
        if value in {"1", "一"} and unit in {"分", "分钟", "min", "mins", "minute", "minutes"}:
            continue
        if value in {"60", "六十"} and unit in {"秒", "sec", "secs", "second", "seconds"}:
            continue
        return True
    return False


_REVIEW = re.compile(r"(?:review_id|复核(?:任务(?:编号|号|ID)?|编号|号|ID))\s*[=:：]?\s*([A-Za-z0-9_.\\/-]+)", re.I)


def _fields(body, text, name, route, *, planning=False):
    """会话与无状态入口共用参数核对。多个路口不能退化成未指定路口的全量查询。"""
    fields = {}
    # 归档文件日期和数字型批次号不一定是查询日期和路口号。
    locator = re.compile(
        r"(\d{4}-\d{2}-\d{2}_flow\.txt#L\d+)|(?:FLOW|接收标识)\s*[=:：]?\s*([0-9a-f]{32})(?![0-9a-f])",
        re.I,
    )
    locators = {m[1] or m[2] for m in locator.finditer(text)}
    scope = locator.sub(" ", text)
    if name == LEARNING or _REVIEW.search(scope):
        for match in _REVIEW.finditer(scope):
            if (re.search(r"(?:不(?:要|用)?|排除|去掉|除去|除了|别)\s*(?:查|看|选)?\s*$", scope[:match.start()])
                    or re.match(r"\s*(?:以外|除外|之外|[或、和与]\s*[A-Za-z0-9])", scope[match.end():])):
                return {}, "请直接指定一个要查询的复核任务编号。"
        reviews = set(_REVIEW.findall(scope))
        if len(reviews) > 1 or any(".." in v or not re.fullmatch(FIELDS["review_id"]["pattern"], v) for v in reviews):
            return {}, "请提供一个有效的复核任务编号。"
        if reviews:
            fields["review_id"] = reviews.pop()
            scope = _REVIEW.sub(" ", scope)
    if len(locators) > 1:
        return {}, "请只指定一条 FLOW 接收标识或文件行号。"
    if locators:
        fields["observation_id"] = locators.pop()
    batch_pattern = r"(?:batch_id|批次(?:\s*[Ii][Dd]|号)?)\s*[=:：]?\s*([A-Za-z0-9_-]+)"
    batch_suffix = r"(?<![A-Za-z0-9_-])((?=[A-Za-z0-9_-]*\d)[A-Za-z][A-Za-z0-9_-]{0,127})\s*(?:批次|那轮|这轮)"
    batches = set(re.findall(batch_pattern, scope))
    batches.update(re.findall(batch_suffix, scope))
    if len(batches) > 1:
        return {}, "请指定一个批次 ID。"
    if batches:
        fields["batch_id"] = batches.pop()
        scope = re.sub(batch_suffix, " ", re.sub(batch_pattern, " ", scope))
    for key, pattern in (
        ("cross_id", r"(?<![a-zA-Z0-9_-])([0-9]{6,16})(?![a-zA-Z0-9_-])"
         if planning else r"(?<![0-9])([0-9]{7})(?![0-9])"),
        ("date", r"(?<![0-9])(\d{4}-\d{2}-\d{2})(?![0-9])"),
    ):
        matches = set(re.findall(pattern, scope))
        if len(matches) > 1:
            return {}, "请指定一个路口和一个查询日期。"
        if matches:
            fields[key] = matches.pop()
    dates = re.findall(r"(?:(\d{4})\s*年\s*)?(?:(\d{1,2})\s*月\s*)?(\d{1,2})\s*日", text)
    if dates:
        now = datetime.now(BJ)
        for year, month, day in dates:
            date = datetime(int(year or now.year), int(month or now.month), int(day)).date().isoformat()
            if fields.setdefault("date", date) != date:
                return {}, "请指定一个查询日期。"
    clocks = list(dict.fromkeys(re.findall(_CLOCK, scope)))
    if len(clocks) > 1:
        # 仅明确的一分钟区间能直接交给分钟过车工具，不能对两个候选时刻取第一个。
        if len(clocks) == 2 and name == PASSAGES and re.search(_CLOCK + r"\s*(?:到|至|~|～)\s*" + _CLOCK, scope):
            left, right = (datetime.fromisoformat("2000-01-01T" + t) for t in clocks)
            # 同一问题只给一个日期，23:59 到 00:00 的右端属于次日。
            if (right - left).total_seconds() not in (60, 60 - 86400):
                return {}, _MINUTE_PROMPT
        else:
            if (name in DataQueryTools.ROUND_TOOLS and {"cross_id", "date"} == fields.keys()
                    and not body.keys() & MERGED_FIELDS):
                route.update(time_tool=name, time_choices=clocks[:12], date=fields["date"])
            return fields, "请指定一个查询时间，避免混用不同轮次。"
    if clocks:
        fields["time"] = clocks[0]
    if "最后一分钟" in text and fields.setdefault("time", "23:59") != "23:59":
        return {}, "请指定一个查询时间。"
    if name in (None, LATEST):
        kinds = report_kinds(text)
        if len(kinds) > 1:
            return {}, "请指定一种报文类型，或不指定类型查询最近一条上报。"
        if kinds and (name == LATEST or body.get("kind") is not None):
            fields["kind"] = kinds.pop()
    supplied = {k: v for k, v in body.items() if k in MERGED_FIELDS and v is not None}
    if any(str(supplied[k]) != str(fields[k]) for k in supplied.keys() & fields.keys()):
        return {}, "问题文字与查询参数不一致，请核对路口、日期、时间、批次及报文类型。"
    fields.update(supplied)
    if name in (SENT, LATEST) and "batch_id" in fields:
        return fields, "最近记录不支持按批次筛选，请提供该批次的北京时间，或取消批次条件。"
    if name == GENERATED and fields.keys() & {"date", "time", "batch_id"}:
        return fields, "当前结果仓只支持最新生成方案。要核对历史发布结果，请给出具体轮次并查询该轮配时依据。"
    return fields, None


def verified_round(previous, choice_index=None):
    """仅从已确认的轮次取定位条件。学习日记录里的查询参数不能自行建立关联。"""
    if previous.get("round_anchor"):
        return previous["round_anchor"]
    anchor = {k: previous.get(k) for k in ("cross_id", "date", "time", "batch_id")}
    if choice_index:
        # 已由 _choose_round 唯一选定。沿用原分钟和选中批次，决策与发送可在不同秒。
        item = previous["alternatives"][choice_index - 1]
        anchor["batch_id"] = item.get("batch_id") if isinstance(item, dict) else item
    elif previous.get("tool") not in (SEND, SENT, WHY, WAVE):
        return None
    elif previous.get("send_time"):
        anchor["time"] = previous["send_time"]
    # 会话入库时已剔除歧义、解析失败及缺证记录中未核实的批次。
    return anchor if all(anchor.values()) else None


def missing_fields(name, args, *, provided=()):
    if name in TOOLS:
        if args.get("cross_id") is not None and not re.fullmatch(FIELDS["cross_id"]["pattern"], str(args["cross_id"])):
            raise ValueError("请提供数字路口编号")
        required = TOOLS[name][2]
        if name == LEARNING and args.get("all_roads") and args.get("batch_id"):
            return "查询批次需要明确指定单个路口。"
        if name in (PASSAGES, LEARNING) and not args.get("all_roads"):
            required = ("cross_id", *required)
        if name in (LATEST, SENT) and (args.get("date") or args.get("time")):
            required = (*required, "date", "time")
    else:
        required = DataQueryTools.ROUND_PARAMS["required"]
    labels = {"cross_id": "路口编号", "date": "北京时间日期", "time": "时刻",
              "observation_id": "FLOW 接收标识或文件行号", "batch_id": "批次 ID"}
    missing = [labels[k] for k in required if k not in provided and not args.get(k)]
    if missing:
        return "请补充" + "、".join(missing) + ("，以定位目标批次。" if name in DataQueryTools.ROUND_TOOLS else "。")


def tool_arguments(name, args, *, fixed_time=False):
    fields = TOOLS[name][1] if name in TOOLS else ROUND_FIELDS
    params = {k: v for k, v in args.items() if k in fields}
    # 已确认的分钟窗口必须保留，不能用同批的发送秒数改写过滤条件。
    if name == SEND and not fixed_time and args.get("send_time"):
        params["time"] = args["send_time"]
    return params


def validate_request(body, known):
    """先校验协议字段，原始异常不得带入响应、调用日志或模型上下文。"""
    if known is not None and known not in DIAGNOSTICS:
        raise ValueError("仅支持只读诊断工具")
    if set(body) - MERGED_FIELDS - {"request_text", "case_id", "intent", "question"}:
        raise ValueError("诊断请求包含不支持的字段")
    text = body.get("request_text", "")
    if not isinstance(text, str) or len(text) > 4096:
        raise ValueError("请提供 4096 字以内的问题")
    case = body.get("case_id")
    if case is not None and (not isinstance(case, str) or not re.fullmatch(r"[\w-]{1,64}", case)):
        raise ValueError("案例编号无效")
    for key in MERGED_FIELDS - {"platform_greens", "all_roads"}:
        if body.get(key) is not None and not isinstance(body[key], str):
            raise ValueError("查询条件应为字符串，请核对路口、日期、时刻和标识。")
    if "all_roads" in body and type(body["all_roads"]) is not bool:
        raise ValueError("all_roads 应为布尔值")
    for key in ("date", "archive_end"):
        value = body.get(key)
        if value is not None:
            try:
                if datetime.fromisoformat(value).date().isoformat() != value:
                    raise ValueError
            except ValueError:
                raise ValueError("请提供有效日期 YYYY-MM-DD") from None
    if body.get("time") is not None and not re.fullmatch(FIELDS["time"]["pattern"], body["time"]):
        raise ValueError("请提供有效北京时间 HH:MM 或 HH:MM:SS")
    if body.get("kind") is not None and body["kind"] not in KINDS:
        raise ValueError("不支持的报文类型")
    if body.get("platform_greens") is not None:
        greens = body["platform_greens"]
        if not isinstance(greens, list) or not 1 <= len(greens) <= 10 or any(type(x) is not int or x < 0 for x in greens):
            raise ValueError("请按阶段顺序提供平台秒数")
    for key in ("cross_id", "batch_id"):
        if body.get(key) is not None and not re.fullmatch(FIELDS[key]["pattern"], body[key]):
            raise ValueError("请核对路口编号或批次 ID。")
    review = body.get("review_id")
    if review is not None and not re.fullmatch(FIELDS["review_id"]["pattern"], review):
        raise ValueError("请核对复核任务编号。")
    obs = body.get("observation_id")
    if obs is not None and not re.fullmatch(FIELDS["observation_id"]["pattern"], obs):
        raise ValueError("请核对 FLOW 标识或文件行号。")
