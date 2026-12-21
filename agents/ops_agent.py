"""总控只读入口。显式查询直达工具；调查意图未定时才进入有界模型循环。"""

from copy import deepcopy
from hashlib import sha256
import json
import os
import re
from time import monotonic

from app.core.models import ToolResponse
from app.core.tool_registry import ToolRegistry
from datahub.flow_index import FLOW_ID
from models import ModelRequest, as_model_gateway
from .observation_queries import LATEST, GENERATED, SENT, PASSAGES, MEMBER, LEARNING
from .ops_routing import (
    DAILY_LEARNING, DIAGNOSTICS, ORDERED, ORDERED_NEXT, SEND, WHY, WAVE, QueryTurn,
    linked_send_batch, missing_fields, report_kinds,
    diagnostic_intent, resolve_query, tool_arguments, validate_request,
)
from models.usage import model_label, reported_usage
from .ops_prompts import TIMING_SKILL, PromptUnavailable, prompt, selection
from .ops_memory import resume_fields
from .ops_trace import query_trace, step
from .endpoint_breaker import endpoint_id, shared_breakers
from .qwen_agent import _parse_json_response
from .tools import DataQueryTools

_TIMING_SECTIONS = {WHY: "decision", LEARNING: "learning", WAVE: "wave"}

MAX_TOOL_CALLS = 4  # 查发送、查原因、查过车、核实是否计入
LOOP_SECONDS = 24  # 追加查证共享原先三次模型请求的等待预算


def backup_gateway():
    from models.openai_compatible import OpenAICompatibleLLMClient

    name, url = os.getenv("AITC_OPS_FALLBACK_MODEL"), os.getenv("AITC_OPS_FALLBACK_BASE_URL")
    if name and url:
        return as_model_gateway(
            OpenAICompatibleLLMClient(
                base_url=url,
                model=name,
                api_key=os.getenv("AITC_OPS_FALLBACK_API_KEY", ""),
                timeout_seconds=8,
                default_max_tokens=512,
            )
        )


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


def _summary_action(answer, choices, order_size, event):
    """拒绝多动作，不从冲突回答中挑一个执行。只记受控错误码。"""
    if not isinstance(answer, dict) or not answer:
        reason = "invalid_json" if answer is None else "invalid_object"
    elif len(answer.keys() & {"use_summary", "order", "next"}) > 1:
        reason = "multiple_actions"
    elif len(answer) != 1:
        reason = "unexpected_field"
    elif "use_summary" in answer:
        if answer["use_summary"] is True:
            return "use_summary"
        reason = "invalid_use_summary"
    elif "next" in answer:
        if isinstance(answer["next"], str) and answer["next"] in choices:
            return "next"
        reason = "invalid_next"
    elif "order" in answer:
        order = answer["order"]
        if (order_size and isinstance(order, list) and len(order) == order_size
                and all(type(i) is int for i in order) and sorted(order) == list(range(order_size))):
            return "order"
        reason = "invalid_order"
    else:
        reason = "unexpected_field"
    event["action_error"] = reason
    raise ValueError("invalid_summary_selection")


def _link_evidence(name, data, scope):
    """只沿同一轮的唯一标识续查。最新发送的截止时间和真实发出时间可能不同。"""
    if name == PASSAGES and data.get("status") == "matched" and data.get("total") == 1:
        records = data["records"]
        obs = records[0].get("observation_id") if len(records) == 1 else None
        if isinstance(obs, str) and FLOW_ID.fullmatch(obs):
            scope["observation_id"] = obs
            return True
    if name == LEARNING:
        # 经验记录可缺项，只有核实到同批决策后才续查。不能把请求参数的回显当证据。
        return bool(scope.get("batch_id") and data.get("decision_batch_id") == scope["batch_id"])
    wave_decision = name == WAVE and (data.get("decision") or {}).get("trace_id")
    if wave_decision or (name in (SEND, SENT, WHY) and data.get("status") in ("sent", "located")):
        batch = linked_send_batch(data) if name == SEND else data.get("batch_id")
        if not isinstance(batch, str) or not re.fullmatch(r"[\w-]{1,128}", batch):
            return False
        if scope.get("batch_id", batch) != batch:
            return False
        if name == SENT:
            at = data["at"]
            scope.update(date=at[:10], time=at[11:19])
        if name in (WHY, WAVE, SEND):
            sent = data.get("sent", [])
            if len(sent) == 1 and sent[0].get("batch_id") == batch and sent[0].get("at"):
                scope["send_time"] = sent[0]["at"][11:19]
        scope["batch_id"] = batch
        return True
    return False


def _trace_batch(data):
    """请求条件只记录在工具参数中。前 12 组发送可能都是同一批重发。"""
    status = data.get("status")
    if data.get("decision_batch_id"):
        return data["decision_batch_id"]
    if status == "sent":
        return data.get("batch_id") or linked_send_batch(data)
    if status in ("located", "published", "included", "excluded") or (data.get("decision") or {}).get("trace_id"):
        return data.get("batch_id")
    return None


def _scope_conflict(args, data):
    # 截至时间查询可能命中更早的记录。只有已绑定批次才要求配时日与返回记录相同。
    if args.get("cross_id") and data.get("cross_id") and str(data["cross_id"]) != str(args["cross_id"]):
        return True
    batch = args.get("batch_id")
    if not batch:
        return False
    return (data.get("date", args.get("date")) != args.get("date")
            or any(row.get("batch_id") and row["batch_id"] != batch for row in data.get("sent", []))
            or any(value and value != batch for value in (data.get("batch_id"), _trace_batch(data))))


def _tool_failed(result):
    # 查询协议成功不代表归档读取成功。缺档、零匹配和证据不足仍是有效查询结论。
    return result["status"] != "ok" or (result.get("data") or {}).get("status") in {
        "error", "read_failed", "parse_failed",
    }


def _clarify(message):
    return ToolResponse.ok(summary=message, data={"status": "clarify", "reasons": []}).to_dict()


class OpsAgent:
    def __init__(self, gateway=None, backup=None, registry=None, *, breakers=None, query_service=None):
        self.registry = (
            registry
            if registry is not None
            else DataQueryTools.register_diagnostics(ToolRegistry(), query_service)
        )
        self.gateway = gateway
        self.backup = backup
        self.breakers = breakers

    def run(self, body, known=None, *, previous=None, turn: QueryTurn | None = None):
        validate_request(body, known)
        with query_trace(body.get("case_id")) as trace:
            if turn is None:
                turn = QueryTurn()
            turn.trace_id = trace["query_trace_id"]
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
                result = self._investigate(plan.text, args, turn)
            data = result.get("data") or {}
            if turn.tool == LEARNING and type(data.get("table_updated")) is bool:
                stated = re.search(r"(?<![a-z0-9_])table_updated\s*[=:：]\s*(true|false)(?![a-z0-9_])", plan.text, re.I)
                if stated and (stated[1].lower() == "true") != data["table_updated"]:
                    data["reported_value_conflict"] = True
                    result["summary"] += "归档日记录与提问中的 table_updated 值不同，请核对复核任务编号和本次补训输出。"
                    trace["reported_value_conflict"] = True
            if data.get("status") == "clarify":
                result.setdefault("meta", {})["summary_source"] = "clarification"
            if data.get("status") == "ambiguous" and data.get("rounds"):
                # 只在给运维的最终答复列出批次，不把历史标识传给模型。
                choices = []
                for index, row in enumerate(data["rounds"][:12], 1):
                    batch = row.get("batch_id")
                    valid = isinstance(batch, str) and re.fullmatch(r"[\w-]{1,128}", batch)
                    choices.append(f"第{index}轮 " + row["at"][11:19] + (f"（{batch}）" if valid else ""))
                result["summary"] += "可选时刻与批次：" + "、".join(choices) + "。"
            with step(
                "return",
                completion=result.get("meta", {}).get("completion"),
                pending_tools=result.get("meta", {}).get("pending_tools", []),
                result_status=data.get("status", result["status"]),
                stop_reason=result.get("meta", {}).get("stop_reason", turn.route["mode"]),
                summary_source=result.get("meta", {}).get(
                    "summary_source", "tool" if name else "clarification"
                ),
                cross_id=args.get("cross_id"),
                batch_id=_trace_batch(data),
                decision_trace_id=data.get("decision_trace_id") or (data.get("decision") or {}).get("trace_id"),
            ):
                pass
            result.setdefault("meta", {})["trace"] = trace
        return result

    def _execute(self, name, args, turn, *, call_id=None):
        if name not in DIAGNOSTICS:
            raise ValueError("仅支持只读诊断工具")
        # 工具选择可能改变查询时间，保存实际参数供会话追问使用。
        turn.tool, turn.arguments = name, dict(args)
        with step("tool", tool=name, arguments=dict(args)) as event:
            if call_id:
                event["tool_call_id"] = call_id
            try:
                result = self.registry.invoke(name, args)
            except Exception as error:
                result = ToolResponse.error("工具执行失败：" + type(error).__name__).to_dict()
                event["error"] = type(error).__name__
            data = result.get("data") or {}
            if ((call_id or turn.route.get("mode") == "resume")
                    and result["status"] == "ok" and _scope_conflict(args, data)):
                # 工具异常返回了其他批次时，不把错配摘要或定位信息带进本轮及会话。
                event["error"] = "evidence_scope_mismatch"
                result = ToolResponse.error("返回的证据与本轮查询范围不一致，请核对归档。").to_dict()
                data = {}
            event.update(
                status="failed" if _tool_failed(result) else "ok",
                result_status=data.get("status"),
                sources=data.get("sources", {}),
                batch_id=_trace_batch(data),
                decision_trace_id=data.get("decision_trace_id") or (data.get("decision") or {}).get("trace_id"),
            )
            result.setdefault("meta", {})["summary_source"] = "tool"
            if _tool_failed(result):
                result["meta"]["stop_reason"] = "tool_failed"
            return result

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


_GOAL_LABELS = {
    SEND: "本轮发送", WHY: "配时依据", LEARNING: "经验影响", WAVE: "绿波建议",
    PASSAGES: "过车记录", MEMBER: "当批是否计入", LATEST: "最近上报", SENT: "最近发送", GENERATED: "最近生成",
}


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


class _Investigation:
    """单次查询的宿主上下文。图消息只传动作与执行状态，原始业务证据留在本次查询中。"""

    def __init__(self, host, text, args, turn):
        self.host, self.text, self.args, self.turn = host, text, args, turn
        self.deadline = monotonic() + LOOP_SECONDS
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
            if monotonic() >= self.deadline:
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
        if monotonic() < self.deadline:
            name = self.review() if after_tool else self.select()
            if not name or monotonic() < self.deadline:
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

    def invoke(self, gateway, instructions, payload, event, *, extra_body=None):
        event["prompt_sha256"] = sha256(instructions.encode("utf-8")).hexdigest()
        event.update(model=model_label(gateway.model), provider=gateway.provider_name,
                     role="primary" if gateway is self.host.gateway else "backup",
                     invoked=False, network_attempted=False)
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("调查超时")
        breakers = self.host.breakers if self.host.breakers is not None else shared_breakers()
        reply = breakers.invoke(
            gateway,
            ModelRequest(
                messages=[
                    {"role": "system", "content": instructions},
                    {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
                ],
                temperature=0, max_tokens=512, max_retries=0, timeout_seconds=min(8, remaining),
                extra_body=extra_body,
            ),
            event,
        )
        raw = reply.raw or {}
        event["model"] = model_label(raw.get("model") or gateway.model)
        # 返回格式损坏也可能已产生用量，先记录计数再解析模型的选择。
        event["usage"] = reported_usage(raw.get("usage"))
        return _parse_json_response(reply.content)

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
