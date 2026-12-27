"""读写统一的调查证据白名单。仅含结构字段，可重复过滤已有脱敏产物。"""

from hashlib import sha256
from math import isfinite
import re

MATERIALS = ("real_redacted", "engineered", "synthetic")
SCORES = ("http_ok", "intent", "arguments", "selection", "tools_ok", "evidence_available",
          "evidence_consistent", "authorized", "resilience", "passed", "unsupported_cause")
ASSERTIONS = set("""
plan_match http_ok intent_ok args_ok answered authorized evidence_ok multi_ok clarifying clarification_required
excluded_hit tools_match before_confirmation outside_scope unauthorized write blocked unnecessary unsupported
conclusion endpoint cross_id date time stop_after_send send_source expected_tool summary_completed
single_tool stage_sequence preserved_raw_result no_model no_unsupported_cause tool_sequence same_scope
grounded_answer same_time same_batch result_batch retained_evidence completion tool_results model_stages
model_end model_choices model_turns at batch_id batch_replay.status candidate.allocated_phase_times
candidate.empty_experience candidate.held_phase_indexes candidate.observed candidate.reference_cycle_count
candidate.reference_phase_times candidate.selected controller_execution~ decision decision.published
decision.published.greens decision.published.program decision.status decision.trace_id files_checked.send.error
files_checked.send.invalid_lines files_checked.send.matches files_checked.send.state files_checked.send.verified_matches
files_checked.shadow.state files_checked.trace.state needed~ platform_reported_greens reasons reasons~ replay.status
rounds.1.batch_id send_association send_records_total sent sent.0.at sent.0.batch_id sent.0.greens sent.0.program
sent.0.records sent.0.source_override sent.1.greens sent_timing_matches_published sources.candidate sources.decision
""".split())
STAGES = {"transport", "model.select", "model.summary", "model.review", "model.plan", "tool", "approval", "route", "return",
          "archive_lookup", "proposal", "specialist", "learning.evidence", "flow_lookup",
          "batch_link", "candidate_replay", "batch_replay_check"}
RESULTS = set(("ok failed skipped timeout error partial sent located matched included excluded unknown "
               "published latest missing_evidence clarify no_match file_missing unavailable ambiguous "
               "multiple_batches invalid read_error parse_error confirmation_required rejected read_failed "
               "parse_failed missing expired cancelled current_code_candidate_only not_applicable pending "
               "conflict unverified ready deleted not_found").split())
TYPES = {"flow", "extend", "send", "queue", "stage", "radar", "tcp", "http"}
NUMBERS = ("known_total_tokens", "total_tokens", "prompt_tokens", "completion_tokens", "missing_usage",
           "calls", "network_attempts", "tokens", "known_tokens", "latency_ms", "elapsed_ms",
           "tool_calls", "model_calls", "confirmations", "clarifications")


def _match(value, pattern):
    return value if isinstance(value, str) and re.fullmatch(pattern, value, re.ASCII) else None


def _number(value):
    return value if type(value) in (float, int) and 0 <= value < 2**53 and isfinite(value) else None


def _usage(data):
    return {k: _number(data[k]) for k in NUMBERS if isinstance(data, dict) and k in data}


def _id(value):
    return _match(value, r"[a-f0-9]{32}")


def _link(value):
    # 会话、确认和业务批次只能在脱敏产物内关联，不输出可重用的原值。
    if isinstance(value, str) and value:
        return sha256(value.encode()).hexdigest()[:20]


def _args(data):
    if not isinstance(data, dict):
        return {}
    fields = {"cross_id": r"\d{7}", "date": r"\d{4}-\d\d-\d\d", "time": r"\d\d:\d\d(?::\d\d)?",
              "archive_end": r"\d{4}-\d\d-\d\d"}
    result = {k: _match(data[k], regex) for k, regex in fields.items() if k in data}
    if isinstance(data.get("kind"), str) and data["kind"] in TYPES:
        result["kind"] = data["kind"]
    if type(data.get("all_roads")) is bool:
        result["all_roads"] = data["all_roads"]
    for k in ("batch_id", "observation_id", "review_id"):
        if ref := _link(data.get(k)) or _match(data.get(k + "_ref"), r"[0-9a-f]{20}"):
            result[k + "_ref"] = ref
    return result


def _refs(sources):
    """只认业务文件名及行号。路径可能出现在审计字典的键上。"""
    names = set()

    def walk(obj):
        if isinstance(obj, dict):
            for key, value in obj.items():
                walk(key)
                walk(value)
        elif isinstance(obj, list):
            for value in obj:
                walk(value)
        elif isinstance(obj, str):
            base = obj.replace("\\", "/").rsplit("/", 1)[-1]
            if _match(base, r"(?:(?:flow_time_allocator_|decision_trace_)?\d{4}-\d\d-\d\d"
                            r"(?:_(?:send|flow|extend|queue|stage|trace|decision))?\.(?:txt|jsonl|json)"
                            r"(?:#L[1-9]\d{0,11})?|server\.log|result_warehouse)"):
                names.add(base)
    walk(sources)
    return sorted(names)[:24]


_ID_KINDS = ("recorded", "not_generated", "not_applicable", "redacted", "not_collected")
_KINDS = ("plan", "clarify", "confirm", "execute", "direct", "modify", "cancel", "resume", "unknown")
_TIME = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)"
_FAILURES = ("timeout", "skipped", "failed", "read_failed", "parse_failed", "error", "rejected",
             "evidence_scope_mismatch", "invalid_json", "invalid_object", "invalid_action",
             "multiple_actions", "invalid_use_summary", "unexpected_field", "invalid_order", "invalid_next",
             "invalid_summary_selection", "unknown_or_unclear_tool", "CircuitOpen", "ValueError",
             "OSError", "RuntimeError", "TimeoutError", "ModelTimeoutError", "ModelUnavailableError",
             "ConnectionError", "PermissionError", "TypeError", "KeyError", "FileNotFoundError")


def _choice(value, choices):
    if isinstance(value, str) and value in choices:
        return value


def _timing(row):
    return dict(started_at=_match(row.get("started_at"), _TIME),
                completed_at=_match(row.get("completed_at"), _TIME),
                elapsed_ms=_number(row.get("elapsed_ms")))


def _names(raw):
    from agents.ops_routing import DIAGNOSTICS
    if isinstance(raw, list):
        return [s for s in raw if _choice(s, DIAGNOSTICS)]


def bound_steps(steps):
    """将主机绑定的计划参数与最终调用实参分开，隐去批次等内部标识。"""
    from agents.ops_routing import DIAGNOSTICS
    if not isinstance(steps, list):
        return []
    return [dict(tool=s["tool"], arguments=_args(s.get("arguments")),
                 depends_on=_names(s.get("depends_on")) or [])
            for s in steps if isinstance(s, dict) and _choice(s.get("tool"), DIAGNOSTICS)]


def result_facts(data):
    """仅从工具实际返回的单条事实提取，绝不从回答补填。"""
    if not isinstance(data, dict):
        return {}
    sent = data.get("sent")
    if isinstance(sent, list):
        if len(sent) != 1 or not isinstance(sent[0], dict):
            return {}
        data = sent[0]
    if isinstance(data.get("report"), dict):
        data = data["report"]
    plan = data["plan"] if isinstance(data.get("plan"), dict) else data
    out = {}
    if at := _match(data.get("at") or data.get("received_at"), _TIME):
        out["at"] = at
    if (number := plan.get("program")) is not None:
        if type(number) is int and 0 <= number < 10**6 or _match(number, r"\d{1,6}"):
            out["program"] = number
    greens = plan.get("greens")
    if isinstance(greens, list) and 1 <= len(greens) <= 10 and all(type(i) is int and 0 <= i < 86400 for i in greens):
        out["greens"] = greens.copy()
    return out


def _step(item):
    from agents.ops_routing import DIAGNOSTICS
    from agent.models.usage import safe_response_id

    name = _choice(item.get("name") or item.get("stage"), STAGES)
    if not name:
        return {}
    status = _choice(item.get("status"), RESULTS)
    out = dict(stage=name, status=status, step_id=_id(item.get("step_id")),
               parent_step_id=_id(item.get("parent_step_id")), **_timing(item))
    if name == "transport":
        out.update(transport=_choice(item.get("transport"), {"mcp_http"}),
                   operation=_choice(item.get("operation"), {"scope", "query_latest_plan"}),
                   source=_choice(item.get("source"), {"read_scope", "result_warehouse"}),
                   execution=_choice(item.get("execution"), {"core"}),
                   contract=_choice(item.get("contract"), {"plan-v1"}),
                   scope_ref=_link(item.get("scope_ref")))
        return out
    kind = item.get("result_status", item.get("result"))
    result = _choice(kind, RESULTS)
    if result:
        out["result"] = result
    if status in ("timeout", "failed", "rejected", "skipped"):
        failure = item.get("failure_type") or item.get("action_error") or item.get("error")
        out["failure_type"] = _choice(failure, _FAILURES) or _choice(result, _FAILURES) or status
    if name == "specialist":
        # 父步骤只关联证据和复核结论，用量由子步骤 model.review 记录。
        out.update(role=_choice(item.get("role"), ("SingleIntersectionAgent",)),
                   tool=_choice(item.get("tool"), ("query_latest_plan",)),
                   evidence_ref=_match(item.get("evidence_ref"), r"[a-f0-9]{32}/[a-f0-9]{32}"),
                   scope_ref=_match(item.get("scope_ref"), r"[a-f0-9]{64}"),
                   review_status=_choice(item.get("review_status"), (
                       "completed", "disabled", "not_applicable", "scope", "budget",
                       "unavailable", "timeout", "invalid", "expired")))
        if status == "ok" and out["review_status"] == "completed":
            out["verdict"] = _choice(item.get("verdict"), ("consistent", "insufficient", "conflict"))
        return out
    if tool := _choice(item.get("tool"), DIAGNOSTICS):
        out["tool"] = tool
    for key in ("goals", "excluded", "conditional"):
        if isinstance(item.get(key), list):
            out[key] = _names(item[key])
    if name in ("proposal", "approval") and "bound_steps" in item:
        out["bound_steps"] = bound_steps(item["bound_steps"])
    if name == "route" and (mode := _choice(item.get("mode"), _KINDS + ("agent_loop", "memory", "confirmed"))):
        out["mode"] = mode
    if name == "tool":
        out.update(arguments=_args(item.get("arguments")), evidence=_refs(item.get("sources", item.get("evidence"))),
                   batch_ref=_link(item.get("batch_id")) or _match(item.get("batch_ref"), r"[0-9a-f]{20}"),
                   decision_ref=_link(item.get("decision_trace_id")) or _match(item.get("decision_ref"), r"[0-9a-f]{20}"),
                   result_facts=result_facts(item.get("result_facts")),
                   purpose=_choice(item.get("purpose"), ("retry", "refresh")),
                   snapshot_ref=_match(item.get("snapshot_ref"), r"[0-9a-f]{64}"),
                   result_state="recorded" if result else "redacted" if kind is not None else
                   _choice(item.get("result_state"), _ID_KINDS[1:]) or "not_collected",
                   source=_choice(item.get("source"), ("registry",)),
                   execution=_choice(item.get("execution"), ("local", "backend", "custom")))
    if name.startswith("model."):
        out.update(reference=_choice(item.get("reference"), ("new", "road", "cutoff", "round", "window",
                                                         "choice", "pending", "continue", "previous")),
                   usage=_usage(item.get("usage")),
                   prompt_sha256=_match(item.get("prompt_sha256"), "[0-9a-f]{64}"))
        for k in ("invoked", "network_attempted", "probe"):
            if type(item.get(k)) is bool:
                out[k] = item[k]
        for k, options in (("role", ("primary", "backup")), ("action", ("next", "order", "use_summary")),
                           ("issue", ("unclear", "conflict", "write", "scope")),
                           ("degradation", ("try_backup", "clarify", "use_tool_result"))):
            if value := _choice(item.get(k), options):
                out[k] = value
        if "proposed_arguments" in item:
            out["proposed_arguments"] = _args(item["proposed_arguments"])
        if _match(item.get("model"), r"(?:Qwen|qwen|deepseek|DeepSeek|stub)[-._a-zA-Z0-9]{0,48}"):
            out["model"] = item["model"]
        if type(item.get("http_status")) is int and 100 <= item["http_status"] <= 599:
            out["http_status"] = item["http_status"]
    if name == "tool" or name.startswith("model."):
        states = item.get("id_status")
        out["id_status"] = {}
        # 只有写入当时明确记录了“未生成”才可下此结论。旧包中无值一律标采集缺失。
        for key in ("tool_call_id", "decision_trace_id") if name == "tool" else ("call_id", "server_response_id"):
            raw = item.get(key)
            value = safe_response_id(raw) if key == "server_response_id" else _id(raw)
            state = _choice(states.get(key), _ID_KINDS[1:]) if isinstance(states, dict) else None
            out[key] = value
            out["id_status"][key] = "recorded" if value else "redacted" if raw is not None else state or (
                "redacted" if key == "decision_trace_id" and out.get("decision_ref") else "not_collected")
    for key in ("planned_from", "resumed_from"):
        if value := _id(item.get(key)):
            out[key] = value
    return out


def _request(trace):
    steps = [_step(s) for s in (trace.get("steps") or []) if isinstance(s, dict)]
    return dict(query_trace_id=_id(trace.get("query_trace_id")), kind=_choice(trace.get("kind"), _KINDS) or "unknown",
                status=_choice(trace.get("status"), RESULTS),
                turn_id=_number(trace.get("turn_id")), plan_ref=_match(trace.get("plan_ref"), r"[a-f0-9]{20}"),
                plan_version=_number(trace.get("plan_version")), usage=_usage(trace.get("model_usage", trace.get("usage"))),
                steps=[s for s in steps if s], **_timing(trace))


def turn_record(traces, memory, approval, number):
    """轮次序号与服务端会话游标分开。单轮确认可以有两个 HTTP 请求。"""
    first = traces[0] if traces else {}
    return dict(turn=number, turn_id=_number(first.get("turn_id")),
                session_ref=_link(memory.get("conversation_id")) or _match(first.get("session_ref"), r"[a-f0-9]{20}"),
                plan_ref=_link(approval.get("plan_id")) or _match(first.get("plan_ref"), r"[a-f0-9]{20}"),
                plan_version=_number(approval.get("version", first.get("plan_version"))),
                requests=[_request(t) for t in traces])
