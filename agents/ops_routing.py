"""只读查询的范围解析。只处理用户条件和同会话引用，不执行工具或调用模型。"""

from dataclasses import dataclass, field
from datetime import date, datetime
import re

from .observation_queries import (
    BJ, FIELDS, GENERATED, KINDS, LATEST, LEARNING, MEMBER, PASSAGES, SENT, TOOLS, archive_limit,
)
from .ops_memory import pending_fields, resume_fields
from .ops_time import normalize_time
from .tools import DataQueryTools

SEND = "query_round_send"
WHY = "diagnose_round"
WAVE = "query_round_green_wave"
DIAGNOSTICS = TOOLS.keys() | DataQueryTools.ROUND_TOOLS.keys()
ROUND_FIELDS = set(DataQueryTools.ROUND_PARAMS["properties"])
MERGED_FIELDS = ROUND_FIELDS | {key for _, fields, _ in TOOLS.values() for key in fields}


@dataclass(frozen=True, slots=True)
class QueryPlan:
    text: str
    tool: str | None
    args: dict
    prompt: str | None = None
    resume_tools: tuple[str, ...] = ()


@dataclass(slots=True)
class QueryTurn:
    """宿主独享本次查证的定位信息，生命周期到本轮会话提交为止。"""

    trace_id: str = ""
    route: dict = field(default_factory=dict)
    tool: str | None = None
    arguments: dict = field(default_factory=dict)
    resume: dict | None = None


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
_QUERY_WORDS = re.compile(
    r"\d{4}-\d\d-\d\d|\d\d:\d\d(?::\d\d)?|最后一分钟|(?:这|那)?一分钟|"
    r"过了多少辆车|过车(?:记录|数|明细|多少)?|车流量?|FLOW|有哪些|多少辆?|"
    r"请|帮我|麻烦|统计|合计|一共|总共|查询|查看|查|看|一下|的|到|至|[~～\s，,。?？]", re.I
)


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


def _archive_scope(text, explicit, road):
    # “某口的全量过车”仍是单口。“某口和所有路口”则是冲突，不能任取一个。
    mentions_archive = bool(_ARCHIVE.search(text))
    if not (mentions_archive or ("全量" in text and not road) or explicit):
        return False, None
    residual = _QUERY_WORDS.sub("", _ARCHIVE.sub("", text).replace("全量", ""))
    if residual and not (explicit or mentions_archive):
        return False, None
    if residual or explicit is False:
        return False, "请确认是查询指定路口还是整个归档。"
    return True, None


_REVIEW = re.compile(r"(?:review_id|复核(?:任务(?:编号|号|ID)?|编号|号|ID))\s*[=:：]?\s*([A-Za-z0-9_.\\/-]+)", re.I)
_LEARNING = re.compile(r"经验池|学习证据|经验(?:表)?(?:版本|采用|是否|有无)|在线学习", re.I)
_RANK = re.compile(r"第\s*([0-9一二两三四五六七八九十]+)\s*(?:轮|批次?|条)")
_ROUND_REFERENCE = re.compile(r"(?:同一?|这|该|那|当)(?:批|轮)|这次|那次|刚才")
_DAY_REFERENCE = re.compile(r"那天|当天|这天|同一天|该日")
DAILY_LEARNING = re.compile(r"补训|日更|顺序重建|table_updated|completed_already_applied|入池|来源日|经验(?:池|表)?(?:是否|有没有|为什么|为何)?(?:还?[没未])?(?:更新|发布)", re.I)


def _batch_learning(text):
    return "经验" in text and (_ROUND_REFERENCE.search(text) or _RANK.search(text)) and not DAILY_LEARNING.search(text)


def _learning_scope(text, explicit):
    # 不把“某区域哪些路口”降为全量。只在请求明确覆盖全部且没有其他范围词时授权全量。
    text = _REVIEW.sub("", text).replace("哪些路口", "全部路口")
    text = re.sub(r"需要|是否|按日期|按时间|待|检查|需|结果|情况|报告|失败|为什么|没有|成功|了|[=：:]|true|false", "", text, flags=re.I)
    return _archive_scope(_LEARNING.sub("", DAILY_LEARNING.sub("", text)), explicit, None)


def _fields(body, text, name, route):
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
        ("cross_id", r"(?<![0-9])([0-9]{7})(?![0-9])"),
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
            if (right - left).total_seconds() != 60:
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


# 保留分隔词后的动词供意图识别；“最后一次”和“最后一分钟”属于时间条件。
ORDERED_NEXT = (
    r"(?:然后|接着|随后|接下来|(?:再|最后|之后)(?=\s*(?:(?:帮我|帮忙|请)\s*)?"
    r"(?:查|看|核|确|追|问|分析|解释|对比|对照|比较|说|换|排除|给|验证|判断|检查|了解|把|找|调取|获取)))"
)
ORDERED = re.compile(r"先(?P<first>.+?)" + ORDERED_NEXT, re.S)
_SCOPE_SWITCH = re.compile(
    r"(?:换[到成为]?|另外?|别的|其他|其它|不同|隔壁|相邻|[上下]游|(?<!一)[上下前后])"
    r"\s*的?[一几]?[个处条]?(?:路口|口|交叉口|批|轮|日期|天|时段|时间|时刻|周期)"
    r"|(?:[零〇一二两三四五六七八九十半几\d]+)\s*(?:分钟|小时|天|秒|个?周期)(?:以|之)?[前后]"
    r"|[零〇一二两三四五六七八九十0-9]+\s*秒\s*(?:那轮|这轮|的记录|那批|这批)"
    r"|(?:不是|并非|不要|别用|不用)\s*(?:本|同|该|这|那|当|此)一?个?(?:批|轮|口|路口|时段)"
    r"|排除|除去|除外|以外|之外|除了?.{1,12}外"
    r"|(?:不(?:用|要)?|别)(?:查|看|用|选|含|包括|算)(?:本|同|该|这|那|当|此)一?个?(?:批|轮|口|路口|时段)"
)


def _switches_round(text, batch):
    """同句后问和跨消息追问共用。未明确标成批次的 B2 也不能默认为首问的 B1。"""
    ids = re.findall(r"(?<![A-Za-z0-9_-])([A-Za-z][A-Za-z0-9_-]*\d[A-Za-z0-9_-]*)(?![A-Za-z0-9_-])", text)
    return bool(_SCOPE_SWITCH.search(text)) or any(value != batch for value in ids)


def _ordered_scope(body, text, name, args):
    """首问锚定整次查询。后问可重述同一条件，不能反过来给首问添加筛选条件。"""
    ordered = ORDERED.search(text)
    if not ordered:
        return None
    first, prompt = _fields(body, text[:ordered.end("first")], name, {})
    follow = text[ordered.end():]
    if prompt or first != args or _switches_round(follow, first.get("batch_id")) or _RANK.search(follow):
        return "连续查证仅支持同一路口、同一批次。请在首问明确查询条件，不同范围请分开查询。"


def diagnostic_intent(text):
    if re.fullmatch(r"\s*\d{7}\s*", text):
        return LATEST
    # 连续查证可能包含多个明确动词，不能用首个命中的关键词截断问题。
    if ORDERED.search(text) and "只查发送" not in text:
        return None
    if (DAILY_LEARNING.search(text) or _LEARNING.search(text) or _batch_learning(text)) and "只查发送" not in text:
        if (re.search(r"\d{1,2}[:：]\d{2}|[点时]整", text)
                and not DAILY_LEARNING.search(text) and "学习证据" not in text):
            return WHY
        return LEARNING
    if re.search("计入|参与|算进|纳入", text) and re.search("flow|过车|报文", text, re.I):
        return MEMBER
    # 查当批输入和查某分钟全部过车需要不同证据。只查发送时不要追加原因调查。
    latest = re.search("最近|最后一次|最新|上一次", text)
    text = re.sub(r"(?:不问|不用|无需|不要)(?:解释|分析)?(?:原因|依据|为什么)", "", text)
    if "只查发送" in text:
        return SENT if latest else SEND
    if re.search("绿波.{0,6}(?:建议|对照|保留|采用|启用|相位差|周期|偏移)|(?:采用|启用|用了|没用|保留).{0,5}绿波", text):
        return WAVE
    if re.search("这轮|那轮|当批|该轮", text) and re.search("看到|输入|用了哪些", text):
        return WHY
    if re.search("为什么|为何|依据|原因|成因|解释|为啥|用了经验|经验.{0,5}命中|命中.{0,5}经验|经验.{0,4}参与"
                 "|怎么做的判断|配时是怎么算", text):
        return WHY
    sent = re.search("实际发|下发|发送|发了", text)
    generated = re.search("生成|结果仓|发布|决策结果", text)
    if sent and generated:
        return WHY  # 对照发布与发送必须定位同批，不能直接比较两个独立的“最新”。
    if latest:
        if sent:
            return SENT
        if generated:
            return GENERATED
        if re.search("上报|报文|来报", text):
            return LATEST
    if re.search("过车数|过了多少辆车|过车多少", text) or (
        re.search("过车|flow", text, re.I) and re.search("分钟|记录|有哪些", text)
    ):
        return PASSAGES
    if re.search("发了什么|发了啥|发了几秒|发送结果|实际发|下发了什么|发过去的配时", text):
        return SEND
    if "绿波" in text:
        return WAVE


def requests_change(text):
    """帮助用户识别只读范围。真正的执行边界由只读工具注册表保证。"""
    return bool(re.search(
        r"^(?:请|帮我|麻烦|直接|现在|把|给|\s|[0-9]{7}|路口)*(?:修改|更改|调整|删除|停用|启用|开启|关闭|重启|立即下发|下发方案|设置|改成|改为)"
        r"|(?:执行|启动|进行|立即|开始|帮我|重新|触发)\s*(?:补训|顺序重建|重建经验池|发布经验|更新经验)"
        r"|(?:把|将).{0,60}(?:改为|改成|调到|调整为|增加到|减少到)",
        text,
    ))


_REFERENCE = re.compile(
    r"这么|这样|这次|这轮|该轮|那轮|那次|这条|该条|那条|这批|该批|那批|"
    r"刚才|上一条|这个路口|该路口|这个口|同一|它|^为什么[？? ]*$"
)


_ORDINALS = ("一", "二", "三", "四", "五", "六", "七", "八", "九", "十", "十一", "十二")


def _resume(previous, text, args, name, all_roads, body, route):
    """只有在等补充条件时才把单独的路口号当作回答。新问题单独查证。"""
    pending = previous.get("pending")
    if pending and (name in (None, pending["tool"]) or re.fullmatch(r"\d{7}", text)):
        supplied = args.keys() & {"cross_id", "date", "time", "batch_id", "observation_id", "kind", "archive_end", "review_id"}
        if (supplied or all_roads) and not any(k in pending and pending[k] != args[k] for k in supplied):
            for key, value in pending.items():
                if key not in ("tool", "all_roads"):
                    args.setdefault(key, value)
            time_only = re.fullmatch(r"(?:\d{4}-\d\d-\d\d|\d\d:\d\d(?::\d\d)?|[\s，。])+", text)
            return pending["tool"], all_roads or bool(pending.get("all_roads") and time_only
                                                       and "cross_id" not in args)
    if not previous.get("alternatives"):
        return name, all_roads
    return _choose_round(previous, text, args, name, body, route), all_roads


def _choose_round(previous, text, args, name, body, route):
    # 序号按上次展示的顺序解析。先确定原批次，再交给原工具重查，不能按新日志的行序重新编号。
    listed = [c if isinstance(c, dict) else {"batch_id": c} for c in previous["alternatives"]]
    short = re.fullmatch(r"(?:请|就|查|看|选|第|\s)*([A-Za-z0-9_-]{1,128}?)(?:\s*那轮)?[。？?]?", text)
    if short and any(short[1] == c.get("batch_id") for c in listed) and (not name or re.fullmatch(r"\d{7}", text)):
        if args.get("batch_id", short[1]) != short[1]:
            raise ValueError("请只选择一个候选批次。")
        if "cross_id" not in body:
            args.pop("cross_id", None)
        args["batch_id"] = short[1]
        name = previous["tool"]
    if name and name not in DataQueryTools.ROUND_TOOLS and not (
        name == LEARNING and not DAILY_LEARNING.search(text) and (previous["tool"] == LEARNING or _batch_learning(text))
    ):
        return name

    ranks = _RANK.findall(text)
    clock, batch = args.get("time"), args.get("batch_id")
    # “为什么给了 53 秒”说的是绿灯时长，只有明确指代轮次或单独回答时才按秒定位。
    second = re.search(r"(?<!\d)(\d{1,2})\s*秒\s*(?:那轮|这轮|的记录|那批)", text)
    if not second:
        second = re.fullmatch(r"(?:请|就|查|看|选|\s)*(\d{1,2})\s*秒[。？?]?", text)
    if not ranks and not second and {"cross_id", "date", "time"} <= args.keys():
        return name  # 条件齐全的新问题不受上轮候选限制。
    if not (ranks or second or batch or clock):
        return name
    if (len(ranks) > 1 or (second and len(re.findall(r"\d\s*秒", text)) > 1)
            or re.search(r"(?:不|别|排除|去掉)[^，。？,?]{0,8}(?:第|\d+\s*秒)", text)):
        raise ValueError("请直接选择一个候选序号、时刻或批次。")
    if any(k in args and args[k] != previous.get(k) for k in ("date", "cross_id")):
        if ranks or second or batch:
            raise ValueError("所选轮次与上轮路口或日期不一致，请核对查询条件。")
        return name

    matches = []
    for i, item in enumerate(listed, 1):
        at = item.get("time", "")
        if ranks and ranks[0] not in (str(i), _ORDINALS[i - 1]):
            continue
        if second and (len(at) != 8 or not at.endswith(f":{int(second[1]):02d}")):
            continue
        if (clock and not at.startswith(clock)) or (batch and batch != item.get("batch_id")):
            continue
        matches.append((i, item))
    if len(matches) != 1:
        raise ValueError("请核对候选序号、时刻和批次，选择同一条记录。")
    index, selected = matches[0]
    if not selected.get("batch_id") and sum(c.get("time") == selected.get("time") for c in listed) > 1:
        raise ValueError("该秒有多轮记录且缺批次 ID，请补充批次记录。")
    if (name or previous["tool"]) == LEARNING:
        if not selected.get("batch_id"):
            raise ValueError("该轮没有批次 ID，请补充批次记录再查经验。")
        args["batch_id"] = selected["batch_id"]
        args.pop("time", None)  # 时刻只用于选定候选，学习工具按日期和批次查证。
    else:
        args.update(selected)
    # 决策秒和发送秒常有间隔。按决策选批次后切到查发送，复用原分钟的同批关联规则。
    if (name == SEND and previous["tool"] in (WHY, WAVE) and selected.get("batch_id")
            and not clock and previous.get("time")):
        args["time"] = previous["time"]
    route["choice_index"] = index
    return name or previous["tool"]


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


def _follow_up(previous, text, args, name, route):
    """明确切换范围时绝不继承上一批的标识。"""
    if not name and not {"cross_id", "date", "time"} <= args.keys() and (ordered := ORDERED.search(text)):
        # 复用同轮定位，不给“最近一次”、学习来源日或其他独立问题加过滤条件。
        if (_ROUND_REFERENCE.search(text[:ordered.end("first")])
                and diagnostic_intent(ordered["first"]) in DataQueryTools.ROUND_TOOLS):
            anchor = verified_round(previous)
            if (not anchor or _switches_round(text, anchor["batch_id"])
                    or any(anchor.get(k) != v for k, v in args.items())):
                return "请明确指定同一路口和配时轮次，再分步查证。"
            args.update(anchor)
        return
    road = previous.get("cross_id")
    if not road or not name or args.get("cross_id", road) != road:
        return
    choices = previous.get("alternatives") or []
    batch = args.get("batch_id")
    same_batch = name == LEARNING and _batch_learning(text)
    same_day = name in (LATEST, GENERATED, SENT) and _DAY_REFERENCE.search(text)
    if not (_REFERENCE.search(text) or same_batch or same_day or route.get("choice_index")
            or (choices and (batch or args.get("time") or name in DataQueryTools.ROUND_TOOLS))):
        return
    args.setdefault("cross_id", road)
    if "date" in args and args["date"] != previous.get("date"):
        return
    if name in (LATEST, GENERATED, SENT):
        if same_day and previous.get("date") and previous.get("tool") != LEARNING:
            args.setdefault("date", previous["date"])
        return
    anchor = previous.get("round_anchor")
    if not choices and (same_batch or name in DataQueryTools.ROUND_TOOLS):
        if _switches_round(text, batch or (anchor or previous).get("batch_id")):
            return "请明确给出要改查的路口、日期和时刻，或明确指定批次。"
        if (anchor and batch in (None, anchor["batch_id"])
                and args.get("time", anchor["time"]) == anchor["time"]):
            args.update(date=anchor["date"], batch_id=anchor["batch_id"])
            if not same_batch:
                args["time"] = anchor["time"]
            return
    if same_batch:
        if choices and not batch:
            route["await_batch"] = LEARNING
            return "上一轮有多个候选，请选择一个序号、具体时刻或批次 ID 再查经验。"
        if route.get("choice_index") and previous.get("date"):
            args.setdefault("date", previous["date"])
            return
        # 会话只记录已定位的发送或决策批次。学习来源日和复核任务不能充当配时批次。
        if previous.get("tool") != LEARNING:
            if (previous.get("tool") in (SEND, SENT, WHY, WAVE) and previous.get("batch_id")
                    and previous.get("date") and batch in (None, previous["batch_id"])):
                args.update(date=previous["date"], batch_id=previous["batch_id"])
            return
        if previous.get("source") != "decision" or batch not in (None, previous.get("batch_id")):
            return
    if name == LEARNING and (choices or previous.get("batch_id")) and DAILY_LEARNING.search(text):
        return
    if (name == LEARNING) != (previous.get("tool") == LEARNING):
        return  # 学习来源日与配时日不能相互继承。
    if previous.get("date"):
        args.setdefault("date", previous["date"])
    if args.get("time", previous.get("time")) != previous.get("time"):
        return
    if name == LEARNING:
        if previous.get("tool") == LEARNING and not (previous.get("review_id") and args.get("review_id")
                and previous["review_id"] != args["review_id"]):
            for key in ("batch_id", "review_id"):
                if previous.get(key):
                    args.setdefault(key, previous[key])
        return
    if batch and previous.get("batch_id") and batch != previous["batch_id"] and not choices:
        return
    if name == MEMBER:
        for key in ("observation_id", "batch_id"):
            if previous.get(key) and not (key == "observation_id" and "#L" in previous[key]):
                args.setdefault(key, previous[key])
        return
    if name not in DataQueryTools.ROUND_TOOLS:
        return
    if choices:
        if not batch:
            route["await_batch"] = name
            return "上一轮有多个候选，请选择一个序号、具体时刻或批次 ID。"
    elif not previous.get("batch_id") or previous.get("tool") not in (SEND, SENT, WHY, WAVE):
        if not {"date", "time"}.issubset(args):
            return "上一轮未能唯一关联决策批次，请提供日期和具体时刻，或补充批次记录。"
        return
    else:
        args.setdefault("batch_id", previous["batch_id"])
    if previous.get("time"):
        stamp = previous.get("send_time") if name == SEND else None
        args.setdefault("time", stamp or previous["time"])


def missing_fields(name, args):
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
    missing = [labels[k] for k in required if not args.get(k)]
    if missing:
        return "请补充" + "、".join(missing) + ("，以定位目标批次。" if name in DataQueryTools.ROUND_TOOLS else "。")


def tool_arguments(name, args):
    fields = TOOLS[name][1] if name in TOOLS else ROUND_FIELDS
    params = {k: v for k, v in args.items() if k in fields}
    if name == SEND and args.get("send_time"):
        params["time"] = args["send_time"]
    return params


def _unresolved_reference(text, name, args):
    if re.search(r"(?:别|不(?:要|用|查)?|排除|去掉|除去)\s*(?:查|看|选|路口|批次|\s)*[A-Za-z0-9]|"
                 r"\d{7}\s*(?:以外|除外|之外)", text):
        return "请直接给出要查询的路口、时间或批次，不使用排除条件。"
    if "cross_id" not in args and re.search(r"换(?:到|个|一个|另一个)?路口|(?:另一个|别的|其他|[上下]一?个|隔壁)路口", text):
        return "请提供要切换到的路口编号。"
    if name in DataQueryTools.ROUND_TOOLS and re.search("最近|最新|上一笔|上一次", text) and "time" not in args:
        return "请补充北京时间日期、时刻，以定位目标批次。"
    # 只继承明确指代的同一批。未能识别的时间或相邻批次不能默认为旧批次。
    remaining = re.sub(r"(?<!\d)(?:\d{4}-\d{2}-\d{2}|\d{2}:\d{2}(?::\d{2})?)(?!\d)", "", text)
    if re.search(
        r"昨天|今天|明天|前天|上周|上个月|次日|隔天|上午|下午|今晚|明早|昨晚|中午|凌晨|晚上|早上|"
        r"(?<!\d)\d{1,2}\s*(?:点|时|号(?!方案|车道)|[:：/]|[.-]\d{1,2}\b)|"
        r"(?<!最)(?:下|前|后|上|另|再)(?:一|几|\d+)?个?(?:轮|批|周期|分钟|小时|秒)",
        remaining,
    ):
        return "请明确给出北京时间的日期和时刻，避免误用其他时间的记录。"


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


def resolve_query(body, known, previous, model_available, route):
    """生成唯一执行计划。route 只记录结构化条件和选择依据。"""
    text = body.get("request_text", "")
    if not known and re.fullmatch(r"(?:请|帮我)?(?:继续(?:查证|查|补查)?|只?补查(?:剩余项|缺项|未完成项))[。！!？? ]*", text.strip()):
        route["mode"] = "clarify"
        if MERGED_FIELDS.intersection(body):
            return QueryPlan(text, None, {}, "补查不能更换查询条件，请完整说明新问题。")
        resume = resume_fields(previous.get("resume"))
        if not resume:
            if previous.get("alternatives"):
                route["await_batch"] = previous["tool"]
                return QueryPlan(text, None, {}, "尚未选定批次，请先选择候选序号或具体时刻。")
            return QueryPlan(text, None, {}, "当前会话没有可继续的同批待查项，请说明想查的内容。")
        args = {k: v for k, v in resume.items() if k != "tools"}
        route.update(mode="resume", cross_id=args["cross_id"], resumed_from=previous.get("query_trace_id"))
        return QueryPlan(text, None, args, resume_tools=tuple(resume["tools"]))
    name = known or diagnostic_intent(text)
    if requests_change(text):
        route["mode"] = "read_only"
        return QueryPlan(text, None, {}, "这里只能查询已有记录，未执行任何变更。请说明要查最近上报、发送结果还是配时原因。")
    try:
        text = normalize_time(text)
        args, prompt = _fields(body, text, name, route)
        prompt = prompt or _ordered_scope(body, text, name, args)
    except ValueError:
        args, prompt = {}, "请核对北京时间的日期和时刻。"
    explicit = args.pop("all_roads", None)
    if not known and previous.get("tool") == LEARNING and not ORDERED.search(text) and (
        (name is None and (args.get("review_id") or args.get("batch_id")))
        or (name == WHY and re.fullmatch(r"(?:为什么|为何|那为什么)[？? ]*", text))
    ):
        name = LEARNING
        text = "这次" + text
    if (name or (previous.get("pending") or {}).get("tool")) == LEARNING:
        all_roads, scope_prompt = _learning_scope(text, explicit)
    else:
        all_roads, scope_prompt = _archive_scope(text, explicit, args.get("cross_id"))
    if not name and not text and set(args) == {"cross_id"} and not previous.get("pending"):
        name = LATEST
    target = name or (previous.get("pending") or {}).get("tool")
    if not prompt and _RANK.search(text) and name in (None, SEND, WHY, WAVE, LEARNING) and not previous.get("alternatives"):
        prompt = "当前没有可按序号选择的候选，请提供具体时刻或先查询该分钟的记录。"
    if not prompt and _unsupported_passage_window(text, target):
        prompt = _MINUTE_PROMPT
    if not prompt:
        prompt = _unresolved_reference(_REVIEW.sub("", text), name, args)
    prompt = prompt or scope_prompt
    # 高峰可以是背景。若问题没有明确时刻，只保留本次给出的条件，不套用上轮时间。
    if not prompt and not args.get("time") and re.search("早高峰|晚高峰", text):
        prompt = "请提供高峰时段中要查的具体时刻。"
        if name in (PASSAGES, SEND, WHY, WAVE) and not all_roads and args.get("cross_id"):
            if saved := pending_fields(dict(tool=name, **args)):
                route["pending"] = saved
    if not prompt:
        supplied = set(args)
        if not known:
            try:
                name, all_roads = _resume(previous, text, args, name, all_roads, body, route)
            except ValueError as error:
                prompt = str(error)
                route["await_batch"] = previous["tool"]
        if not prompt and all_roads:
            if name not in (PASSAGES, LEARNING) or args.get("cross_id") or explicit is False:
                prompt = "请确认要查指定路口还是全部路口的记录。"
            else:
                args["all_roads"] = True
        elif not prompt:
            prompt = _follow_up(previous, text, args, name, route)
        route["inherited"] = sorted(set(args) - supplied - {"all_roads"})
    if not prompt and name == LEARNING and _batch_learning(text) and not args.get("batch_id"):
        prompt = "未能唯一关联配时批次，请提供路口编号、配时日期和批次 ID。"
    if not prompt and _DAY_REFERENCE.search(text) and (
        name in (LATEST, SENT, GENERATED) or (name is None and re.search("最近|最新|最后一次", text))
    ):
        # 最近查询仅支持上界。无截止条件时不能放宽成全档，也不能把昨天的结果当成当天。
        if name not in (LATEST, SENT) or not args.get("date") or not args.get("time") or "截至" not in text:
            prompt = "最近记录仅支持按截止时间查询，不能限定单日。请明确截至哪一天、几点，或指定某轮时刻。"
    if args.get("cross_id"):
        route["cross_id"] = args["cross_id"]
    if not prompt and name == PASSAGES and args.get("date") and args.get("archive_end"):
        archive_limit(date.fromisoformat(args["date"]), args["archive_end"])
    if not prompt and name:
        # 首查不得像续查一样丢弃与目标工具不兼容的筛选条件。
        unsupported = args.keys() - tool_arguments(name, args).keys()
        if unsupported:
            prompt = "当前查询不支持以下筛选条件，请核对：" + "、".join(sorted(unsupported))
        else:
            prompt = missing_fields(name, args)
            if prompt and (saved := pending_fields(dict(tool=name, **args))):
                route["pending"] = saved
    elif not prompt and not args.get("cross_id"):
        prompt = "请补充路口编号和想查的内容。"
    elif not prompt and ("date" in args) != ("time" in args) and not (
        "date" in args and ((args.get("observation_id") and args.get("batch_id")) or args.get("review_id")
                            or re.search("样本|达标|学到|候选池", text))
    ):
        prompt = "请补充完整的北京时间日期和时刻。"
    elif not prompt and (not text or not model_available):
        prompt = "请说明想查最近上报、生成方案、实际发送、配时原因还是过车记录。"
    route["mode"] = "clarify" if prompt else "direct" if name else "agent_loop"
    return QueryPlan(text, name, args, prompt)
