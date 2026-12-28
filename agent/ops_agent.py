"""显式工具直查。普通问句先生成计划，服务端认领后进入受限的只读调查。"""

from hashlib import sha256
import json
import os
import re
from time import monotonic

from app.core.models import ToolResponse
from app.core.tool_registry import ToolRegistry
from lib._local_json_store import unique_keys
from agent.models import ModelDisabledError, ModelRequest, as_model_gateway
from agents.observation_contract import FLOW_ID, LATEST, SENT, PASSAGES, LEARNING, _moment
from .ops_routing import (
    DIAGNOSTICS, MERGED_FIELDS, SEND, WHY, WAVE, QueryTurn, linked_send_batch, missing_fields, tool_arguments, validate_request,
    verified_round,
)
from agent.models.usage import model_label, reported_usage, safe_response_id
from .ops_prompts import TIMING_SKILL, prompt
from . import ops_plan
from agents.ops_backend import bind_scope
from .ops_projection import _args, bound_steps, result_facts
from .ops_trace import query_trace, step
from .endpoint_breaker import endpoint_id, shared_breakers
from .models.answer_json import _parse_json_response

_TIMING_SECTIONS = {WHY: "decision", LEARNING: "learning", WAVE: "wave"}

MAX_TOOL_CALLS = ops_plan.MAX_TOOL_CALLS
LOOP_SECONDS = 24  # 追加查证共享原先三次模型请求的等待预算


def backup_gateway():
    from agent.models.openai_compatible import OpenAICompatibleLLMClient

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


def _same_round_scope(anchor, args, *, passages=False):
    """过车不接收批次，只允许保留同一路口、同一时段内已核实的独立轮次。"""
    if not anchor or not all(args.get(k) and args[k] == anchor.get(k) for k in ("cross_id", "date")):
        return False
    if not passages and args.get("batch_id") != anchor["batch_id"]:
        return False
    clock = args.get("time")
    if not clock:
        return not passages
    return clock == anchor["time"] or (len(clock) == 5 and clock == anchor["time"][:5])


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


def _business_time(value):
    from agents.round_diagnosis import _stamp

    # 后续关联会从 ISO 文本中取北京时间日期和秒，拒绝非本地偏移、时间戳及截断时刻。
    stamp = _stamp(value) if isinstance(value, str) else None
    return stamp if stamp and value[:19] == stamp.isoformat()[:19] else None


def _scope_conflict(name, args, data, *, confirmed):
    # 最新命中可跨日，不能越过确认的截止点。工具返回值也须核验，尤其是外部 Core。
    if name in (LATEST, SENT):
        hit = data.get("report") if name == LATEST else data
        if hit is not None and not isinstance(hit, dict):
            return True
        if hit and (hit.get("at") or data.get("status") in ("sent", "latest")):
            at = _business_time(hit.get("at"))
            cutoff = _moment(args.get("date"), args.get("time"))
            if not at or (cutoff and at > cutoff):
                return True
            if name == LATEST and args.get("kind") and hit.get("kind") != args["kind"]:
                return True
    if name == SEND:
        window = args["date"] + "T" + args["time"]
        scan = data.get("files_checked", {}).get("send", {})
        for row in data.get("sent", []):
            if not confirmed and not row.get("at"):
                continue  # 旧版直查摘要不含时刻。
            stamp = _business_time(row.get("at"))
            if not stamp:
                return True
            actual = stamp.isoformat()
            # 保留相同批次按决策分钟查晚发的既有契约。不能跨日或忽略秒级条件。
            late = (args.get("batch_id") and row.get("batch_id") == args["batch_id"]
                    and len(args["time"]) == 5 and scan.get("linked_after_window") is True
                    and actual[:10] == args["date"] and actual > window)
            if not actual.startswith(window) and not late:
                return True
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
    def __init__(self, gateway=None, backup=None, registry=None, *, breakers=None, query_service=None,
                 planning=True, roads=None, ops_backend=None, review=None, plan_only=False):
        self.planning = planning
        self.review = review
        self._execution = "custom" if registry is not None else "backend" if ops_backend is not None else "local"
        if ops_backend is not None and (registry is not None or not planning):
            raise ValueError("后端模式不能叠加自定义注册表或旧评测路由")
        self.backend = ops_backend
        self.roads = roads
        if plan_only:
            from agents.observation_contract import register

            if ops_backend is None or isinstance(ops_backend, ToolRegistry) or query_service is not None:
                raise ValueError("独立试点只接受有范围绑定的查询后端")
            registry = ToolRegistry()
            register(registry, backend=ops_backend, plan_only=True)
        elif registry is None:
            from agents.tools import DataQueryTools

            registry = DataQueryTools.register_diagnostics(ToolRegistry(), query_service, backend=ops_backend)
        self.registry = registry
        self.gateway = gateway
        self.backup = backup
        self.breakers = breakers

    def run(self, body, known=None, *, previous=None, turn: QueryTurn | None = None):
        validate_request(body, known)
        with query_trace(body.get("case_id")) as trace:
            if turn is None:
                turn = QueryTurn()
            turn.trace_id = trace["query_trace_id"]
            if self.planning:
                result = self._dispatch(body, known, previous or {}, turn, trace)
                args, name = turn.arguments, turn.tool
            else:
                # 仅用于重现旧版离线评测，不从请求体读取开关。
                from .ops_legacy import dispatch

                result, args, name = dispatch(self, body, known, previous, turn)
            data = result.get("data") or {}
            if turn.tool == LEARNING and type(data.get("table_updated")) is bool:
                stated = (turn.confirmed["request"].get("reported_update") if turn.confirmed is not None
                          else ops_plan.reported_update(body.get("request_text", "")))
                if stated is not None and stated != data["table_updated"]:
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
                    "summary_source", "plan" if data.get("status") == "confirmation_required" else "tool" if name else "clarification"
                ),
                cross_id=args.get("cross_id"),
                batch_id=_trace_batch(data),
                decision_trace_id=None if name == ops_plan.GENERATED else (
                    data.get("decision_trace_id") or (data.get("decision") or {}).get("trace_id")),
            ):
                pass
            trace["kind"] = ("confirm" if turn.confirmed is not None else "clarify" if data.get("status") == "clarify"
                             else "plan" if data.get("status") == "confirmation_required"
                             else "resume" if turn.route.get("mode") == "resume"
                             else "direct" if turn.route.get("mode") == "direct" else "execute")
            result.setdefault("meta", {})["trace"] = trace
        return result

    def _dispatch(self, body, known, previous, turn, trace):
        mode = "direct" if known else "confirmed" if turn.confirmed is not None else "plan"
        turn.route["mode"] = mode
        with step("route", mode=mode) as event:
            if known:
                args = {k: v for k, v in body.items() if k in MERGED_FIELDS and v is not None}
                if args != tool_arguments(known, args):
                    return _clarify("该工具不支持全部筛选条件。")
                if reason := missing_fields(known, args):
                    return _clarify(reason)
                event["tool"] = known
            elif mode == "confirmed":
                event.update(planner="langchain.create_agent", planned_from=previous.get("query_trace_id"))
        if known:
            return self._execute(known, args, turn)
        if mode == "plan":
            if not body.get("request_text", "").strip():
                return _clarify("请说明想查的内容，或直接指定只读工具。")
            return _Investigation(self, turn).propose(body, previous)
        with step("approval", planned_from=previous.get("query_trace_id")) as check:
            try:
                plan = ops_plan.build(self, turn.confirmed["request"])
                if plan != turn.confirmed:
                    raise ValueError("changed")
            except (KeyError, TypeError, ValueError, OverflowError):
                check["status"] = "rejected"
                return _clarify("工具、权限或路口范围已变化，请重新提交查询并确认。")
            check["goals"] = plan["request"]["goals"]
            check["bound_steps"] = bound_steps(plan["steps"])
        investigation = _Investigation(self, turn)
        result = investigation.run_plan(plan)
        if self.review is not None:
            from .ops_specialists import review_latest
            result = review_latest(self.review, investigation, result, trace)
        elif plan["request"]["goals"] == [ops_plan.GENERATED]:
            with step("specialist", role="SingleIntersectionAgent", tool=ops_plan.GENERATED,
                      status="skipped", review_status="disabled"):
                pass
        return result

    def _execute(self, name, args, turn, *, call_id=None):
        if name not in DIAGNOSTICS:
            raise ValueError("仅支持只读诊断工具")
        # 工具选择可能改变查询时间，保存实际参数供会话追问使用。
        turn.tool, turn.arguments, turn.tool_call_id = name, dict(args), call_id
        with step("tool", tool=name, arguments=dict(args), source="registry", execution=self._execution) as event:
            if call_id:
                event["tool_call_id"] = call_id
            try:
                if turn.confirmed is not None:
                    turn.scope_ref = turn.confirmed["request"].get("scope_ref")
                elif scope := ops_plan.scope_for(self):
                    turn.scope_ref = scope.ref
                with bind_scope(turn.scope_ref):
                    result = self.registry.invoke(name, args)
            except Exception as error:
                result = ToolResponse.error("工具执行失败：" + type(error).__name__).to_dict()
                event["error"] = type(error).__name__
            data = result.get("data") or {}
            if result["status"] == "ok" and _scope_conflict(name, args, data, confirmed=turn.confirmed is not None):
                # 工具异常返回了其他批次时，不把错配摘要或定位信息带进本轮及会话。
                event["error"] = "evidence_scope_mismatch"
                result = ToolResponse.error("返回的证据与本轮查询范围不一致，请核对归档。").to_dict()
                data = {}
            event.update(
                status="failed" if _tool_failed(result) else "ok",
                result_status=data.get("status"),
                result_facts=result_facts(data),
                sources=data.get("sources", {}),
                batch_id=_trace_batch(data),
                decision_trace_id=None if name == ops_plan.GENERATED else (
                    data.get("decision_trace_id") or (data.get("decision") or {}).get("trace_id")),
            )
            if name == ops_plan.GENERATED and call_id and turn.confirmed is not None:
                from .ops_specialists import warehouse_receipt
                turn.review_receipt = warehouse_receipt(turn, event)
            result.setdefault("meta", {})["summary_source"] = "tool"
            if _tool_failed(result):
                result["meta"]["stop_reason"] = "tool_failed"
            return result


class _Investigation:
    """有界循环运行上下文。只执行已认领的步骤，所有工具参数由宿主绑定。"""

    @staticmethod
    def messages(instructions, payload):
        return [{"role": "system", "content": instructions},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}]

    def invoke(self, gateway, instructions, payload, event, *, extra_body=None, deadline=None, max_tokens=512):
        event["prompt_sha256"] = sha256(instructions.encode("utf-8")).hexdigest()
        event.update(invoked=False, network_attempted=False)
        if gateway is None:
            raise ModelDisabledError("未启用调查模型")
        event.update(model=model_label(gateway.model), provider=gateway.provider_name,
                     role="backup" if gateway is self.host.backup else "primary")
        remaining = (self.deadline if deadline is None else min(deadline, self.deadline)) - monotonic()
        if remaining <= 0:
            raise TimeoutError("调查超时")
        breakers = self.host.breakers if self.host.breakers is not None else shared_breakers()
        reply = breakers.invoke(
            gateway,
            ModelRequest(
                messages=self.messages(instructions, payload),
                temperature=0, max_tokens=max_tokens, max_retries=0, timeout_seconds=min(8, remaining),
                extra_body=extra_body,
            ),
            event,
        )
        raw = reply.raw or {}
        event["model"] = model_label(raw.get("model") or gateway.model)
        if response_id := safe_response_id(raw.get("id")):
            event["server_response_id"] = response_id
        # 返回格式损坏也可能已产生用量，先记录计数再解析模型的选择。
        event["usage"] = reported_usage(raw.get("usage"))
        if self.host.planning:
            try:
                return json.loads(reply.content, object_pairs_hook=unique_keys)
            except (ValueError, RecursionError):
                return None
        return _parse_json_response(reply.content)

    def __init__(self, host, turn):
        self.host, self.turn = host, turn
        self.approval_ref = turn.approval_ref
        self.deadline = monotonic() + LOOP_SECONDS
        self.descriptions = {s.name: s.description for s in host.registry.all_specs() if s.name in DIAGNOSTICS}
        self.history = {}
        self.linked = {}
        self.stop_reason = None
        self.last = None

    def propose(self, body, previous):
        gateways = [g for g in (self.host.gateway, self.host.backup) if g]
        text = body["request_text"]
        try:
            fields, normalized = ops_plan.literals(body, text)
            scope = ops_plan.scope_for(self.host)
            if scope:
                self.descriptions = {k: v for k, v in self.descriptions.items() if k in scope.tools}
                if not self.descriptions:
                    raise ops_plan.Ask("当前没有获得 Core 只读工具授权。")
            current = scope.ref if scope else None
            if previous.get("scope_ref") != current:
                previous = {}
            if self.turn.pending_plan and self.turn.pending_plan.get("scope_ref") != current:
                self.turn.pending_plan = None
        except ops_plan.Ask as error:
            return _clarify(str(error))
        for key in ("batch_id", "observation_id", "review_id"):
            if key in fields:
                text = text.replace(fields[key], f"<{key}>")
        payload = ops_plan.context(text, previous, self.turn.pending_plan, self.descriptions, fields)
        payload["已给条件"] = {k: v for k, v in fields.items() if k in ("date", "time", "cross_id", "kind")}
        proposal = None
        for index, gateway in enumerate(gateways):
            backup = index + 1 < len(gateways)
            try:
                with step("model.select", planner="proposal", degradation="try_backup" if backup else "clarify") as event:
                    prefix = "AITC_OPS_" if gateway is self.host.gateway else "AITC_OPS_FALLBACK_"
                    fmt = os.getenv(prefix + "PLAN_FORMAT", os.getenv(prefix + "SUMMARY_FORMAT"))
                    extra = ops_plan.response_format(self.descriptions, payload["上次"]) if fmt == "json_schema" else None
                    event["response_format"] = "json_schema" if extra else "prompt"
                    instructions = prompt("plan")
                    if "pending" in payload["上次"]:
                        instructions += "\n" + prompt("pending")
                    if "cutoff" in payload["上次"]:
                        instructions += "\n" + prompt("cutoff")
                    raw = self.invoke(gateway, instructions, payload, event, extra_body=extra)
                    try:
                        candidate = ops_plan.Proposal.model_validate(raw)
                        if not set(candidate.goals + candidate.excluded + candidate.conditional) <= self.descriptions.keys():
                            raise ValueError("unknown_tool")
                    except ValueError:
                        event["action_error"] = "invalid_json" if raw is None else "invalid_object"
                        raise
                    proposal = candidate
                    event.update(degradation=None, goals=proposal.goals, reference=proposal.reference,
                                 excluded=proposal.excluded, conditional=proposal.conditional, issue=proposal.issue,
                                 proposed_arguments=_args(proposal.model_dump(exclude_defaults=True)))
                    if proposal.goals:
                        event["tool"] = proposal.goals[0]
                break
            except Exception:
                if (backup and (event.get("endpoint_fault") or event.get("skipped"))
                        and event.get("endpoint_id") == endpoint_id(gateways[index + 1])):
                    break
        if proposal is None:
            return _clarify("规划模型不可用或输出无效，未执行查询。请稍后重试或直接选用只读工具。")
        try:
            plan = ops_plan.prepare(self.host, proposal, body, body["request_text"], previous, self.turn, fields, normalized,
                                    scope=scope)
        except ops_plan.Ask as error:
            return _clarify(str(error))
        except (ValueError, OverflowError):
            return _clarify("请核对查询条件和时间范围，未执行查询。")
        if (proposal.reference == "continue" and previous.get("cutoff")
                and previous.get("cross_id") == plan["cross_id"] and plan["request"]["arguments"].get("batch_id")):
            plan["request"]["original_cutoff"] = previous["cutoff"]
        if proposal.reference == "continue" and LEARNING in proposal.goals:
            # 经验工具没有 time 参数。只有已证实批次与待补查范围一致，才单独保留其时刻。
            anchor = verified_round(previous)
            if _same_round_scope(anchor, plan["request"]["arguments"]):
                plan["request"]["round_anchor"] = anchor
        if plan["cross_id"]:
            self.turn.arguments = {"cross_id": plan["cross_id"]}
        with step("proposal", goals=proposal.goals, cross_id=plan["cross_id"],
                  bound_steps=bound_steps(plan["steps"])):
            return ToolResponse.ok(
                summary="请确认以下只读调查范围，尚未查询业务数据。",
                data={"status": "confirmation_required", "plan": plan},
            ).to_dict()

    def run_plan(self, plan):
        from .ops_runtime import evidence_agent

        self.plan = plan
        self.turn.cutoff = plan["request"].get("original_cutoff")
        self.round_anchor = plan["request"].get("round_anchor")
        self.steps = plan["steps"]
        evidence_agent(tuple(self.descriptions.items())).invoke(
            {"messages": [{"role": "user", "content": "执行已确认的只读查询"}]},
            {"recursion_limit": 2 * MAX_TOOL_CALLS + 4}, context=self,
        )
        return self.result()

    def _expired(self):
        now = monotonic()
        if self.turn.approved_until is not None and now >= self.turn.approved_until:
            self.stop_reason = "approval_expired"
        elif now >= self.deadline:
            self.stop_reason = "deadline"
        return self.stop_reason is not None

    def next_tool(self, *, after_tool):
        if self.stop_reason or len(self.history) == len(self.steps):
            return None
        item = self.steps[len(self.history)]
        if any(name not in self.linked for name in item["depends_on"]):
            self.stop_reason = "unlinked_evidence"
            return None
        if self._expired():
            return None
        name = item["tool"]
        if item["conditional"]:
            try:
                choices = {name: self.descriptions[name]}
                with step("model.summary", degradation="use_tool_result") as event:
                    instructions = prompt("check", tool=name)
                    if name in _TIMING_SECTIONS:
                        instructions = prompt(_TIMING_SECTIONS[name], skill=True) + instructions
                        event.update(skill=TIMING_SKILL, skill_section=_TIMING_SECTIONS[name])
                    answer = self.invoke(
                        self.host.gateway or self.host.backup, instructions,
                        {"已查": {k: v["status"] for k, v in self.history.items()}, "可续查": choices}, event,
                    )
                    action = _summary_action(answer, choices, 0, event)
                    event.update(degradation=None, action=action)
                    if action != "next":
                        self.stop_reason = "conditional_stop"
                        return None
            except Exception:
                self.stop_reason = "use_tool_result"
                return None
        if self._expired():
            return None
        return name

    def execute(self, name, call_id):
        item = self.steps[len(self.history)]
        if name != item["tool"] or name in self.history or self.stop_reason:
            raise ValueError("未授权的查证步骤")
        params = dict(item["arguments"])
        for source in item["depends_on"]:
            anchor = self.linked[source]
            if source == PASSAGES:
                params["observation_id"] = anchor["observation_id"]
            else:
                # 最新发送的截止时刻可能和真实发出日期不同。
                # 不允许后续结果覆盖已展示的明确筛选条件。
                linked = tool_arguments(name, anchor, fixed_time="time" in params)
                if any(linked[k] != params[k] for k in params.keys() & linked.keys()):
                    self.stop_reason = "evidence_scope_mismatch"
                    return self.stop_reason
                params.update(linked)
        if self._expired():
            return self.stop_reason
        previous = self.turn.tool, self.turn.arguments
        result = self.host._execute(name, params, self.turn, call_id=call_id)
        data = result.get("data") or {}
        status = data.get("status", result["status"])
        self.history[name] = dict(status=status, summary=result["summary"])
        if _tool_failed(result):
            self.stop_reason = "tool_failed"
            if self.last is not None:
                self.turn.tool, self.turn.arguments = previous
                return status
        elif status in ("ambiguous", "clarify"):
            self.stop_reason = status
        else:
            if name == SENT and params.get("time"):
                self.turn.cutoff = {k: params[k] for k in ("date", "time")}
            scope = dict(params)
            if _link_evidence(name, data, scope):
                self.linked[name] = scope
                if name in (SEND, SENT, WHY, WAVE):
                    self.round_anchor = dict(cross_id=scope["cross_id"], batch_id=scope["batch_id"],
                                             date=scope["date"], time=scope.get("send_time", scope["time"]))
        self.last = result
        return status

    def result(self):
        last = self.last or _clarify("调查未完成，请重新提交问题。")
        meta = last.setdefault("meta", {})
        meta["stop_reason"] = self.stop_reason or "completed"
        if (self.turn.tool == PASSAGES and self.linked.keys() & {SEND, WHY, WAVE}
                and self.history[PASSAGES]["status"] in ("matched", "no_match", "partial")
                and _same_round_scope(self.round_anchor, self.turn.arguments, passages=True)):
            meta["round_anchor"] = self.round_anchor
        elif self.round_anchor and self.turn.tool in (WAVE, LEARNING):
            meta["round_anchor"] = self.round_anchor
        if len(self.history) > 1:
            meta["evidence"] = self.history
            last["summary"] = "\n".join(f"{ops_plan.LABELS[n]}：{v['summary']}" for n, v in self.history.items())
        completed = len(self.history) - int(self.stop_reason == "tool_failed")
        pending = self.steps[completed:]
        if self.stop_reason == "conditional_stop":
            meta["skipped"] = [item["tool"] for item in pending]
            last["summary"] += "按条件停止，未查" + "、".join(item["label"] for item in pending) + "。"
            return last
        if pending:
            names = [item["tool"] for item in pending]
            meta.update(completion="partial", pending_tools=names)
            last["summary"] += "尚未查证" + "、".join(item["label"] for item in pending) + "。"
            if self.stop_reason == "approval_expired":
                last["summary"] += "原查询授权已过期，未完成项需要重新确认。"
            if self.stop_reason in ("deadline", "approval_expired", "use_tool_result", "tool_failed"):
                self.turn.remaining_plan = self._remaining(pending, names)
        return last

    def _remaining(self, pending, names):
        """续查只保存可重新确认的同一范围，不能用另一个时间覆盖先前批次。"""
        args = {}
        for item in pending:
            conditions = [item["arguments"]]
            for dep in item["depends_on"]:
                if dep in self.linked:
                    conditions.append(tool_arguments(
                        item["tool"], self.linked[dep], fixed_time="time" in item["arguments"],
                    ))
                elif dep not in names:
                    return None
            for values in conditions:
                if any(args[k] != v for k, v in values.items() if k in args):
                    return None
                args.update(values)
        return dict(
            goals=names, arguments=args, excluded=self.plan["request"]["excluded"],
            **({"scope_ref": self.turn.scope_ref} if self.turn.scope_ref else {}),
            reported_update=self.plan["request"].get("reported_update"),
            conditional=[item["tool"] for item in pending[1:] if item["conditional"]], remaining=True,
        )
