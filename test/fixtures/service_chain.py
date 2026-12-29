"""三项独立安装、四种组合及逐服务切换。只在私有回环手工执行，不接现场。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
import inspect
import json
import os
from pathlib import Path
from secrets import token_hex
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from test.fixtures.service_profiles import distribution, guard

if __name__ == "__main__":
    guard()

from test.fixtures import cycle_observer
from test.fixtures.cycle_observer import stamp, wait
from test.fixtures.pilot_chain import _agent, _model, _post, _round, _supply_table
from test.fixtures.pilot_install import health, wait_for
from test.test_plan_bridge import ASK, DIRECT, GENERATED, ROAD, PlanBackend, _approval, _check, _trace



def _entry():
    # 此函数和两个现有观测夹具的源码仅在临时观测器里运行。没有测试目录或源码仓导入。
    import runpy
    import sys
    from unittest.mock import Mock
    from __main__ import TimedLock, instrument, save, wait, stamp

    root = Path(os.environ["AITC_DRILL_STEP_ROOT"])
    dst = Path(sys.argv.pop(1))
    assert Path(sys.prefix) == dst / ".venv"
    assert sys.flags.safe_path and sys.flags.no_user_site and not os.getenv("PYTHONPATH")
    sys.path.insert(0, str(dst))
    from core.mcp import plans
    register, caller = plans.register_scope, plans.plan_caller

    def note(name, **fields):
        with (root / name).open("a") as stream:
            stream.write(json.dumps(dict(at=stamp(), **fields)) + "\n")

    def register_count(server, uri, current):
        def read():
            note("catalog")
            return current()
        return register(server, uri, read)

    # 仅在 E3 重启后的候选实例观察真实桥。授权内容、令牌和响应正文不落盘。
    arm = root / "revoke-after-read"
    if (root / "observe-grants").is_file():
        from core.mcp.bridge import PlanBridge
        grant, serve = PlanBridge.grant, PlanBridge.__call__
        initial = []

        def remember(bridge, token, scope):
            grant(bridge, token, scope)
            initial.append((bridge, token, scope))

        async def inspect_reply(bridge, scope, receive, send):
            if scope["type"] != "http" or not arm.exists():
                return await serve(bridge, scope, receive, send)
            statuses, sizes = [], []

            async def forward(message):
                if message["type"] == "http.response.start":
                    statuses.append(message["status"])
                elif message["type"] == "http.response.body":
                    sizes.append(len(message.get("body", b"")))
                await send(message)

            await serve(bridge, scope, receive, forward)
            if not arm.exists():
                save(root / "bridge-denial", dict(statuses=statuses, sizes=sizes))

        PlanBridge.grant, PlanBridge.__call__ = remember, inspect_reply

    def caller_count(*args, **kwargs):
        invoke = caller(*args, **kwargs)

        async def counted(name, arguments, context):
            # 实际服务端调用与 Agent 侧工具步骤分别核对，不记录认证上下文。
            expected = {"cross_id": os.environ["AITC_PLAN_BRIDGE_ROAD"]}
            note("tools", matched=name == "query_latest_plan" and arguments == expected)
            result = await invoke(name, arguments, context)
            if arm.exists():
                # 单口工具已从在用仓读完。由原桥撤权，原样交还工具结果，观察实际 HTTP 交付。
                (bridge, token, _), = initial
                bridge.revoke(token)
                save(root / "revoked", dict(at=stamp(), pid=os.getpid()))
                arm.unlink()
            return result
        return counted

    plans.register_scope, plans.plan_caller = register_count, caller_count
    from runtime import application

    assert Path(application.__file__).resolve() == dst / "runtime/application.py"
    assert Path(plans.__file__).resolve() == dst / "core/mcp/plans.py"
    factory = application.create_application

    def measured(*args, **kwargs):
        app = factory(*args, **kwargs)
        tcp = app.tcp_server
        sender, broadcast = tcp.result_sender, tcp.broadcast_once
        wh = tcp.result_warehouse
        wh._lock = TimedLock(wh._lock)
        assert callable(sender.frame_allowed)
        sender.frame_allowed = Mock(wraps=sender.frame_allowed)
        count = 0
        start = 0

        def measure():
            nonlocal count, start
            sender.frame_allowed.reset_mock()
            broadcast()
            row = wait(root / f"published{count}")
            checks = sender.frame_allowed.call_args_list
            assert len(checks) == row["frames"] and all(c.args[1] == row["batch_id"] for c in checks)
            if (root / f"restore{count}").exists():
                (bridge, token, original_scope), = initial
                grant(bridge, token, original_scope)
                save(root / "restored", dict(at=stamp(), pid=os.getpid()))
            waits = wh._lock.wait_ms[start:]
            start += len(waits)
            save(root / f"measured{count}", dict(waits=waits, permission_checks=len(checks)))
            count += 1

        tcp.broadcast_once = measure
        return app

    application.create_application = instrument(measured)
    runpy.run_module("runtime.plan_core", run_name="__main__")


def _items(path):
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _traffic_inputs(steps, config):
    """只设置隔离进程的合成输入，保留正式接收、配时、校验、入仓和发送链路。"""
    from lib.data_ANS.experience_release import _canonical_hash
    from lib.platform_timetable import compile_timetable
    from test.fixtures.cycle_observer import save
    from test.fixtures.platform_flow import LEGACY, capacity_for, config_for, timetable_for

    assert ROAD == LEGACY
    cross, programs = config_for(ROAD)
    for name, item in (("cross_info", cross), ("road_info", programs)):
        file = config / f"lib/{name}.json"
        save(file, {**json.loads(file.read_bytes()), ROAD: item})

    shared = config.parent
    timetable = shared / "datahub/runtime/controller_timetable.json"
    timetable.parent.mkdir(parents=True, exist_ok=True)
    save(timetable, compile_timetable(*timetable_for([ROAD])))
    table = capacity_for([ROAD])
    active = shared / "experience_pool/online_experience.json"
    manifest = shared / "experience_versions/active_manifest.json"
    active.parent.mkdir(exist_ok=True)
    manifest.parent.mkdir(exist_ok=True)
    save(active, table)
    save(manifest, dict(active_sha256=_canonical_hash(table),
                        seeded_point_lane_masks={f"{ROAD}/U/49": [1, 2]}))
    (steps / "observe-flow").touch(exist_ok=False)
    return dict(AITC_FLOW_ALLOCATOR_PILOT_MODE="new", AITC_FLOW_ALLOCATOR_SHADOW_ENABLED="1",
                AITC_FLOW_ALLOCATOR_PILOT_ROADS=ROAD, AITC_FLOW_ALLOCATOR_SHADOW_ROADS=ROAD,
                AITC_FLOW_ALLOCATOR_SHADOW_TABLE=str(active),
                AITC_FLOW_ALLOCATOR_SHADOW_CROSS_INFO=str(config / "lib/cross_info.json"),
                AITC_EXPERIENCE_MANIFEST=str(manifest))


def verify_traffic(row, *, partial):
    """阶段号来自同批 Core 许可与方向底数证据。原协议只投影按此顺序排列的秒数。"""
    t = row["traffic"]
    assert t["road"] == ROAD and t["batch"] == row["batch_id"]
    assert row["status"] == "published" and row["program"] == "4"
    assert row["mode"] == ("phase_service" if partial else "observed_flow")
    assert t["stages"] == ["3", "5"] and t["phases"] == ["LR", "U"]
    assert t["base"] == {"L": 50, "R": 50, "U": 35} and t["reference"] == [50, 35]
    assert t["missing"] == (["R"] if partial else [])
    assert all(type(s) is int for s in row["greens"])
    assert t["accepted"] == (2 if partial else 3)
    observed = {"L", "U"} if partial else {"L", "R", "U"}
    assert {d for d in "LRU" if t["movement_flows"].get(d, 0) > 0} == observed
    assert t["targets"] == {d: (49 if d == "U" else 35) for d in observed}
    # R 尚未上报时，共放不能跟随 L 从 50 减到 35，而 U 仍按有效经验加至 49。
    assert row["greens"] == t["candidate"] == ([50, 49] if partial else [35, 49])


@contextmanager
def _core(dst, state, *, observe_grants=False, dynamic=False):
    import shutil
    from app.config_store import FILES, SCHEDULE, validate
    from tools.phase5_probe import TimedLock

    state.mkdir()
    steps = state / "cycles"
    steps.mkdir()
    # 当前目录为空。按安装版本准备独立配置根，旧入口的相对路径不能回落到宿主工作树。
    config = state / "shared/config"
    for name in FILES:
        if (dst / name).is_file():
            (config / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(dst / name, config / name)
    shutil.copytree(dst / SCHEDULE, config / SCHEDULE)
    extra = _traffic_inputs(steps, config) if dynamic else {}
    validate(config)
    if not dynamic:
        _supply_table(steps)
    if observe_grants:
        (steps / "observe-grants").touch(exist_ok=False)
    # 不改安装文件，不加 .pth。显式载入与 -m 相同的 CLI 主入口。
    runner = state / "measure.py"
    runner.write_text("\n".join(inspect.getsource(obj) for obj in (cycle_observer, TimedLock, _entry)) + "\n_entry()\n")
    key = token_hex(32)
    # 与原对照夹具固定相同哈希种子。空白环境只给白名单，-P -s 排除工作目录与用户包。
    env = dict(PATH=os.defpath, LANG="C.UTF-8", HOME=str(state), TZ="Asia/Shanghai", PYTHONHASHSEED="37",
               OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", AITC_RUN_MODE="replay",
               AITC_DATA_ROOT=str(state / "shared"), AITC_CONFIG_ROOT=str(config),
               AITC_DRILL_STEP_ROOT=str(steps),
               AITC_TCP_HOST="127.0.0.1", AITC_HTTP_HOST="127.0.0.1", AITC_HTTP_PORT="18098",
               AITC_TCP_PORT="18099", AITC_PLAN_BRIDGE_ROAD=ROAD, AITC_CORE_READ_KEY=key,
               AITC_DECISION_INTERVAL_SECONDS="0.2", AITC_RESULT_SEND_INTERVAL_SECONDS="0.2",
               AITC_EXPERIENCE_POOL_ENABLED="0", AITC_ENABLE_CONFIG_SYNC="0", AITC_LLM_ENABLED="0",
               AITC_ENABLE_PREDICTION_SCHEDULER="0", **extra)
    cmd = [dst / ".venv/bin/python", "-P", "-s", "-B", runner, dst, "--port", "18095", "--road", ROAD]
    process = subprocess.Popen(cmd, cwd=state, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    rows = []
    try:
        def ready():
            if process.poll() is not None:
                raise RuntimeError(f"独立 Core 启动失败，退出码 {process.returncode}")
            return health(18098)
        wait_for(ready, 45)
        client = PlanBackend(port=18095, token=key)
        wait_for(client.scope)
        ref = client.scope().ref
        assert not _items(steps / "reads")
        with socket.create_connection(("127.0.0.1", 18099), timeout=10) as peer:
            def cycle():
                assert ready()
                i = len(rows)
                traffic = None
                if dynamic:
                    from test.fixtures.platform_flow import NOW, partial, passage
                    traffic = (NOW + 1, partial([ROAD])) if i == 0 else (NOW + 3, [passage(ROAD, "R", 60)])
                row = _round(steps, process.pid, peer, i, traffic=traffic)
                row.update(wait(steps / f"measured{i}"))
                assert row["index"] == i and row["waits"]
                assert row["ingress_ms"] <= row["inputs_observed_ms"] <= row["cycle_finished_ms"] <= row["received_ms"]
                assert row["writes"] == i + 1 and row["frames"] == row["sent"] == row["permission_checks"] > 0
                if dynamic:
                    verify_traffic(row, partial=i == 0)
                else:
                    assert row["program"] == (["1", "2", "2", None][i] if i < 4 else "1")
                    assert row["greens"] == ({"1": [42, 35], "2": [50, 35], None: None}[row["program"]])
                if i == 3:
                    assert row["withdrawn_batch"] == rows[2]["batch_id"]
                    assert row["reason"] == "no_matching_controller_reference"
                rows.append(row)
                assert all(len({r[k] for r in rows}) == len(rows)
                           for k in ("batch_id", "decision_trace_id", "broadcast_id"))
                return row
            yield SimpleNamespace(cycle=cycle, key=key, steps=steps, pid=process.pid, ref=ref, rows=rows)
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(65)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(5)
                raise
    # 首个异常原样上抛，正常退出时再核对返回码。
    assert process.returncode == 0
    print(json.dumps(dict(process=process.pid, core=dst.name, stopped=True, received=sum(r["sent"] for r in rows),
                          cycles=[{k: v for k, v in r.items() if k != "waits"} for r in rows],
                          lock_ms=distribution(x for r in rows for x in r["waits"]),
                          ingress_to_receive_ms=distribution(r["received_ms"] - r["ingress_ms"] for r in rows))),
          flush=True)


@contextmanager
def _stub(dst, state, key, *, port=0, mode="normal"):
    state.mkdir()
    output = state / "model.jsonl"
    cmd = [dst / ".venv/bin/python", "-I", "-B", dst / "test/fixtures/openai_stub.py",
           "--port", str(port), "--model", "demo-F", "--mode", mode, "--identity", dst.name[:10]]
    with output.open("x") as log:
        proc = subprocess.Popen(cmd, cwd=state, env=dict(PATH=os.defpath, HOME=str(state), AITC_MODEL_API_KEY=key),
                                stdout=log, stderr=subprocess.DEVNULL)
        try:
            wait_for(lambda: output.stat().st_size, seconds=8)
            actual = _items(output)[0]["port"]
            assert 1024 <= actual <= 65535 and (not port or port == actual) and proc.poll() is None
            print(json.dumps(dict(stub=dst.name, pid=proc.pid, mode=mode)), flush=True)
            yield SimpleNamespace(key=key, server_port=actual, output=output, pid=proc.pid)
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(5)


def verify_answer(row, result, evidence, *, approved):
    _check(row, result)
    tool, = [s for s in result["meta"]["trace"]["steps"] if s["name"] == "tool"]
    assert tool["tool"] == GENERATED and tool["arguments"] == {"cross_id": ROAD}
    assert tool["step_id"] and bool(tool.get("tool_call_id")) == approved
    assert evidence["count"] == 1 and evidence["road"] == ROAD
    assert evidence["batch"] == tool["batch_id"] == row["batch_id"]
    assert row["decision_trace_id"] and row["status"] == "published"
    if "traffic" in row:
        assert evidence["program"] == row["program"] and evidence["greens"] == row["greens"]


def verify_denial(result, row, read, wire, revoked_at, end):
    """即便 Agent 拒绝交付，也要核实 Core 的原 MCP 响应已拒绝且没有正文。"""
    assert wire == {"statuses": [403], "sizes": [0]}
    assert read["at"] <= revoked_at <= end and read["count"] == 1
    assert read["road"] == ROAD and read["batch"] == row["batch_id"]
    assert result["data"] == {"status": "unavailable"}
    text = json.dumps(result, ensure_ascii=False)
    assert all(value not in text for value in (
        row["batch_id"], row["decision_trace_id"], '"batch_id"', '"cross_id"', '"plan"', '"greens"', '"program"',
    ))


def _query(core, stub, token, kind, body, *, row=None, code=200, prediction=False):
    paths = [core.steps / p for p in ("catalog", "tools", "reads", "read-attempts")] + [stub.output]
    before = [len(_items(p)) for p in paths]
    start = stamp()
    result = _post(token, body, code)
    end = stamp()
    catalog, calls, reads, attempts, model = [_items(path)[i:] for path, i in zip(paths, before)]
    if (core.steps / "observe-flow").is_file():
        assert len(attempts) == len(reads)
        for attempt, read in zip(attempts, reads):
            assert attempt["scoped"] and start <= attempt["at"] <= read["at"] <= end
    # 登录前拒绝没有查询 Trace。拒绝后不允许用旧仓证据填补缺口。
    if code == 401:
        assert result["data"] == {"status": "rejected"} and not catalog + calls + reads + model
        print(json.dumps(dict(query=kind, http=code, trace=None, tool_calls=0, state="rejected")), flush=True)
        return result
    trace = _trace(result)
    assert trace["query_trace_id"] and len(model) == trace["model_usage"]["calls"] == int(prediction)
    if code != 200:
        assert result["data"] == {"status": "unavailable" if code == 503 else "rejected"}
    assert len(calls) == len(reads) == int(row is not None or kind in ("withdrawn", "revoked_after_read"))
    assert all(start <= event["at"] <= end for event in catalog + calls + reads)
    if calls:
        assert calls[0]["matched"] and calls[0]["at"] <= reads[0]["at"]
    assert sum(s.get("operation") == GENERATED for s in trace["steps"] if s["name"] == "transport") == len(calls)
    if code == 200:
        assert catalog
    if prediction:
        assert model[0]["chinese"] and not model[0]["nested"]
        _model(trace, model[0], kind == "timeout")
    if row:
        verify_answer(row, result, reads[0], approved=kind == "approval")
    if kind == "revoked_after_read":
        revoked = wait(core.steps / "revoked")
        assert revoked["pid"] == core.pid
        wire = wait(core.steps / "bridge-denial")
        verify_denial(result, core.rows[-1], reads[0], wire, revoked["at"], end)
        print(json.dumps(dict(core_pid=core.pid, revoke_ms=revoked["at"], mcp=wire,
                              query_trace_id=trace["query_trace_id"], delivered=False)), flush=True)
    if kind == "withdrawn":
        assert result["data"]["status"] == "no_match" and not result["data"].get("plan")
        assert reads[0]["count"] == 0 and reads[0]["batch"] == core.rows[-1]["batch_id"]
    print(json.dumps(dict(query=kind, core_pid=core.pid, http=code, start=start, end=end, trace=trace,
                          state=result["data"]["status"], catalog=len(catalog), tool_calls=len(calls), reads=reads,
                          tool=GENERATED if calls else None, cross_id=ROAD if calls else None, model=model,
                          decision_trace_id=row["decision_trace_id"] if row else None)), flush=True)
    return result


@contextmanager
def _login(dst, lab, core, stub):
    private = lab / ("login-" + dst.name)
    private.mkdir(exist_ok=True)
    assert core.key != stub.key

    def started(pid):
        assert len({pid, core.pid, stub.pid, os.getpid()}) == 4
        print(json.dumps(dict(agent=dst.name, pid=pid, core_pid=core.pid, stub_pid=stub.pid)), flush=True)

    with _agent(dst, private, core.key, stub, started=started) as token:
        assert token not in (core.key, stub.key)
        yield token


def _confirm_pair(core, stub, token):
    a = core.cycle()
    direct = _query(core, stub, token, "direct", DIRECT, row=a)
    pending = _query(core, stub, token, "planning", ASK, prediction=True)
    command = _approval(pending)
    b = core.cycle()
    assert a["batch_id"] != b["batch_id"] and a["program"] != b["program"]
    result = _query(core, stub, token, "approval", command, row=b)
    plan, completed = _trace(pending), _trace(result)
    traces = (_trace(direct), plan, completed)
    assert len({t["query_trace_id"] for t in traces}) == 3
    assert all(t["request_id"] for t in traces) and len({t["request_id"] for t in traces}) == 3
    assert not [s for s in plan["steps"] if s["name"] == "tool"]
    for field in ("login_ref", "authority_ref", "plan_ref", "plan_version", "session_ref"):
        assert plan[field] and plan[field] == completed[field]
    repeat = _query(core, stub, token, "duplicate", command)
    assert repeat["meta"]["memory"]["state"] == "conflict"
    assert len(_items(core.steps / "reads")) == len(_items(core.steps / "tools")) == 2
    assert len(_items(stub.output)) == 2  # 端口就绪和唯一的规划回执


def _confirm_traffic(core, stub, token):
    for i in range(2):
        row = core.cycle()
        pending = _query(core, stub, token, "planning", ASK, prediction=True)
        command = _approval(pending)
        answer = _query(core, stub, token, "approval", command, row=row)
        before, after = _trace(pending), _trace(answer)
        assert before["query_trace_id"] != after["query_trace_id"]
        assert not [s for s in before["steps"] if s["name"] == "tool"]
        for field in ("login_ref", "authority_ref", "plan_ref", "plan_version", "session_ref"):
            assert before[field] and before[field] == after[field]
        repeat = _query(core, stub, token, "duplicate", command)
        assert repeat["meta"]["memory"]["state"] == "conflict"
        assert len(_items(core.steps / "read-attempts")) == i + 1
        assert len(_items(core.steps / "reads")) == len(_items(core.steps / "tools")) == i + 1
        assert len(_items(stub.output)) == i + 2
        print(json.dumps(dict(mode=row["mode"], cross_id=ROAD, batch=row["batch_id"],
                              decision=row["decision_trace_id"], query=after["query_trace_id"],
                              result=answer["data"]["plan"], duplicate=repeat["meta"]["memory"]["state"])), flush=True)


def _live_revoke(core, stub, token):
    # 同一登录、Core 和桥。旧审批始终未消费，只有授权版本发生变化。
    client = PlanBackend(port=18095, token=core.key)
    prior = client.scope()
    assert prior.ref == core.ref and prior.tools == {GENERATED} and list(prior.roads) == [ROAD] and not prior.all_roads
    pending = _query(core, stub, token, "planning", ASK, prediction=True)
    old = _approval(pending)
    before = _trace(pending)
    root = core.steps
    (root / "revoke-after-read").touch(exist_ok=False)
    _query(core, stub, token, "revoked_after_read", DIRECT, code=503)
    _query(core, stub, token, "revoked_approval", old, code=503)
    during = core.cycle()
    _query(core, stub, token, "still_revoked", DIRECT, code=503)
    # 下一次广播完成后，按原来的一口一工具范围授权，不重启任何进程。
    (root / f"restore{len(core.rows)}").touch(exist_ok=False)
    latest = core.cycle()
    restored = wait(root / "restored")
    assert restored["pid"] == core.pid
    assert wait(root / "revoked")["at"] <= during["ingress_ms"] <= during["received_ms"] <= restored["at"]
    current = client.scope()
    assert current.revision != prior.revision and current.ref != prior.ref
    assert current.source == prior.source and current.roads == prior.roads and current.tools == prior.tools
    assert not current.all_roads
    stale = _query(core, stub, token, "stale_authority", old)
    assert stale["meta"]["memory"]["state"] == "not_found"
    proposal = _query(core, stub, token, "planning", ASK, prediction=True)
    approval = _approval(proposal)
    result = _query(core, stub, token, "approval", approval, row=latest)
    rejected, new, completed = map(_trace, (stale, proposal, result))
    assert before["login_ref"] and {t["login_ref"] for t in (rejected, new, completed)} == {before["login_ref"]}
    assert before["authority_ref"] and before["authority_ref"] != new["authority_ref"]
    assert new["authority_ref"] and rejected["authority_ref"] == new["authority_ref"] == completed["authority_ref"]
    assert new["plan_ref"] and new["plan_ref"] != before["plan_ref"] and new["plan_ref"] == completed["plan_ref"]
    repeat = _query(core, stub, token, "duplicate", approval)
    assert repeat["meta"]["memory"]["state"] == "conflict"
    print(json.dumps(dict(core_pid=core.pid, login_preserved=True, scope_rotated=True,
                          during_revoke=during["batch_id"], restored_ms=restored["at"],
                          stale_plan="not_found", accepted_batch=latest["batch_id"])), flush=True)


def _switch(lab, core_stack, model_stack, core, stub, agent, old_token, pending, select):
    # 只替换已停止的服务。每次选择前，重新核验目标收据和依赖。
    from requirements.install_service import BASE

    resumed = core.cycle()
    with _login(select("agent", BASE), lab, core, stub) as token:
        _query(core, stub, old_token, "old_credential", DIRECT, code=401)
        stale = _query(core, stub, token, "different_login", pending)
        assert stale["meta"]["memory"]["state"] == "not_found"
        _query(core, stub, token, "direct", DIRECT, row=resumed)
    assert core.cycle()["status"] == "withheld"
    after = select("agent", agent.name)
    with _login(after, lab, core, stub) as token:
        _query(core, stub, token, "withdrawn", DIRECT)
        _query(core, stub, token, "wrong_road", {**DIRECT, "cross_id": "1900002"}, code=403)
        model_stack.close()
        resumed = core.cycle()
        _query(core, stub, token, "direct", DIRECT, row=resumed)

        def replace(tag, version, mode="normal"):
            model_stack.close()
            model = select("model", version)
            return model_stack.enter_context(_stub(model, lab / tag, stub.key, port=stub.server_port, mode=mode))

        previous = replace("previous", "previous")
        cancel = _approval(_query(core, previous, token, "planning", ASK, prediction=True))
        cancel["approval"]["action"] = "cancel"
        assert _query(core, previous, token, "cancel", cancel)["data"]["status"] == "cancelled"
        malformed = replace("bad-response", "current", mode="malformed")
        reply = _query(core, malformed, token, "malformed", ASK, prediction=True)
        assert reply["data"]["status"] == "clarify" and len(_items(malformed.output)) == 2
        hung = replace("slow", "current", mode="timeout")
        with ThreadPoolExecutor(1) as worker:
            future = worker.submit(_query, core, hung, token, "timeout", ASK, prediction=True)
            wait_for(lambda: len(_items(hung.output)) > 1, seconds=6)
            during = core.cycle()
            assert not future.done() and future.result(timeout=12)["data"]["status"] == "clarify"
            assert during["status"] == "published" and during["batch_id"] != resumed["batch_id"]
        assert len(_items(hung.output)) == 2
        restored = replace("restored", "current")
        pending = _approval(_query(core, restored, token, "planning", ASK, prediction=True))
        core_stack.close()
        _query(core, restored, token, "bridge_stopped", DIRECT, code=503)
        fresh = core_stack.enter_context(_core(select("core-mcp", "current"), lab / "restarted",
                                               observe_grants=True))
        assert fresh.pid != core.pid and fresh.ref != core.ref
        # 老 Agent 仍持旧凭据。新 Core 不应向其提供新仓，更不能用旧缓存回答。
        row = fresh.cycle()
        _query(fresh, restored, token, "old_core_credential", DIRECT, code=503)
        assert row["batch_id"] not in {r["batch_id"] for r in core.rows}
        try:
            PlanBackend(port=18095, token=fresh.key).invoke_scoped(
                GENERATED, {"cross_id": ROAD}, expected_scope=core.ref)
        except (ConnectionError, PermissionError):
            pass
        else:
            raise AssertionError("新授权接受了已失效的旧数据源")
        assert not _items(fresh.steps / "tools") and not _items(fresh.steps / "reads")
        print(json.dumps(dict(core_old=core.pid, core_new=fresh.pid, source_rotated=True,
                              stale_scope="rejected", earlier_cycles=len(core.rows))), flush=True)
    with _login(after, lab, fresh, restored) as token:
        stale = _query(fresh, restored, token, "expired_login", pending)
        assert stale["meta"]["memory"]["state"] == "not_found"
        new_plan = _approval(_query(fresh, restored, token, "planning", ASK, prediction=True))
        _query(fresh, restored, token, "approval", new_plan, row=row)
        _live_revoke(fresh, restored, token)


def main(sha, wheels, previous=None, old_model_sha=None, old_model=None, *, dynamic=False):
    from requirements.install_service import BASE, activate, install

    assert sha != BASE and bool(old_model_sha) == bool(old_model) and old_model_sha != sha
    assert dynamic == (previous is None) and not (dynamic and old_model_sha)
    with TemporaryDirectory() as private:
        lab = Path(private)
        roots = {name: lab / "srv" / path for name, path in
                 (("core-mcp", "aitc-core-mcp"), ("agent", "aitc-agent"), ("model", "aitc-llm"))}
        for name, root in roots.items():
            deps = None if name == "model" else Path(wheels).resolve(strict=True)
            source, base = (old_model, old_model_sha) if name == "model" else (previous, BASE)
            if source:
                install(name, root, Path(source), base, deps)
            install(name, root, Path.cwd(), sha, deps)

        def select(service, version):
            version = {"current": sha, "previous": old_model_sha}.get(version, version)
            root = roots[service]
            activate(service, root, version)
            dst = (root / "current").resolve(strict=True)
            assert dst == root / "versions" / version
            return dst

        if dynamic:
            with (_core(select("core-mcp", sha), lab / "core", dynamic=True) as core,
                  _stub(select("model", sha), lab / "stub", token_hex(32)) as stub,
                  _login(select("agent", sha), lab, core, stub) as token):
                _confirm_traffic(core, stub, token)
            print(json.dumps(dict(sha=sha, dynamic=True, source_install=True, compiled=False, real_model=False)))
            return

        reference = None
        for i, (core_sha, agent_sha) in enumerate(((BASE, BASE), (BASE, sha), (sha, BASE), (sha, sha))):
            work = lab / f"pair{i}"
            work.mkdir()
            with ExitStack() as cs, ExitStack() as ms:
                core = cs.enter_context(_core(select("core-mcp", core_sha), work / "core"))
                agent = select("agent", agent_sha)
                stub = ms.enter_context(_stub(select("model", sha), work / "stub", token_hex(32)))
                with _login(agent, work, core, stub) as token:
                    _confirm_pair(core, stub, token)
                    if i == 3 and old_model_sha:
                        pending = _approval(_query(core, stub, token, "planning", ASK, prediction=True))
                frames = [(r["sha256"], r["frames"], r["program"], r["greens"]) for r in core.rows]
                if reference is None:
                    reference = frames
                assert frames == reference
                print(json.dumps(dict(layout="installed-source", core=core_sha, agent=agent_sha, stub=sha,
                                      pair=i, comparable_batches=len(frames),
                                      comparable_frames=sum(r["frames"] for r in core.rows), passed=True)), flush=True)
                if i == 3 and old_model_sha:
                    _switch(work, cs, ms, core, stub, agent, token, pending, select)
        print(json.dumps(dict(pairs=4, source_install=True, compiled=False, switch=bool(old_model_sha), real_model=False)))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--dynamic"]:
        main(*sys.argv[2:], dynamic=True)
    else:
        main(*sys.argv[1:])
