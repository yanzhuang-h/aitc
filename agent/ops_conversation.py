"""只读总控的会话追问。只继承查证条件，每轮由原工具重新读取证据。"""

import re

from contracts.tool_response import ToolResponse
from .ops_routing import SEND, WHY, WAVE, QueryTurn, linked_send_batch, validate_request, verified_round
from agents.observation_contract import GENERATED, LATEST, LEARNING, MEMBER, PASSAGES, SENT
from .ops_memory import ApprovalExpired, MemoryConflict, MemoryNotFound, MemoryUnavailable
from .ops_projection import _link
from .ops_trace import query_trace, step


def _record(result, previous, turn: QueryTurn):
    """仅保存查证定位字段和待补条件，不存问题原文、自然语言回答或报文内容。"""
    args, name = turn.arguments, turn.tool
    data = result.get("data") or {}
    status = data.get("status", "failed")
    record = dict(tool=name, status=status, query_trace_id=turn.trace_id)
    if turn.scope_ref:
        record["scope_ref"] = turn.scope_ref
    if turn.resume:
        record["resume"] = turn.resume
    if not name:
        route = turn.route
        if route.get("await_batch"):
            record["tool"] = route["await_batch"]
            for k in ("cross_id", "date", "time", "alternatives"):
                if k in previous:
                    record[k] = previous[k]
        elif route.get("time_choices"):
            record.update(tool=route["time_tool"], cross_id=route["cross_id"], date=route["date"],
                          alternatives=[{"time": t} for t in route["time_choices"]])
        elif route.get("pending"):
            record["pending"] = route["pending"]
        return record
    # 末步可能只查到学习记录缺档。保留前序工具已核实的定位条件，不把它当成末步证据。
    anchor = result.get("meta", {}).get("round_anchor")
    if not anchor and name in (LEARNING, WAVE) and (turn.route.get("choice_index")
                                                  or "batch_id" in turn.route.get("inherited", ())):
        anchor = verified_round(previous, turn.route.get("choice_index"))
    # 过车本身无批次字段。独立保留同一时间窗口的已核实轮次，不将过车视为该批输入。
    keys = ("cross_id", "date") if name == PASSAGES else ("cross_id", "date", "batch_id")
    if (name in (LEARNING, WAVE, PASSAGES) and status not in ("ambiguous", "clarify") and isinstance(anchor, dict)
            and all(args.get(k) and args[k] == anchor.get(k) for k in keys)):
        record["round_anchor"] = anchor
    # 同批查因的命中时间与原截止点分开保存，续查不得拿命中时间覆盖原条件。
    if turn.cutoff:
        record["cutoff"] = turn.cutoff
    elif name in (LATEST, SENT) and args.get("date") and args.get("time"):
        record["cutoff"] = {k: args[k] for k in ("date", "time")}
    if name == LEARNING:
        # 只沿用请求的筛选条件，不能把表中首条结果当成该路口或该批的唯一记录。
        record["source"] = "learning"
        if args.get("batch_id") and data.get("decision_batch_id") == args["batch_id"] and status in ("ok", "partial"):
            record["source"] = "decision"
        record.update({k: args[k] for k in ("cross_id", "date", "batch_id", "review_id") if k in args})
        return record
    record["cross_id"] = data.get("cross_id") or args.get("cross_id")
    if name in (SEND, WHY, WAVE, MEMBER, PASSAGES):
        record.update(date=args.get("date"), time=args.get("time"))
    if name in (SEND, SENT):
        record["source"] = "send"
        if status == "sent":
            first = (data.get("sent") or [data])[0]
            at = first.get("at")
            if not at:
                return record
            batch = linked_send_batch(data) if name == SEND else first.get("batch_id")
            record.update(date=at[:10], time=at[11:19], batch_id=batch)
            record["time_field"] = data.get("time_field") or (
                "AITC_SOCKET_SENT_AT_MS" if first.get("clock") == "socket_completed" else "AITC_SYS_TS"
            )
    elif (name in (WHY, WAVE) and status == "located") or (
        name == WAVE and status == "missing_evidence" and (data.get("decision") or {}).get("trace_id")
    ):
        record.update(
            source="decision" if data.get("decision") else "candidate",
            batch_id=data.get("batch_id"),
            decision_trace_id=(data.get("decision") or {}).get("trace_id"),
        )
        sent = data.get("sent", [])
        if len(sent) == 1 and sent[0].get("batch_id") == record["batch_id"]:
            record["send_time"] = sent[0]["at"][11:19]
    elif name == GENERATED and status == "published":
        record.update(source="warehouse", batch_id=data.get("batch_id"))
    elif name == LATEST:
        report = data.get("report") or {}
        if report:
            family = report["source"].partition("/")[0]
            source = {"DataHub": "datahub", "runtime_history": "runtime_history"}.get(family, "archive")
            record.update(source=source, kind=report.get("kind"), time_field=report.get("time_field"))
    elif name == MEMBER and data.get("raw"):
        record.update(source="flow", observation_id=args.get("observation_id"), time_field="ts")
        if status in ("included", "excluded"):
            record["batch_id"] = data.get("batch_id")
    elif name == PASSAGES and status == "matched" and data.get("total") == 1:
        row = data["records"][0]
        # 重新归档可改变行号。只有稳定的接收标识可以无歧义地续查原记录。
        record.update(source="flow", observation_id=row.get("observation_id"), time_field="ts")
    if status == "ambiguous":
        record["alternatives"] = [
            {"batch_id": r.get("batch_id"), "time": r["at"][11:19]} for r in data["rounds"]
        ]
    return record


def _notice(state, summary, *, digest=None, **metadata):
    status = state if state in ("deleted", "ready", "pending", "cancelled") else "clarify"
    with query_trace() as trace:
        with step("route", mode="memory", memory_state=state):
            pass
        result = ToolResponse.ok(summary=summary, data={"status": status, **(digest or {})}).to_dict()
        with step("return", result_status=status, summary_source="memory"):
            pass
        result["meta"] = {"trace": trace, "memory": {"state": state, **metadata}}
    return result


def _valid_reference(ref, fields):
    return (
        isinstance(ref, dict) and set(ref) == fields
        and isinstance(ref["conversation_id"], str) and re.fullmatch(r"[a-f0-9]{32}", ref["conversation_id"])
        and type(ref["after_turn"]) is int and ref["after_turn"] > 0
    )


def _command(command):
    reference = {"conversation_id", "after_turn"}
    if command.get("new") is True and command.keys() <= {"new", "remember", "from"}:
        if type(command.get("remember", False)) is not bool:
            raise ValueError("remember 应为布尔值")
        if "from" in command:
            ref = command["from"]
            if not (_valid_reference(ref, reference | {"turn"}) and type(ref["turn"]) is int
                    and 0 < ref["turn"] <= ref["after_turn"]):
                raise ValueError("请指定召回主题的会话编号、最新轮次和来源轮次")
        return None
    if set(command) == {"recall"} and command["recall"] is True:
        return "recall"
    action = next((key for key in ("delete", "digest") if command.get(key) is True), None)
    if action:
        reference.add(action)
    if not _valid_reference(command, reference):
        raise ValueError("请指定记忆操作，或提供会话编号与上次返回的轮次")
    return action


def _approval(params):
    """确认仅接受计划引用。业务参数及调查范围均从服务端记录恢复。"""
    approval = params.pop("approval")
    if (not isinstance(approval, dict)
            or approval.keys() - {"plan_id", "version", "action", "expires_at"}
            or approval.get("action") not in ("confirm", "modify", "cancel")
            or type(approval.get("version")) is not int or approval["version"] <= 0
            or not isinstance(approval.get("plan_id"), str)
            or not re.fullmatch("[a-f0-9]{32}", approval["plan_id"])):
        raise ValueError("请指定有效的计划编号、版本与操作")
    validate_request(params, None)
    allowed = {"intent", "case_id"}
    if approval["action"] == "modify":
        if not params.get("request_text", "").strip():
            raise ValueError("修改计划时请提供完整的新问题")
        allowed.add("request_text")
    if params.keys() - allowed:
        raise ValueError("确认操作不能附带查询参数，请先修改计划")
    return approval


def handle_conversation(harness, body, store, scope):
    """确认依赖可信作用域和持久化会话。旧版单轮查询可独立运行。"""
    params = {"intent": "ops_query", **body}
    command = params.pop("memory", None)
    if params.get("intent") != "ops_query" or not isinstance(command, dict):
        raise ValueError("仅 ops_query 支持会话参数")
    cid, turn = command.get("conversation_id"), command.get("after_turn")
    action = _command(command)
    source, remember = command.get("from"), command.get("remember", False)
    if action and set(params) != {"intent"}:
        raise ValueError("查看记忆或清除会话时不能同时发起查询")
    if source and not params.get("request_text"):
        raise ValueError("请选择主题并明确提出要重新查证的问题")
    planning = getattr(getattr(harness, "ops_agent", None), "planning", False)
    approval = None
    if "approval" in params:
        if not planning or not cid or action:
            raise ValueError("请在支持计划确认的原会话内操作")
        approval = _approval(params)
    result = None
    if store is not None and isinstance(scope, str) and scope.strip():
        try:
            if action == "recall":
                recall = store.recall(scope)
                summary = (f"找到 {len(recall['topics'])} 个可续查主题。请选择主题重新查证。"
                           if recall["topics"] else "暂无可续查的主题。")
                if recall["pending"]:
                    summary += "部分会话尚未整理。"
                return _notice("pending" if recall["pending"] else "ready", summary, digest=recall)
            if action == "digest":
                digest = store.digest(scope, cid, turn)
                through = digest["through_turn"]
                summary = (
                    f"会话已整理至第 {through} 轮，共 {turn} 轮。"
                    if through
                    else "会话尚未整理，仍可直接追问。"
                )
                return _notice(
                    "ready" if through == turn else "pending",
                    summary + "摘要只用于回顾，配时事实请重新查证。",
                    digest=digest,
                    conversation_id=cid,
                    turn=turn,
                )
            if action == "delete":
                store.delete(scope, cid, turn)
                return _notice("deleted", "已清除本次会话，交通记录不受影响。")
            with store.query(scope, cid, turn, remember=remember, source=source,
                             planning=planning, approval=approval) as session:
                turn = QueryTurn(confirmed=session.confirmed, pending_plan=session.pending,
                                 approved_until=session.approved_until)
                if session.confirmed is not None:
                    turn.approval_ref = _link(f"{scope}/{cid}/{approval['plan_id']}/{approval['version']}")
                if approval and approval["action"] == "cancel":
                    result = _notice("cancelled", "已取消计划，未执行查询。")
                else:
                    result = harness.handle_query(params, previous=session.previous, turn=turn)
                data = result.get("data") or {}
                proposal = data["plan"] if data.get("status") == "confirmation_required" else None
                meta = session.append(
                    _record(result, session.previous, turn),
                    proposal=proposal, pending=turn.remaining_plan or turn.pending_plan,
                )
                if session.approval:
                    data["approval"] = session.approval
                if turn.resume or turn.remaining_plan:
                    meta["can_resume"] = True
                    result["summary"] += "回复“继续”可只补查未完成项。" if planning else "回复“继续”可只补查同批未完成项。"
                if remember:
                    meta["remember"] = True
                if source:
                    meta["from"] = source
                result["meta"]["memory"] = meta
                trace = result["meta"].get("trace")
                if trace:
                    trace.update(turn_id=meta.get("turn"), session_ref=_link(meta.get("conversation_id")))
                    if approval:
                        trace["kind"] = approval["action"]
                    if ref := session.approval or approval:
                        trace.update(plan_ref=_link(ref["plan_id"]), plan_version=ref["version"])
            return result
        except ApprovalExpired:
            return _notice("expired", "计划已过期，请重新提出查询。")
        except MemoryConflict:
            if planning:
                return _notice("conflict", "计划或会话已更新，请使用最新轮次的计划确认、修改或取消。")
            return _notice("conflict", "会话已更新，请刷新后再试。")
        except MemoryNotFound:
            return _notice("not_found", "本次会话不可续接，请新建会话并补充查询条件。")
        except MemoryUnavailable:
            pass
    if action or (source and result is None):
        return _notice("unavailable", "会话服务不可用，未执行操作。")
    if planning and (result is None or (result.get("data") or {}).get("status") == "confirmation_required"):
        return _notice("unavailable", "会话绑定或计划存储不可用，未执行查询。请检查登录凭据及会话服务。")
    if result is None:
        result = harness.handle_query(params, previous={})
    result["meta"]["memory"] = {"state": "unavailable"}
    return result
