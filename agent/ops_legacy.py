"""冻结的旧自然语言基线。仅供离线对照，常驻服务和 MCP 不导入此模块。"""

from copy import deepcopy
from dataclasses import dataclass
from datetime import date
import os
import re

from . import ops_agent as core
from agents.observation_queries import GENERATED, LATEST, LEARNING, MEMBER, PASSAGES, SENT, archive_limit
from .ops_agent import (
    MAX_TOOL_CALLS, LOOP_SECONDS, _TIMING_SECTIONS, _clarify, _link_evidence,
    _summary_action, _tool_failed, endpoint_id, step,
)
from .ops_memory import pending_fields, resume_fields
from .ops_prompts import TIMING_SKILL, PromptUnavailable, prompt, selection
from .ops_routing import (
    DIAGNOSTICS, MERGED_FIELDS, SEND, WAVE, WHY, _ARCHIVE, _REVIEW, _fields,
    _MINUTE_PROMPT, _unsupported_passage_window, missing_fields, report_kinds,
    tool_arguments, verified_round,
)
from .ops_time import normalize_time
from agents.tools import DataQueryTools


@dataclass(frozen=True, slots=True)
class QueryPlan:
    text: str
    tool: str | None
    args: dict
    prompt: str | None = None
    resume_tools: tuple[str, ...] = ()


_QUERY_WORDS = re.compile(
    r"\d{4}-\d\d-\d\d|\d\d:\d\d(?::\d\d)?|最后一分钟|(?:这|那)?一分钟|"
    r"过了多少辆车|过车(?:记录|数|明细|多少)?|车流量?|FLOW|有哪些|多少辆?|"
    r"请|帮我|麻烦|统计|合计|一共|总共|查询|查看|查|看|一下|的|到|至|[~～\s，,。?？]", re.I
)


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


def dispatch(self, body, known, previous, turn):
    with step("route") as event:
        plan = resolve_query(body, known, previous or {}, bool(self.gateway or self.backup), turn.route)
        event.update(deepcopy(turn.route))
        if turn.route["mode"] == "agent_loop":
            event["planner"] = "langchain.create_agent"
    name, args = plan.tool, plan.args
    if plan.prompt:
        result = _clarify(plan.prompt)
    elif plan.resume_tools:
        result = _Investigation(self, text=plan.text, args=args, turn=turn).resume(plan.resume_tools)
    elif name:
        result = self._execute(name, args, turn)
    else:
        result = _investigate(self, plan.text, args, turn)
    return result, args, name

def _investigate(self, text, args, turn):
    from .ops_runtime import evidence_agent

    run = _Investigation(self, text, args, turn)
    if not run.initial:
        return _clarify("没有符合这些条件的查询，请核对路口、北京时间、批次和 FLOW 接收标识。")

    evidence_agent(tuple(run.descriptions.items())).invoke(
        {"messages": [{"role": "user", "content": "只读查证"}]},
        {"recursion_limit": 2 * MAX_TOOL_CALLS + 4}, context=run,
    )
    return run.result()


def _single_target(part):
    # 只对可独立识别的请求限定工具。
    if part and not re.search(r"和|以及|并|，|、|,|然后|再查", part):
        return diagnostic_intent(part) or (SEND if re.fullmatch(r"(?:查|看|核对)?发送", part) else None)


_GOAL_LABELS = core.ops_plan.LABELS

_NEGATED = re.compile(r"不问|不用|无需|不要|不必|别查|不查")


def _follow_targets(text):
    """先判断分句的否定范围，再拆并列工具，避免把“别查经验和绿波”拆成要求查绿波。"""
    targets = {}
    for clause in re.split(r"[，,。；;]", text):
        negative = _NEGATED.search(clause)
        if negative:
            clause = clause[negative.end():]
        for part in re.split(ORDERED_NEXT + r"|以及|并且|并(?=查|看|核)|[、和]", clause):
            part = part.strip()
            if not part:
                continue
            name = _single_target(part)
            if not name and PASSAGES in targets and re.search("计入|参与|算进|纳入", part):
                name = MEMBER
            if not name and re.fullmatch(r"(?:查|看|核对)?(?:同批)?经验(?:表)?", part):
                name = LEARNING
            if negative:
                targets.pop(name, None)
            elif name:
                targets.setdefault(name, part)
    return targets


class _Investigation(core._Investigation):
    """单次查询的宿主上下文。图消息只传动作与执行状态，原始业务证据留在本次查询中。"""

    def __init__(self, host, text, args, turn):
        self.host, self.text, self.args, self.turn = host, text, args, turn
        self.deadline = core.monotonic() + LOOP_SECONDS
        self.ordered = ordered = ORDERED.search(text)
        self.first = text[:ordered.end("first")].strip(" ，,。") if ordered else text
        self.follow = text[ordered.end():].strip(" ，,。") if ordered else ""
        self.scope = dict(args)
        self.history = {}
        self.last = self.selected = self.failed_followup = None
        self.stop_reason = "clarify"
        self.descriptions = {s.name: s.description for s in host.registry.all_specs() if s.name in DIAGNOSTICS}
        latest = r"截至|截止|为止|之前|最近|最后一次|最新|上一次|上一笔"
        self.cutoff = "kind" in args or bool(re.search(latest, self.first))
        # 后问的独立时间范围不能改变首问，也不能借用首问的批次代查日更。
        self.independent = bool(re.search(latest, self.follow) or DAILY_LEARNING.search(self.follow))
        self.start = _single_target(ordered.group("first").strip(" ，,。")) if ordered else None
        self.targets = _follow_targets(self.follow)
        self.round_anchor = None
        self.initial = self.available()

    def resume(self, names):
        """用户已指定的同批缺项直接查工具，沿用本轮调用预算及原结果合并逻辑。"""
        self.targets = dict.fromkeys(names)
        self.round_anchor = dict(self.scope)
        self.stop_reason = "resumed"
        for name in names:
            if core.monotonic() >= self.deadline:
                self.stop_reason = "deadline"
                break
            if len(self.history) >= MAX_TOOL_CALLS:
                self.stop_reason = "tool_limit"
                break
            status = self.execute(name, None)
            if self.failed_followup:
                self.stop_reason = "tool_failed"
                break
            if status in ("ambiguous", "clarify"):
                self.stop_reason = status
                break
        return self.result()

    def next_tool(self, *, after_tool):
        if core.monotonic() < self.deadline:
            name = self.review() if after_tool else self.select()
            if not name or core.monotonic() < self.deadline:
                return name
        self.stop_reason = "deadline"
        return None

    def pending(self):
        return [tool for tool in self.targets if tool not in self.history or tool == self.failed_followup]

    def available(self):
        history, args, scope = self.history, self.args, self.scope
        # 首次查询必须保留用户给的筛选条件。续查只能用同轮事实，不拼接两个独立的“最新”。
        choices = {}
        requested = self.start
        if history:
            pending = self.pending()
            if not pending and (self.targets or _NEGATED.search(self.follow)):
                return {}
            requested = pending[0] if pending else None
        for name, description in self.descriptions.items():
            if requested and name != requested:
                continue
            if name == LEARNING:
                # 续查只沿已定位的配时批次核验采用情况，不由模型猜学习来源日。
                if not history and "time" in args:
                    continue
                if history and not self.round_anchor:
                    continue
            if name in history or (history and name in (LATEST, GENERATED, SENT)):
                continue
            if not history and "time" in args:
                # “截至 08:00 最近一次”可在更早的批次，不能替代“08:00 这一轮”。
                if self.cutoff != (name in (LATEST, SENT)):
                    continue
            if SENT in history and name not in (WHY, WAVE, LEARNING):
                continue  # 最近发送只锚定了该批，不能把截止时刻当作过车窗口。
            params = tool_arguments(name, scope)
            if not history and args.keys() - params.keys():
                continue
            if not missing_fields(name, params):
                choices[name] = description
        return choices

    def execute(self, name, call_id):
        turn = self.turn
        params = tool_arguments(name, self.scope)
        if name == LATEST and (kinds := report_kinds(self.first)):
            params["kind"] = kinds.pop()
        previous = turn.tool, turn.arguments
        result = self.host._execute(name, params, turn, call_id=call_id)
        status = (result.get("data") or {}).get("status", result["status"])
        self.history[name] = {"status": status, "summary": result["summary"]}
        if _tool_failed(result) and (self.last is not None or self.turn.route.get("mode") == "resume"):
            # 会话锚定最后成功查到的证据。失败调用单独记入本轮证据与 Trace。
            self.failed_followup = name
            if self.last is None:
                self.last = result
            else:
                turn.tool, turn.arguments = previous
        else:
            self.last = result
        return status

    def select(self):
        candidates = [g for g in (self.host.gateway, self.host.backup) if g is not None]
        for index, gateway in enumerate(candidates):
            with_backup = index + 1 < len(candidates)
            try:
                with step(
                    "model.select", degradation="try_backup" if with_backup else "clarify",
                ) as event:
                    try:
                        decision = self.invoke(
                            gateway,
                            selection(self.ordered),
                            {"问题": self.first, "已给条件": sorted(self.args), "可用工具": self.initial}, event,
                        )
                    except Exception:
                        # 必须在步骤结束前确定实际降级路径，避免明细把同端点冷却误记为切备。
                        if (with_backup and (event.get("endpoint_fault") or event.get("skipped"))
                                and event["endpoint_id"] == endpoint_id(candidates[index + 1])):
                            event["degradation"] = "clarify"
                        raise
                    name = decision.get("tool_name") if isinstance(decision, dict) else None
                    if name == "clarify" and set(decision) == {"tool_name"}:
                        event.update(degradation="clarify")
                        return None
                    if not isinstance(name, str) or name not in self.initial or set(decision) != {"tool_name"}:
                        event["action_error"] = (
                            "invalid_json" if decision is None else
                            "unexpected_field" if isinstance(decision, dict) and set(decision) - {"tool_name"}
                            else "unknown_tool"
                        )
                        raise ValueError("unknown_or_unclear_tool")
                    self.selected = gateway
                    event.update(tool=name, degradation=None)
                    return name
            except Exception:
                if event.get("degradation") == "clarify":
                    break

    def review(self):
        last, history = self.last, self.history
        name = next(reversed(history))
        data = last.get("data") or {}
        if self.failed_followup or _tool_failed(last):
            self.stop_reason = "tool_failed"
            return
        if self.independent:
            self.stop_reason = "separate_scope"
            return
        if len(history) >= MAX_TOOL_CALLS:
            self.stop_reason = "tool_limit"
            return
        if name in (LATEST, GENERATED, MEMBER) or (name in (WAVE, LEARNING) and not self.pending()):
            # 终点工具直接交付，报文内容、来源路径和原始标识无需发给模型。
            self.stop_reason = "terminal_tool"
            return
        linked = _link_evidence(name, data, self.scope)
        if linked and name in (SEND, SENT, WHY, WAVE):
            scope = self.scope
            self.round_anchor = dict(cross_id=scope["cross_id"], date=scope["date"],
                                     time=scope.get("send_time", scope["time"]), batch_id=scope["batch_id"])
        if not linked and name in (WAVE, LEARNING):
            self.stop_reason = "unlinked_evidence"
            return
        choices = self.available() if linked else {}
        if name == PASSAGES and not linked:
            self.stop_reason = "flow_not_unique" if data.get("status") == "matched" else data["status"]
            if data.get("verified"):
                last["summary"] += "如需核对是否计入，请指定唯一的 FLOW 接收标识或文件行号。"
            return
        summary = last["summary"]
        if name == PASSAGES:
            summary = "该分钟有唯一可关联的过车记录。"
        elif name in (WAVE, LEARNING):
            summary = "已定位同一批次，上一项的查证结果已保留。"
        pending = self.pending()
        question = self.targets[pending[0]] if pending else self.follow or self.text
        sentences = [part + "。" for part in summary.strip("。").split("。") if part]
        try:
            with step("model.summary", degradation="use_tool_result") as event:
                setting = ("AITC_OPS_SUMMARY_FORMAT" if self.selected is self.host.gateway
                           else "AITC_OPS_FALLBACK_SUMMARY_FORMAT")
                structured = os.getenv(setting) == "json_schema"
                event["response_format"] = "json_schema" if structured else "prompt"
                order_size = 0 if name in (PASSAGES, WAVE, LEARNING) else len(sentences)
                instructions, extra = _summary_contract(
                    choices, order_size, ordered=bool(pending or (self.ordered and len(history) == 1)), structured=structured,
                )
                # 只有同批次、仍待查且本步允许的配时追问才需要领域指引。
                section = _TIMING_SECTIONS.get(pending[0]) if pending and pending[0] in choices else None
                if self.round_anchor and section:
                    try:
                        instructions = prompt(section, skill=True) + instructions
                        event.update(skill=TIMING_SKILL, skill_section=section)
                    except PromptUnavailable:
                        event["skill_status"] = "unavailable"
                answer = self.invoke(
                    self.selected, instructions,
                    {"已查": {k: v["status"] for k, v in history.items()},
                     "证据句": sentences, "可续查": choices, "问题": question}, event, extra_body=extra,
                )
                action = _summary_action(answer, choices, order_size, event)
                event["action"] = action
                if action == "next":
                    event.update(tool=answer["next"], degradation=None)
                    return answer["next"]
                if action == "order":
                    last["summary"] = "".join(sentences[x] for x in answer["order"])
                    last["meta"]["summary_source"] = "model_selected_evidence"
                event.update(source=last["meta"]["summary_source"], degradation=None)
                self.stop_reason = "answered" if linked else data.get("status", "no_link")
        except Exception:
            self.stop_reason = "use_tool_result"  # Trace 记录具体失败，不重跑已完成的查询。

    def result(self):
        last, history = self.last, self.history
        pending = self.pending()
        if self.failed_followup and self.failed_followup not in pending:
            pending.insert(0, self.failed_followup)
        stop_reason = self.stop_reason
        if last is None:
            last = _clarify("未能确定要查哪项，请说明要查上报、生成方案、发送、原因还是过车记录。")
        elif len(history) > 1:
            # 先前工具的证据也要交付。
            history[self.turn.tool]["summary"] = last["summary"]
            last["meta"]["evidence"] = history
            # 查因也会返回发送记录。同轮重复出现的证据句只展示一次。
            sentences = dict.fromkeys(
                part for row in history.values() for part in row["summary"].split("。") if part
            )
            last["summary"] = "。".join(sentences) + "。"
        if self.round_anchor and self.turn.tool in (LEARNING, WAVE):
            last["meta"]["round_anchor"] = self.round_anchor
        # 只保存用户已点名、尚未完成的同批目标。独立日期、平台对照值等条件不能静默丢弃。
        if (pending and self.round_anchor and not self.independent and self.args.keys() <= self.round_anchor.keys()
                and self.targets.keys() >= set(pending) and stop_reason not in ("ambiguous", "clarify")):
            self.turn.resume = resume_fields(dict(self.round_anchor, tools=pending))
        if history and (last["status"] == "ok" or self.turn.resume) and (self.independent or pending):
            last["meta"]["completion"] = "partial"
            if pending:
                last["meta"].update(pending_tool=pending[0], pending_tools=pending)
            if self.independent:
                last["summary"] += "后问涉及独立时间范围，请另行指定查询日期或截止时间。"
            else:
                missing = "、".join(_GOAL_LABELS[t] for t in pending)
                last["summary"] += f"{missing}尚未完成查证，以上仅保留已查到的证据和查询状态。"
                if stop_reason == "answered":
                    stop_reason = "follow_up_incomplete"
        last["meta"]["stop_reason"] = stop_reason
        return last


def _summary_contract(choices, order_size, *, ordered, structured):
    """仅给出本步合法的动作。是否支持约束解码由端点决定，与模型名称和参数量无关。"""
    instructions = prompt("review")
    actions = {"use_summary": {"const": True}}
    if choices:
        instructions += prompt("follow")
        actions["next"] = {"type": "string", "enum": list(choices)}
    instructions += prompt("stop")
    if order_size:
        instructions += prompt("order", last=order_size - 1)
        actions["order"] = {
            "type": "array", "items": {"type": "integer", "enum": list(range(order_size))},
            "minItems": order_size, "maxItems": order_size,
        }
    if ordered and len(choices) == 1:
        # 此时只有一项可查。提示中不再列举本步不可用的其他工具。
        instructions += prompt("one", tool=next(iter(choices)))
    elif ordered and choices:
        instructions += prompt("many", why=WHY, wave=WAVE, learning=LEARNING)
    if not structured:
        return instructions, None
    # 各分支严格单字段，因此互斥。编号不重复、工具可用性等仍在宿主复核。
    schema = {"anyOf": [
        {"type": "object", "properties": {key: spec}, "required": [key], "additionalProperties": False}
        for key, spec in actions.items()
    ]}
    return instructions, {"response_format": {
        "type": "json_schema", "json_schema": {"name": "evidence_action", "schema": schema},
    }}
