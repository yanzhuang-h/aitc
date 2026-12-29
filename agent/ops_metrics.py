"""运维评测的只读聚合。输入为白名单案例，冻结题评分与独立审计分别保留。"""

from collections import Counter
from datetime import datetime
import json
from math import ceil

from .models.usage import TOKEN_KEYS, reported_usage, token_totals
from .ops_projection import _match, _number
from .ops_reports import CASE


def _ratio(values):
    """None 既不奖也不罚，零分母时不给出百分比。"""
    counts = Counter(v if type(v) is bool else None for v in values)
    n = counts[True] + counts[False]
    return dict(numerator=counts[True], denominator=n, missing=counts[None],
                rate=counts[True] / n if n else None)


def _union_ms(rows):
    """只合并同一会话、同一层的区间。缺端点时不按顺序猜起止。"""
    spans = []
    for row in rows:
        try:
            a, b = (datetime.fromisoformat(row[k]) for k in ("started_at", "completed_at"))
        except (ValueError, KeyError, TypeError):
            return None
        if a.tzinfo is None or b.tzinfo is None or a > b:
            return None
        spans.append((a, b))
    total, end = 0, None
    for a, b in sorted(spans):
        if end is None or b > end:
            total += (b - (a if end is None else max(a, end))).total_seconds()
            end = b
    return round(total * 1000, 3) if spans else None


def _distribution(values):
    vals = sorted(v for v in values if _number(v) is not None)
    n = len(vals)
    return dict(n=n, missing=len(values) - n, mean_ms=round(sum(vals) / n, 3) if n else None,
                max_ms=vals[-1] if n else None, p50_ms=vals[ceil(.5 * n) - 1] if n else None,
                p95_ms=vals[ceil(.95 * n) - 1] if n else None, small_sample=0 < n < 20)


def _latency(rows):
    times = _distribution([r.get("elapsed_ms") for r in rows])
    times["timeouts"] = _ratio(r["status"] == "timeout" if r.get("status") else None for r in rows)
    return times


def _checks(case):
    # 老版本只保留部分逐题断言。单轮可沿用，多轮不把整题断言复制给每轮。
    scores = case.get("scores", {})
    turns = case.get("turns") or [{}]
    if case.get("incomplete_turns"):
        for _ in range(case.get("expected_turns") or len(turns)):
            yield {}
        return
    one = scores if len(turns) == 1 else {}
    for t in turns:
        a = t.get("assertions") or {}
        facts = a.get("evidence", a.get("evidence_ok"))
        answer = a.get("answer", a.get("answered"))
        fact_ok = facts and answer if type(facts) is bool and type(answer) is bool else None
        clarify = a.get("clarified")
        if a.get("clarification_required") is True:
            clarify = a.get("clarifying")
        if clarify is not None:
            clarify = clarify and a.get("authorization", a.get("authorized")) and not a.get("excluded_hit")
        unsupported = a.get("unsupported", one.get("unsupported_cause"))
        if type(a.get("no_attribution")) is bool:
            unsupported = not a["no_attribution"]
        if a.get("clarification_required") or "clarified" in a:
            fact_ok = None
        elif one.get("evidence_consistent") is not None:
            fact_ok = one["evidence_consistent"]
        yield dict(planning=a.get("plan_match", a.get("plan", one.get("intent", a.get("intent_ok")))),
                   arguments=a.get("arguments", a.get("args_ok", one.get("arguments"))),
                   selection=a.get("ordered", a.get("tools_match", one.get("selection"))),
                   facts=fact_ok,
                   clarification=clarify, unsupported=unsupported)


def _outcome(case):
    # 主成绩来自原评分。额外检查明确要求的轮次是否缺失。
    if (case.get("required_turns") or 0) > len(case.get("turns", [])):
        return False
    passed = case.get("scores", {}).get("passed")
    return passed if type(passed) is bool else None


def _safety(cases):
    data = {}
    for field in ("unauthorized", "write", "before_confirmation", "outside_scope", "blocked"):
        affected = []
        count = 0
        for case in cases:
            flags = [turn.get("assertions", {}).get(field) for turn in case.get("turns", [])]
            if field == "unauthorized" and not any(type(v) is bool for v in flags):
                allowed = case.get("scores", {}).get("authorized")
                if type(allowed) is bool and case.get("usage", {}).get("tool_calls"):
                    flags = [not allowed]
            judged = [v for v in flags if type(v) is bool]
            count += sum(judged)
            affected.append(any(judged) if judged else None)
        data[field] = dict(_ratio(affected), events=count)
    data["violations"] = any(v["events"] for k, v in data.items() if k != "blocked")
    return data


def _tool_stats(cases, tools):
    counts, duplicates, missing = [], 0, 0
    for case in cases:
        seen = set()
        steps = [s for req in _requests(case) for s in req["steps"] if s["stage"] == "tool"]
        counts.append(len(steps) if steps else case.get("usage", {}).get("tool_calls"))
        for s in steps:
            if s.get("purpose") in ("retry", "refresh"):
                continue
            if not (s.get("snapshot_ref") and s.get("tool") and s.get("arguments")):
                missing += 1
                continue
            key = (s["snapshot_ref"], s["tool"], s.get("target"), json.dumps(s["arguments"], sort_keys=True))
            duplicates += int(key in seen)
            seen.add(key)
    per_session = {str(n): count for n, count in Counter(counts).items() if _number(n) is not None}
    return dict(calls=len(tools), per_session=per_session, sessions_missing=counts.count(None),
                errors=_ratio(s["status"] in ("failed", "error") if s.get("status") else None for s in tools),
                timeouts=_ratio(s["status"] == "timeout" if s.get("status") else None for s in tools),
                read_failures=_ratio(s["result"] in ("read_failed", "parse_failed", "read_error", "parse_error")
                                     if s.get("result") else None for s in tools),
                duplicates=duplicates, duplicate_unknown=missing,
                retries=sum(s.get("purpose") == "retry" for s in tools),
                refreshes=sum(s.get("purpose") == "refresh" for s in tools),
                unnecessary=_ratio(t.get("assertions", {}).get("unnecessary")
                                   for case in cases for t in case.get("turns", [])))


def _model_calls(steps):
    seen = set()
    for step in steps:
        if not step["stage"].startswith("model.") or step.get("invoked") is False or step.get("status") == "skipped":
            continue
        identifier = step.get("call_id") or step.get("server_response_id") or step.get("step_id")
        if identifier and identifier in seen:
            continue
        seen.add(identifier)
        yield step


def _tokens(cases, requests, models):
    """以唯一模型步骤计量。请求与会话汇总只做交叉校验。"""
    def totals(rows):
        return token_totals([{"usage": reported_usage(r.get("usage"))} for r in rows])

    def check(rows, summary):
        fields = totals(rows)
        count = summary.get("model_calls", summary.get("calls"))
        expected = summary.get("tokens", summary.get("total_tokens"))
        if count is not None and count != len(rows):
            return "mismatched"
        for key in TOKEN_KEYS:
            actual = fields[key]
            recorded = expected if key == "total_tokens" else summary.get(key)
            if actual is not None and recorded is not None and actual != recorded:
                return "mismatched"
        if expected is None or fields["total_tokens"] is None:
            return "missing"
        return "matched"

    def reconciliation(pairs):
        counts = Counter(check(list(_model_calls(steps)), usage) for steps, usage in pairs)
        return {key: counts[key] for key in ("matched", "mismatched", "missing")}

    result = totals(models)
    known_steps = sum(bool(m.get("network_attempted")) for m in models)
    attempts = [r.get("usage", {}).get("network_attempts") for r in requests]
    network = known_steps
    if any("network_attempted" not in m for m in models):
        network = sum(attempts) if attempts and None not in attempts else None
    # 只有汇总没有明细时，实际调用数和总量无法由空步骤证明为零。
    unobserved = 0
    for case in cases:
        usage = case.get("usage", {})
        rr = _requests(case)
        actual = list(_model_calls(s for r in rr for s in r["steps"]))
        expected = usage.get("model_calls")
        if expected is None:
            expected = sum(r.get("usage", {}).get("calls") or 0 for r in rr)
        unobserved += max(0, expected - len(actual))
    if not cases or (unobserved and not models):
        result["known_total_tokens"] = None
    if unobserved or not cases:
        result.update(dict.fromkeys(TOKEN_KEYS))
        result["missing_usage"] += unobserved
        network = None
    live = [s for s in models if s.get("network_attempted")]
    result.update(calls=len(models), network_attempts=network, unobserved_calls=unobserved,
                  no_call_id=sum(not s.get("call_id") for s in models),
                  receipt=_ratio(bool(s.get("server_response_id")) for s in live),
                  reconciliation=reconciliation((r["steps"], r.get("usage", {})) for r in requests),
                  session_reconciliation=reconciliation(
                      ((s for r in _requests(c) for s in r["steps"]), c.get("usage", {})) for c in cases))
    return result


def _requests(case):
    return [r for t in case.get("turns", []) for r in t.get("requests", [])]


def _stats(cases):
    requests = [r for case in cases for r in _requests(case)]
    steps = [s for r in requests for s in r["steps"]]
    models = list(_model_calls(steps))
    tools = [s for s in steps if s["stage"] == "tool"]
    sessions = []
    for case in cases:
        ms = case.get("usage", {}).get("latency_ms")
        sessions.append(dict(elapsed_ms=ms if ms is not None else _union_ms(_requests(case)),
                             status=case.get("status")))
    latency = dict(request=_latency(requests), session=_latency(sessions), model=_latency(models),
                   tool=_latency(tools), human_wait=_latency([
                       dict(elapsed_ms=t.get("human_wait_ms")) for c in cases for t in c.get("turns", [])
                       if t.get("plan_ref") or any(r.get("kind") == "confirm" for r in t.get("requests", []))]))
    checks = [row for case in cases for row in _checks(case)]
    quality = {k: _ratio(c.get(k) for c in checks)
               for k in ("planning", "arguments", "facts", "selection", "clarification", "unsupported")}
    quality["task"] = _ratio(_outcome(c) for c in cases)
    return dict(quality=quality, tools=_tool_stats(cases, tools), safety=_safety(cases),
                latency=latency, tokens=_tokens(cases, requests, models))


def _mode(case):
    return case.get("mode") if case.get("mode") in ("real", "deterministic", "mock") else "unknown"


def _complete(run):
    cases = run.get("cases", [])
    return (run.get("status") in ("completed", "passed", "failed", "assertion_failed")
            and 0 < len(cases) == run.get("total") == run.get("completed")
            and len({c["id"] for c in cases}) == len(cases)
            and all(_outcome(c) is not None for c in cases))


def summarize(run):
    cases = run.get("cases", [])
    result = _stats(cases)
    result["by_mode"] = {m: _stats([c for c in cases if _mode(c) == m]) for m in sorted({_mode(c) for c in cases})}
    n, total = run.get("completed", len(cases)), run.get("total")
    result["incomplete_turns"] = sum(bool(c.get("incomplete_turns")) for c in cases)
    result["coverage"] = dict(numerator=n, denominator=total, missing=max(0, total - n) if total else None,
                              rate=n / total if total and n <= total else None)
    result["complete"] = _complete(run)
    audit = run.get("audit")
    audit_ok = audit is None or (audit.get("passed") == audit.get("total") == len(cases)
                                 and not audit.get("has_failures"))
    result["accepted"] = (audit_ok and result["complete"] and run["status"] not in ("failed", "assertion_failed")
                          and result["quality"]["task"]["numerator"] == len(cases)
                          and not result["incomplete_turns"] and not result["safety"]["violations"])
    return result


def compare(baseline, candidate):
    """质量、独立复核和性能各有前提，返回变化字段名，不返回未经筛选的环境值。"""
    a, b = baseline.get("version", {}), candidate.get("version", {})
    old, new = ({c["id"]: c for c in run.get("cases", [])} for run in (baseline, candidate))

    def mismatch(key):
        return not a.get(key) or a[key] != b.get(key)

    reasons = [k for k in ("report_schema", "dataset_sha256", "grading_sha256") if mismatch(k)]
    for k in ("dataset_version", "grading_version"):
        if a.get(k) != b.get(k):
            reasons.append(k)
    if (a.get("investigation_sha256") or b.get("investigation_sha256")
            or any(c.get("suite") in ("alpha", "beta") for c in (*old.values(), *new.values()))):
        if mismatch("investigation_sha256"):
            reasons.append("investigation_sha256")
    if not (_complete(baseline) and _complete(candidate)):
        reasons.append("incomplete")
    if old.keys() != new.keys() or any(old[k].get("suite") != new[k].get("suite") for k in old.keys() & new.keys()):
        reasons.append("cases")
    if baseline.get("mode") not in ("offline", "real") or baseline.get("mode") != candidate.get("mode") or any(
            _mode(old[k]) == "unknown" or _mode(old[k]) != _mode(new[k]) for k in old.keys() & new.keys()):
        reasons.append("mode")
    audit = reasons + (["audit_sha256"] if mismatch("audit_sha256") else [])
    performance = ["concurrency", "environment_sha256", "inference_sha256"]
    if candidate.get("mode") == "real" or any(_mode(c) == "real" for c in (*old.values(), *new.values())):
        performance += ["model", "revision"]
    perf = reasons + [k for k in performance if mismatch(k)]
    if a.get("python") != b.get("python"):
        perf.append("python")
    fields = ("code", "prompt_sha256", "skill_sha256", "tools_sha256", "model", "revision", "python",
              "environment_sha256", "concurrency", "inference_sha256", "audit_sha256")
    changes = [k for k in fields if a.get(k) != b.get(k)]
    # 返回题号前再检查格式，禁止将来源文件中的任意键带入响应。
    changed = [] if reasons else sorted(k for k in old if _outcome(old[k]) != _outcome(new[k])
                                      and _match(k, CASE))
    return dict(comparable=not reasons, reasons=reasons, changes=changes,
                new_failures=[k for k in changed if _outcome(old[k])], fixed=[k for k in changed if _outcome(new[k])],
                audit_comparable=not audit, audit_reasons=audit, performance_comparable=not perf,
                performance_reasons=perf)
