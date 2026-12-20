"""只读总控的同会话追问。只继承查证条件，每轮由原工具重新读取证据。"""

import re

from app.core.models import ToolResponse
from .ops_routing import SEND, WHY, WAVE, QueryTurn, linked_send_batch
from .observation_queries import GENERATED, LATEST, MEMBER, PASSAGES, SENT
from .ops_memory import MemoryConflict, MemoryNotFound, MemoryUnavailable
from .ops_trace import query_trace, step


def _record(result, previous, turn: QueryTurn):
    """仅保存查证定位字段和待补条件，不存问题原文、自然语言回答或报文内容。"""
    args, name = turn.arguments, turn.tool
    data = result.get("data") or {}
    status = data.get("status", "failed")
    record = dict(tool=name, status=status, query_trace_id=turn.trace_id)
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
    record["cross_id"] = data.get("cross_id") or args.get("cross_id")
    if name in (SEND, WHY, WAVE, MEMBER, PASSAGES):
        record.update(date=args.get("date"), time=args.get("time"))
    if name in (SEND, SENT):
        record["source"] = "send"
        if status == "sent":
            first = (data.get("sent") or [data])[0]
            at = first["at"]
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
    status = state if state in ("deleted", "ready", "pending") else "clarify"
    with query_trace() as trace:
        with step("route", mode="memory", memory_state=state):
            pass
        result = ToolResponse.ok(summary=summary, data={"status": status, **(digest or {})}).to_dict()
        with step("return", result_status=status, summary_source="memory"):
            pass
        result["meta"] = {"trace": trace, "memory": {"state": state, **metadata}}
    return result


def handle_conversation(harness, body, store, scope):
    """作用域只由宿主传入。无绑定或存储故障时仍可独立完成参数齐全的查询。"""
    params = dict(body)
    command = params.pop("memory")
    if params.get("intent") != "ops_query" or not isinstance(command, dict):
        raise ValueError("仅 ops_query 支持会话参数")
    cid, turn = command.get("conversation_id"), command.get("after_turn")
    action = next((key for key in ("delete", "digest") if command.get(key) is True), None)
    expected = {"conversation_id", "after_turn"}
    if action:
        expected.add(action)
        if set(params) != {"intent"}:
            raise ValueError("清除会话或查看摘要时不能同时发起查询")
    new = set(command) == {"new"} and command["new"] is True
    if not new and not (
        set(command) == expected
        and isinstance(cid, str)
        and re.fullmatch(r"[a-f0-9]{32}", cid)
        and type(turn) is int
        and turn > 0
    ):
        raise ValueError("请仅指定新会话，或提供会话编号与上次返回的轮次")
    result = None
    if store is not None and isinstance(scope, str) and scope.strip():
        try:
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
            with store.query(scope, cid, turn) as session:
                turn = QueryTurn()
                result = harness.handle_query(params, previous=session.previous, turn=turn)
                result["meta"]["memory"] = session.append(_record(result, session.previous, turn))
            return result
        except MemoryConflict:
            return _notice("conflict", "会话已更新，请刷新后再试。")
        except MemoryNotFound:
            return _notice("not_found", "本次会话不可续接，请新建会话并补充查询条件。")
        except MemoryUnavailable:
            pass
    if action:
        return _notice("unavailable", "会话服务不可用，未执行操作。")
    if result is None:
        result = harness.handle_query(params, previous={})
    result["meta"]["memory"] = {"state": "unavailable"}
    return result
