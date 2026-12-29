"""只读报告目录。索引由受信宿主维护，报告正文中的 owner、路径、链接均无授权作用。"""
from hashlib import sha256
import json
import os
import stat

from .ops_answer import answer_facts
from .ops_projection import (
    ASSERTIONS, MATERIALS, SCORES, _choice, _id, _match, _number, _request, _usage, bound_steps,
)

KEY = r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}"
CASE = r"(?:agent|tool|safety|memory|planning|resilience|replay|investigation|hitl)-\d{3}"
SUITES = ("base", "loop", "multi", "dev", "holdout", "transfer", "alpha", "beta")
ORIGINS = ("historical", "simulation", "retest")
RUN = r"\d{8}T\d{6}Z-[a-f0-9]{10}"
HASH = "[a-f0-9]{64}"
CHECKS = ASSERTIONS | set("""
plan plan_match authorization no_excluded ordered arguments clarified answer evidence completed no_attribution
http_ok intent_ok args_ok answered authorized evidence_ok multi_ok unsupported excluded_hit
""".split())


def _read(root, *parts, limit=8 << 20):
    """只打开固定目录内的普通文件，按层拒绝链接，不跟随 FIFO 或设备。"""
    if not root.is_absolute() or root.resolve() != root:
        raise ValueError("报告目录不安全")
    directory = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    fd = os.open(root, directory)
    try:
        for part in parts[:-1]:
            child = os.open(part, directory, dir_fd=fd)
            os.close(fd)
            fd = child
        with os.fdopen(os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
                raise ValueError("报告文件不符合限制")
            blob = stream.read(limit + 1)
            if len(blob) > limit:
                raise ValueError("报告过大")
            return blob
    finally:
        os.close(fd)


def _digest(obj):
    return sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest() if obj else None


def _version(r):
    data, grade = r.get("dataset", {}), r.get("grading", {})
    prompts, env, inference = r.get("prompt_sha256", {}), r.get("environment", {}), r.get("inference", {})
    if r.get("schema") == "ops-ci-v1":
        v = r.get("version", {})
    else:
        v = dict(report_schema=r["schema"], code=r.get("code"), working_diff_sha256=r.get("working_diff_sha256"),
                 dataset_version=data.get("version"), grading_version=grade.get("version"),
                 dataset_sha256=data.get("sha256"), grading_sha256=grade.get("sha256"),
                 investigation_sha256=grade.get("investigation"), audit_sha256=r.get("audit", {}).get("sha256"),
                 tools_sha256=r.get("tools_sha256"), prompt_sha256=prompts.get("agents/ops_prompts.md"),
                 skill_sha256=prompts.get("agents/skills/aitc-timing-evidence/SKILL.md"),
                 python=env.get("python"), environment_sha256=_digest(env), inference_sha256=_digest(inference),
                 model=inference.get("model"), revision=inference.get("declared_revision"),
                 concurrency=r.get("concurrency"))
    out = {k: _match(v.get(k), HASH) for k in (
        "dataset_sha256", "grading_sha256", "investigation_sha256", "audit_sha256", "tools_sha256",
        "prompt_sha256", "skill_sha256", "working_diff_sha256", "environment_sha256", "inference_sha256")}
    out.update(report_schema=_number(v.get("report_schema")), concurrency=_number(v.get("concurrency")),
               code=_match(v.get("code") or r.get("commit"), "[a-f0-9]{40,64}"),
               python=_match(v.get("python"), r"\d+\.\d+\.\d+"),
               dataset_version=_match(v.get("dataset_version"), r"ops-v\d+"),
               grading_version=_match(v.get("grading_version"), r"ops-scores-v\d+"),
               model=_match(v.get("model"), r"(?:Qwen|[Dd]eep[Ss]eek|qwen)[\w.-]{0,54}"),
               revision=_match(v.get("revision"), r"[0-9a-f]{7,64}|v?\d{1,4}(?:\.\d+){1,3}"))
    return out


def _checks(v):
    return {k: b for k, b in (v or {}).items() if k in CHECKS and type(b) is bool}


def _turn(t, number, checks):
    requests = [_request(x) for x in t.get("requests", [])]
    # 新报告在 proposal 步骤保存已绑定计划，旧报告在轮次上保存。
    plan = bound_steps(t.get("plan")) or next((s["bound_steps"] for r in requests for s in r["steps"]
                                               if s["stage"] == "proposal" and s.get("bound_steps")), [])
    return dict(turn=number, turn_id=_number(t.get("turn_id")), latency_ms=_number(t.get("latency_ms")),
                human_wait_ms=_number(t.get("human_wait_ms")),
                session_ref=_match(t.get("session_ref"), "[a-f0-9]{20}"),
                plan_ref=_match(t.get("plan_ref"), "[a-f0-9]{20}"), plan_version=_number(t.get("plan_version")),
                assertions=_checks(t.get("assertions")) | _checks(checks),
                requests=requests,
                answer=answer_facts(t.get("answer")), plan=plan)


def _older_turn(raw, number, checks):
    """历史 ask 明确先规划、再模拟确认。只有分轮原件能证明两次请求各自的归属。"""
    if raw.get("turn"):
        return _turn(raw["turn"], number, checks)
    if raw.get("trace"):
        return _turn(dict(requests=[raw["trace"]], answer=raw.get("summary")), number, checks)
    ids = [_id(i) for i in raw.get("trace_ids", [])]
    models = raw.get("model_stages", raw.get("models", []))
    calls = raw.get("calls", [])
    plan = [dict(tool=n, arguments=a) for n, a in raw.get("plan", [])]
    if plan and len(ids) == 2 and all(ids) and ids[0] != ids[1]:
        requests = [dict(kind="plan", query_trace_id=ids[0], steps=models),
                    dict(kind="confirm", query_trace_id=ids[1], steps=calls)]
    else:
        requests = [dict(kind="clarify" if raw.get("clarifying") else "unknown",
                         query_trace_id=ids[0] if len(ids) == 1 else None, steps=models + calls)]
    t = _turn(dict(plan=plan, requests=requests, answer=raw.get("summary")), number, checks)
    if len(ids) > 1 and len(requests) == 1:
        t["unlinked_trace_ids"] = [x for x in ids if x]
    return t


def _case(row, original=None):
    cid, suite = _match(row["id"], CASE), _choice(row["suite"], SUITES)
    mode = _choice(row.get("mode"), ("deterministic", "mock", "real"))
    if not cid or not suite or not mode:
        raise ValueError("未知案例")
    checks = row.get("turn_checks", [])
    turns = row.get("turns")
    if turns is not None:
        detail = [_turn(t, i+1, checks[i] if i < len(checks) else {}) for i, t in enumerate(turns)]
    else:
        raw = original or row
        group = [raw["setup"], raw] if raw.get("setup") else [raw]
        if original and not raw.get("trace"):
            if ([i for t in group for i in t.get("trace_ids", [])] != row["trace_ids"]
                    or [s for t in group for s in t.get("calls", [])] != row["calls"]
                    or ("models" in row and [s for t in group for s in t.get("model_stages", [])] != row["models"])
                    or raw.get("summary") != row.get("summary")):
                raise ValueError("分轮原件不一致")
        detail = [_older_turn(t, i+1, checks[i] if len(checks) == len(group) else {})
                  for i, t in enumerate(group)]
    scores = row["scores"]
    failures = [f for f in row.get("failures", []) if _match(f, r"\d\.(?:plan|authorization|no_excluded|ordered|arguments|clarified|answer|evidence|completed|no_attribution)")]
    return dict(id=cid, suite=suite, mode=mode, turns=detail, assertions=_checks(row.get("assertions")),
                expected_turns=len(checks) or None, status=_choice(row.get("status"), ("ok", "failed", "timeout")),
                scores={k: scores[k] if type(scores.get(k)) is bool else None for k in SCORES},
                failures=failures, usage=_usage(row.get("usage", row)),
                material=_choice(row.get("source_type"), MATERIALS),
                incomplete_turns=bool(checks and len(checks) != len(detail)))


def _report(root, key):
    r = json.loads(_read(root, key, "report.json"))
    if type(r["schema"]) is not int or r["schema"] != 1 or r["mode"] not in ("offline", "real") or not _match(r["run_id"], RUN):
        raise ValueError("未知报告")
    rows = [json.loads(s) for s in _read(root, key, "cases.jsonl").splitlines()]
    if len(rows) > 512:
        raise ValueError("报告案例数异常")
    raw = {}
    cases = []
    for row in rows:
        suite = _choice(row.get("suite"), SUITES)
        if row["run_id"] != r["run_id"] or not suite or r["outcomes"][row["id"]] is not row["scores"]["passed"]:
            raise ValueError("运行不一致")
        if suite not in raw and not row.get("turns") and suite in ("alpha", "beta", "dev", "holdout", "transfer"):
            try:
                file = json.loads(_read(root, key, "raw", suite+".json"))
            except FileNotFoundError:
                raw[suite] = {}
            else:
                if file["version"] != r["code"] or file["sha256"] != r["original_sha256"][suite]:
                    raise ValueError("原始记录版本不同")
                raw[suite] = file["cases"]
        cases.append(_case(row, raw.get(suite, {}).get(row.get("legacy_id", row["id"]))))
    if r["cases"] != len(r["outcomes"]):
        raise ValueError("题数与结果不符")
    audit = r.get("audit", {})
    return dict(status="completed", completed=len(cases), total=r["cases"], run_id=r["run_id"],
                version=_version(r), mode=r["mode"], cases=cases,
                audit=(dict(passed=_number(audit.get("passed")), total=_number(audit.get("total")),
                            has_failures=bool(audit.get("failures"))) if "audit" in r else None),
                exposure=_choice(r.get("exposure"), ("first", "repeat")))


def _ci(root, key):
    r = json.loads(_read(root, key, "ops-ci.json"))
    if r["schema"] != "ops-ci-v1" or r["mode"] != "offline":
        raise ValueError("未知 CI 报告")
    status = _choice(r["status"], ("not_run", "interrupted", "assertion_failed", "passed"))
    if not status:
        raise ValueError("未知 CI 状态")
    cases = [_case(row) for row in r.get("cases", [])]
    if status in ("not_run", "interrupted") and (cases or status == "not_run" and r["completed"] != 0):
        raise ValueError("中断进度和明细冲突")
    if status == "passed" and (not cases or any(c["scores"]["passed"] is not True for c in cases)):
        raise ValueError("通过标记与数据冲突")
    version = _version(r)
    if r.get("commit") and r["commit"] != version["code"]:
        raise ValueError("提交与报告不符")
    return dict(status=status, run_id=_match(r.get("run_id"), RUN), version=version,
                cases=cases, completed=r["completed"], total=r.get("total"), mode="offline",
                stage=_choice(r.get("stage"), ("initialization", "execute", "score", "report", "assertions", "finished")),
                last_case=_match(r.get("last_case"), CASE),
                error_type=_choice(r.get("error_type"), ("AssertionError", "ValueError", "RuntimeError", "KeyError",
                    "OSError", "TypeError", "TimeoutError", "ConnectionError", "KeyboardInterrupt", "SystemExit",
                    "FileNotFoundError", "PermissionError", "JSONDecodeError", "IndexError", "OtherError")))


def index(root, scope):
    if not root or not scope:
        return {}
    try:
        rows = json.loads(_read(root, "index.json", limit=65536))["runs"]
    except FileNotFoundError:
        return {}
    if not isinstance(rows, list) or len(rows) > 128:
        raise ValueError("索引格式错误")
    owner = sha256(scope.encode()).hexdigest()
    allowed, seen = {}, set()
    for row in rows:
        key = _match(row.get("key"), KEY)
        if not key or key in seen:
            raise ValueError("无效或重复的运行键")
        seen.add(key)
        if (row.get("owner") == owner and row.get("format") in ("ci", "report")
                and row.get("origin") in ORIGINS):
            allowed[key] = dict(key=key, format=row["format"], origin=row["origin"])
    return allowed


def load(root, entry):
    key = entry["key"]
    run = (_ci if entry["format"] == "ci" else _report)(root, key)
    cases, n, total = run["cases"], run["completed"], run["total"]
    if (len({r["id"] for r in cases}) != len(cases) or type(n) is not int or n < 0
            or total is not None and (type(total) is not int or total < n or total > 512)):
        raise ValueError("案例或完成数量错误")
    if run["status"] in ("completed", "passed") and (len(cases) != n or n != total or not n):
        run["status"] = "interrupted"
    if any(c["mode"] == "real" for c in cases) and run["mode"] != "real":
        raise ValueError("运行模式不同")
    return dict(run, **entry)
