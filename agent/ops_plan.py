"""自然语言只产生候选目标。宿主解析时间、验证证据标识并冻结可执行范围。"""

from datetime import date, datetime, timedelta
from hashlib import sha256
import json
import os
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from agents.ops_backend import current_scope
from agents.observation_contract import BJ, GENERATED, KINDS, LATEST, LEARNING, MEMBER, PASSAGES, SENT
from .ops_routing import (
    DIAGNOSTICS, SEND, WHY, WAVE, _ARCHIVE, _fields, _unsupported_passage_window,
    missing_fields, tool_arguments, validate_request, verified_round,
)
from .ops_time import normalize_time

MAX_TOOL_CALLS = 4
LABELS = {
    SEND: "本轮发送", WHY: "配时依据", LEARNING: "经验影响", WAVE: "绿波建议",
    PASSAGES: "过车记录", MEMBER: "当批是否计入", LATEST: "最近上报", SENT: "最近发送", GENERATED: "最近生成",
}
_SCOPE = {
    SEND: "出站 send 日志，不证明信号机执行", SENT: "截至指定时间的出站记录",
    WHY: "候选、决策、发送及必要的 FLOW、EXTEND 和离线复算",
    WAVE: "决策与绿波建议", LEARNING: "学习日记录、经验版本及指定批次采用证据",
    PASSAGES: "按过车时间查一分钟 FLOW，含次日迟到记录",
    MEMBER: "原始 FLOW 与批次输入明细", GENERATED: "当前结果仓",
    LATEST: "接收缓存、历史与报文归档",
}
_ROUND = {SEND, SENT, WHY, WAVE}
_DAYS = {"今天": 0, "昨日": -1, "昨天": -1, "前天": -2, "明天": 1}


class Proposal(BaseModel):
    """模型不得提交参数字典、内部证据标识、授权或任意工具调用。"""
    model_config = ConfigDict(extra="forbid", strict=True, str_max_length=96)
    goals: list[str] = Field(max_length=MAX_TOOL_CALLS)
    excluded: list[str] = Field(default_factory=list, max_length=len(DIAGNOSTICS))
    reference: Literal["new", "road", "window", "cutoff", "round", "choice", "pending", "continue"] = "new"
    choice: int = Field(default=0, ge=0, le=12)
    cross_id: str = ""
    cross_name: str = ""
    date: str = ""
    time: str = ""
    kind: str = ""
    all_roads: bool = False
    # 只有用户明确要求视前项结果再查时才设置。
    conditional: list[str] = Field(default_factory=list, max_length=MAX_TOOL_CALLS - 1)
    issue: Literal["", "unclear", "conflict", "write", "scope"] = ""


def response_format(names, view):
    # 结构化推理只选择可用指代。明确的编号、时间由宿主绑定，无需模型再抄一遍。
    schema = Proposal.model_json_schema()
    props = schema["properties"]
    for key in ("date", "time", "cross_id"):
        del props[key]
    props["reference"]["enum"] = view["可用指代"]
    if "choice" not in props["reference"]["enum"]:
        del props["choice"]
    schema["required"] = ["reference", "goals"]
    schema["properties"] = {k: props[k] for k in schema["required"] + list(props)}
    for field in ("goals", "excluded", "conditional"):
        schema["properties"][field]["items"]["enum"] = sorted(names)
    return {"response_format": {"type": "json_schema", "json_schema": {"name": "investigation", "schema": schema}}}


class Ask(ValueError):
    """只能传入宿主生成的提示。"""


class Missing(Ask):
    pass


def scope_for(host):
    try:
        return current_scope(getattr(host, "backend", None))
    except ValueError as error:
        raise Ask(str(error)) from None


def roads_for(host):
    if scope := scope_for(host):
        return scope.roads
    from app import paths
    from datahub.archive import day_snapshot, verified_day
    root = Path(os.getenv("AITC_DIAGNOSTIC_LOG_DIR", paths.DATA_ROOT))
    if package := verified_day():
        file = day_snapshot(root, package, "config", "lib/cross_info.json")
        if not file:
            raise Ask("日包路口配置缺失或日内有变动，无法核实统一路口目录。")
    else:
        if host.roads is not None:
            return host.roads
        file = root / "cross_info.json"
        if not file.is_file():
            file = paths.CONFIG_BASE / "lib" / "cross_info.json"
    try:
        raw = json.loads(file.read_bytes())
        return {k: v.get("cross_name") or v.get("crossName") or "" for k, v in raw.items()}
    except (OSError, ValueError, AttributeError):
        raise Ask("无法核验路口目录，请检查当前归档的 cross_info.json。") from None


def context(text, previous, draft, descriptions, explicit):
    # 内部批次和观测标识只由宿主保管。指代消解仅需要可选轮次和定位条件。
    view = {k: previous[k] for k in ("tool", "status", "cross_id", "date", "time", "kind") if k in previous}
    refs = ["new"]
    if previous.get("cross_id"):
        refs.append("road")
    if previous.get("cutoff") and not explicit.keys() & {"date", "time"}:
        refs.append("cutoff")
        view["cutoff"] = previous["cutoff"]
    if _previous_window(previous):
        refs.append("window")
    if verified_round(previous):
        refs.append("round")
    if previous.get("alternatives"):
        refs.append("choice")
    view["可用指代"] = refs
    view["choices"] = [r.get("time") for r in previous.get("alternatives", []) if isinstance(r, dict)]
    if draft:
        ref = "continue" if draft.get("remaining") else "pending"
        refs.insert(0, ref)
        view[ref] = draft["goals"]
        view["已有条件"] = {k: v for k, v in draft["arguments"].items() if k in ("cross_id", "date", "time", "kind")}
    return {"问题": text, "上次": view, "只读工具": descriptions}


def literals(body, text):
    now = datetime.now(BJ).date()
    try:
        normalized = normalize_time(text, allow_restatement=True)
        for word, offset in _DAYS.items():
            normalized = normalized.replace(word, " " + str(now + timedelta(days=offset)) + " ")
        # 仅提取显式标识、日期和时刻，不调用旧的意图或后问选择器。
        fields, error = _fields(body, normalized, PASSAGES, {}, planning=True)
    except (ValueError, OverflowError):
        raise Ask("请核对北京时间的日期和时刻。") from None
    if error:
        raise Ask(error)
    return fields, normalized


def _resolve_road(roads, proposal, args, text):
    name = proposal.cross_name
    # 完整登记名优先。两个地点并列时禁止只采用模型选出的一个。
    exact = {v for v in roads.values() if v and len(v) >= 3 and v in text}
    if exact:
        full = max(exact, key=len)
        if any(v in text.replace(full, " ") for v in exact - {full}):
            raise Ask("请分别查询不同路口。")
        if name and name not in full:
            raise Ask("请核对路口名称。")
        name = full
    if name:
        if name not in text:
            raise Ask("请用原始路口名称或编号确认查询对象。")
        if any(_excluded_literal(text, m) for m in re.finditer(re.escape(name), text)):
            raise Ask("请直接指定要查询的路口。")
        matches = [k for k, v in roads.items() if v == name] or [k for k, v in roads.items() if v and name in v]
        if args.get("cross_id"):
            if args["cross_id"] not in matches:
                raise Ask("路口名称和编号不一致，请核对。")
        elif len(matches) != 1:
            choices = "、".join(f"{k} {roads[k]}" for k in matches[:8])
            raise Missing("请指定唯一的路口编号。" + choices)
        else:
            args["cross_id"] = matches[0]
    # 只核对已剔除批次、复核任务和观测标识后的字面值。
    if proposal.cross_id and proposal.cross_id != args.get("cross_id"):
        raise Ask("路口编号无依据或有冲突，请补充准确编号。")
    if args.get("cross_id") and args["cross_id"] not in roads:
        raise Ask("所选路口不在当前登记目录，请核对编号或对应归档。")


def _previous_window(previous):
    # 一分钟过车窗口可以定位后续查询的时间，不能凭它认定参与了哪一批配时。
    if previous.get("tool") == PASSAGES and previous.get("status") in ("matched", "no_match", "partial"):
        if all(previous.get(k) for k in ("cross_id", "date", "time")):
            return {k: previous[k] for k in ("cross_id", "date", "time")}
    return None


def _inherit(proposal, previous, draft, explicit):
    ref = proposal.reference
    if ref in ("pending", "continue"):
        if not draft or (ref == "continue") != bool(draft.get("remaining")):
            raise Ask("没有可续接的待查项，请给出完整查询。")
        if (proposal.goals and proposal.goals != draft["goals"]) or (ref == "continue" and explicit):
            raise Ask("补查不能改变原目标或范围，请重新提问。")
        if set(proposal.excluded) & set(draft["goals"]):
            raise Ask("新的排除项与待查目标冲突，请重新指定。")
        proposal.goals = draft["goals"]
        proposal.excluded = draft["excluded"]
        proposal.conditional = draft["conditional"]
        return dict(draft["arguments"])
    if ref == "new":
        return {}
    latest = {LATEST, SENT}
    if ref == "cutoff":
        if not previous.get("cutoff") or not previous.get("cross_id") or not set(proposal.goals) <= latest:
            raise Ask("没有可沿用的截止时间，或当前目标需要独立的时间窗口。")
        return dict(cross_id=previous["cross_id"], **previous["cutoff"])
    if ref == "road" and previous.get("cross_id"):
        if previous.get("cutoff") and set(proposal.goals) & latest and "time" not in explicit:
            raise Ask("请说明要沿用上次的截止时间，还是另给新的日期和时间。")
        return {"cross_id": previous["cross_id"]}
    if ref == "window":
        if set(proposal.goals) & latest:
            raise Ask("过车分钟不能作为截止时间，请指定要查到的具体时刻。")
        window = _previous_window(previous)
        if not window:
            raise Ask("没有可沿用的单口过车窗口，请明确路口和时间。")
        # 轮次工具 HH:MM:SS 精确查一秒，只有对齐整分钟的过车窗口可无损转换。
        if set(proposal.goals) & _ROUND and len(window["time"]) == 8:
            if not window["time"].endswith(":00"):
                raise Ask("过车窗口跨两个自然分钟，请指定要查的配时分钟或具体秒。")
            window["time"] = window["time"][:5]
        return window
    if ref == "choice":
        options = previous.get("alternatives", [])
        if not 1 <= proposal.choice <= len(options):
            raise Ask("请在上次候选批次中指定有效序号。")
        anchor = verified_round(previous, proposal.choice)
    elif ref == "round":
        anchor = verified_round(previous)
    else:
        anchor = None
    if not anchor:
        raise Ask("未定位唯一批次，请补充路口、日期、具体秒或候选批次。")
    return dict(anchor)


def reported_update(text):
    claim = re.search(r"(?<![a-z0-9_])table_updated\s*[=:：]\s*(true|false)(?![a-z0-9_])", text, re.I)
    return claim[1].lower() == "true" if claim else None


def _excluded_literal(text, match):
    """协议只支持正向过滤。带排除限定的范围要补问，不能当作授权。"""
    return (re.search(r"(?:不|别|没|排除|去掉|除去|除了)[^，。；,;！？\n]{0,12}$", text[:match.start()])
            or re.match(r"\s*(?:以外|除外|之外)", text[match.end():]))


def prepare(host, proposal, body, text, previous, turn, fields, normalized, *, scope=None):
    draft, turn.pending_plan = turn.pending_plan, None
    issues = {"unclear": "请说明要查询的业务目标。", "conflict": "条件冲突，请明确唯一的路口、时刻和批次。",
              "scope": "请按单路口、单时间范围分别调查。", "write": "仅支持只读查证，未执行变更。"}
    if proposal.issue:
        raise Ask(issues[proposal.issue])
    # 只开当前结果仓时，不能将历史或下发问题替换成模型唯一可选的目标。
    if scope and scope.tools == {GENERATED}:
        current = list(re.finditer("生成|入仓|结果仓|发布", text))
        unsupported = re.finditer(r"发(?!布)|推送|推给|信号机|执行|历史|[上前]一|上[周月]|\bsen[td]\b", text, re.I)
        if (any(_excluded_literal(text, m) for m in current)
                or any(not current or not _excluded_literal(text, m) for m in unsupported)):
            raise Ask("本入口只查当前已入仓的方案，无法核实历史、发送或现场执行。")
    # 对明确的执行指令只做拒绝，不能将其转换成“查历史发送”。
    if re.search(r"(?:再(?:次)?下发|重新下发|重发一次|执行下发)(?:一次|一遍)?\s*(?:吧|一下)?(?:[。！!，,]|$)", text):
        raise Ask(issues["write"])
    if _ARCHIVE.search(text) and not set(proposal.goals) <= {PASSAGES, LEARNING}:
        raise Ask(issues["scope"])
    explicit = fields
    if proposal.reference != "new":
        source = draft if proposal.reference in ("pending", "continue") else previous
        if (source or {}).get("scope_ref") != (scope.ref if scope else None):
            raise Ask("上次调查的数据来源、权限或配置已变化，请重新给出完整查询。")
    args = _inherit(proposal, previous, draft, explicit)
    anchor = dict(args) if proposal.reference in ("round", "choice") else None
    if any(args[k] != explicit[k] for k in args.keys() & explicit.keys()):
        raise Ask("与上轮的范围不一致，请重新给出完整查询。")
    if (proposal.reference in ("round", "choice") and "time" not in explicit
            and set(proposal.goals) <= {LEARNING, MEMBER}):
        args.pop("time", None)
    args.update(explicit)
    if LATEST in proposal.goals:
        # 类型全名是协议字段。排除式条件无法用单个 kind 表达。
        words = list(re.finditer(r"\b(?:" + "|".join(KINDS) + r")\b", text, re.I | re.ASCII))
        kinds = {m[0].lower() for m in words}
        if len(kinds) > 1 or any(_excluded_literal(text, m) for m in words):
            raise Ask("请明确指定要查的唯一报文类型。")
        if kinds:
            kind = kinds.pop()
            if args.get("kind", kind) != kind or (proposal.kind and proposal.kind != kind):
                raise Ask("报文类型不一致，请核对。")
            if PASSAGES not in proposal.goals or proposal.kind:
                args["kind"] = kind
    if proposal.kind:
        if args.get("kind", proposal.kind) != proposal.kind:
            raise Ask("请核对报文类型。")
        args["kind"] = proposal.kind
    for key in ("date", "time"):
        candidate = getattr(proposal, key)
        if candidate and candidate != args.get(key):
            raise Ask("请明确给出唯一的北京时间日期和时刻。")
    if (proposal.all_roads or args.get("all_roads")) and any(
            _excluded_literal(text, m) for m in _ARCHIVE.finditer(text)):
        raise Ask("全量查询范围存在排除条件，请指定单个路口。")
    if proposal.all_roads and not args.get("all_roads"):
        if "all_roads" in body or not _ARCHIVE.search(text):
            raise Ask("未授权全量查询，请指定路口编号。")
        args["all_roads"] = True
    if PASSAGES in proposal.goals and _unsupported_passage_window(normalized, PASSAGES):
        raise Ask("过车查询仅支持连续一分钟，请明确起始时刻。")
    clocks = set(re.findall(r"\d\d:\d\d(?::\d\d)?", normalized))
    if len(clocks) > 1 and PASSAGES not in proposal.goals:
        raise Ask("请指定唯一查询时刻，避免混用批次。")
    if not proposal.goals:
        raise Ask("请说明要查询的业务目标。")
    request = dict(goals=proposal.goals, excluded=proposal.excluded,
                   conditional=proposal.conditional, arguments=args)
    if anchor and set(proposal.goals) & {WAVE, LEARNING}:
        request["round_anchor"] = anchor
    if LEARNING in proposal.goals:
        request["reported_update"] = reported_update(text)
        if proposal.reference in ("pending", "continue") and request["reported_update"] is None:
            request["reported_update"] = draft.get("reported_update")
    if scope:
        request["scope_ref"] = scope.ref
    try:
        _resolve_road(scope.roads if scope else roads_for(host), proposal, args, text)
        return build(host, request)
    except Missing:
        turn.pending_plan = request
        raise


def _time_label(name, args, linked):
    if linked and not args.get("time"):
        return "按前项唯一批次定位"
    if not args.get("date"):
        return "当前最新" if name != MEMBER else "依据指定批次"
    if "time" not in args:
        return args["date"]
    start = datetime.fromisoformat(args["date"] + "T" + args["time"])
    stamp = start.isoformat(" ")
    if name == PASSAGES or (name in _ROUND - {SENT} and len(args["time"]) == 5):
        return f"[{stamp}, {(start + timedelta(minutes=1)).isoformat(' ')})"
    return ("截至 " if name in (SENT, LATEST) else "") + stamp


def build(host, request):
    """生成可重算的授权范围。确认时重新查目录、白名单、参数、依赖和工具契约。"""
    args, goals = request["arguments"], request["goals"]
    excluded, conditional = request["excluded"], request["conditional"]
    validate_request(args, None)
    if (not 1 <= len(goals) <= MAX_TOOL_CALLS or len(set(goals)) != len(goals)
            or not set(goals + excluded) <= DIAGNOSTICS or set(goals) & set(excluded)
            or not set(conditional) <= set(goals[1:])):
        raise Ask("调查目标重复、冲突或超出只读范围，请核对。")
    if conditional and conditional != goals[-1:]:
        raise Ask("只能把最后一项设为视证据决定的追查，请拆分条件。")
    if SENT in goals and ("batch_id" in args or set(goals) & {SEND, PASSAGES}):
        raise Ask("请分开查询最近发送和指定批次或过车窗口，避免混用截止时间。")
    specs = {s.name: s for s in host.registry.all_specs()}
    if not set(goals) <= specs.keys():
        raise Ask("所需工具当前不可用，请重新查询。")
    road = args.get("cross_id")
    if road and args.get("all_roads"):
        raise Ask("单口和整个归档不可同时查询。")
    if args.get("all_roads") and not set(goals) <= {PASSAGES, LEARNING}:
        raise Ask("该工具不允许全量查询。")
    scope = scope_for(host)
    if request.get("scope_ref") != (scope.ref if scope else None):
        raise Ask("数据来源、权限或配置已变化，请重新提交查询。")
    if scope and (not set(goals) <= scope.tools or (args.get("all_roads") and not scope.all_roads)):
        raise Ask("查询超出 Core 授予的只读范围。")
    roads = scope.roads if scope else roads_for(host)
    if road and road not in roads:
        raise Ask("路口登记已变化，请重新核对。")
    if args.get("archive_end") and args.get("date"):
        from agents.observation_queries import archive_limit

        archive_limit(date.fromisoformat(args["date"]), args["archive_end"])
    steps, used = [], set()
    anchor = flow = None
    latest_anchor = False
    for name in goals:
        params = tool_arguments(name, args)
        deps = []
        if name in (SEND, WHY, WAVE, LEARNING, MEMBER) and anchor:
            deps.append(anchor)
        if name == MEMBER and flow and not params.get("observation_id"):
            deps.append(flow)
        # 对依赖项只检查来源是否可用。执行时必须拿到同批唯一标识。
        provided = set()
        if anchor in deps:
            provided.add("batch_id")
            if latest_anchor:
                provided.update(("date", "time"))
                params.pop("date", None)
                params.pop("time", None)
        if flow in deps:
            provided.add("observation_id")
        if error := missing_fields(name, params, provided=provided):
            raise Missing(error)
        used.update(params)
        label = "日更与补训" if name == LEARNING and "batch_id" not in params and not deps else LABELS[name]
        steps.append(dict(tool=name, label=label, arguments=params, scope=_SCOPE[name],
                          time_label=_time_label(name, params, deps), depends_on=deps,
                          conditional=name in conditional))
        if name in _ROUND:
            anchor = name
            latest_anchor |= name == SENT
        if name == PASSAGES:
            flow = name
    if args.keys() - used:
        raise Ask("当前工具无法保留全部筛选条件，请核对时间、批次和数据范围。")
    contracts = [(name, specs[name].parameters, specs[name].description) for name in goals]
    fingerprint = sha256(json.dumps(contracts, sort_keys=True).encode()).hexdigest()
    notices = ["整个归档，涉及全部路口"] if args.get("all_roads") else []
    if goals == [GENERATED] and road and host.review is not None:
        notices.append("确认后可由单口专家核对本次入仓方案号与阶段秒数，不增加业务查询。")
    if road and not roads[road]:
        notices.append("目录已核实编号，未提供路口名称。")
    if request.get("reported_update") is not None:
        notices.append(f"对照用户报称 table_updated={request['reported_update']}，以日志为准。")
    return dict(request=request, steps=steps, cross_id=road, cross_name=roads.get(road, ""),
                excluded=[LABELS[n] for n in excluded], contract=fingerprint,
                notices=notices)
