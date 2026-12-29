"""测试机隔离演练。python -B -m test.fixtures.pilot_chain SHA WHEELS

先在私有网络命名空间内进入已核验 SHA 的干净导出，使用非特权用户，开启 lo。
仅 HTTP 模型桩，不能指定真实模型、业务地址、共享目录或登录凭据。
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from hashlib import sha256
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
from secrets import token_hex
from select import select
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread

from test.fixtures.cycle_observer import save, stamp, wait


def prepare(version, env, mode):
    root = version.parent / mode
    root.mkdir()
    env["AITC_DRILL_STEP_ROOT"] = str(root)
    if mode != "default":
        return
    env.update(AITC_DECISION_INTERVAL_SECONDS="0.2", AITC_RESULT_SEND_INTERVAL_SECONDS="0.2", PYTHONHASHSEED="37")
    # 只改临时副本的工厂绑定。入口脚本、Server、主循环、决策和 TCP 广播照常运行。
    shutil.copyfile(Path(__file__).with_name("cycle_observer.py"), version / "_cycle_observer.py")
    with (version / "runtime/__init__.py").open("a") as out:
        out.write("\nfrom _cycle_observer import instrument\ncreate_application = instrument(create_application)\n")


def _supply_table(root):
    # 首次启动必须面对空 shared。等原预检和启动完成，再在首批前模拟平台表到达。
    shared = root.parent / "shared"
    from tools.phase5_probe import ROAD, _timetable
    table = json.loads(_timetable(root).read_text())
    rows = table["roads"][ROAD]
    rows[1]["end"] = "08:33"
    rows.append({**rows[0], "start": "08:34", "end": "24:00"})
    path = shared / "datahub/runtime/controller_timetable.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    assert not path.exists()
    save(path, table)


def _round(root, pid, client, i, *, traffic=None):
    from test.fixtures.v2_acceptance import source_payloads
    from test.fixtures.v2_baseline_controller import FIXED_TIME

    now = FIXED_TIME + 40 + i * 50 if traffic is None else traffic[0]
    save(root / f"clock{i}", now)
    assert wait(root / f"ready{i}") == pid
    flow, queue, radar = (p[2] for p in source_payloads(now))
    flow.update(jtll_ddbh="110149", ycsb_xsfx="1B", ycsb_cdbh="1")
    radar["speed"] += i
    started = stamp()
    payloads = [flow, queue] if traffic is None else [*traffic[1], queue]
    client.sendall((json.dumps(payloads) + "\n").encode())
    with closing(HTTPConnection("127.0.0.1", 18098, timeout=4)) as http:
        http.request("POST", "/", json.dumps(radar), {"Content-Type": "application/json"})
        response = http.getresponse()
        assert response.status == 200 and response.read()
    row = wait(root / f"published{i}")
    digest, count = sha256(), 0
    while count < row["frames"]:
        chunk = client.recv(65536)
        assert chunk
        count += chunk.count(b"\n")
        digest.update(chunk)
    end = stamp()
    row.update(wait(root / f"sent{i}"), ingress_ms=started, received_ms=end)
    assert row["sha256"] == digest.hexdigest(), (i, row["frames"], count)
    assert not select([client], [], [], 0.03)[0]
    return row


class Delay:
    """HTTP 桩已收到请求，阻塞响应直到 Agent 先超时。"""
    def __init__(self):
        self.entered, self.release, self.finished = Event(), Event(), Event()

    def wait(self, _):
        self.at = stamp()
        self.entered.set()
        self.release.wait(24)
        self.finished.set()


@contextmanager
def _agent(dst, root, core_key, stub, *, started=None):
    from test.fixtures.pilot_install import health, wait_for

    token = token_hex(32)
    env = dict(HOME=str(root), PATH=os.defpath, LANG="C.UTF-8", OPENBLAS_NUM_THREADS="1",
               AITC_CORE_READ_KEY=core_key, AITC_AGENT_SESSION_KEY=token, AITC_MODEL_API_KEY=stub.key,
               AITC_MODEL_NAME="demo-F", AITC_MODEL_BASE_URL=f"http://127.0.0.1:{stub.server_port}/v1",
               AITC_LLM_TIMEOUT_SECONDS="8", AITC_OPS_PLAN_FORMAT="json_schema")
    cmd = [dst / ".venv/bin/python", "-B", "-m", "agents.plan_cli", "--qwen", "--core-port", "18095",
           "--port", "18096", "--memory", root / "memory.db"]
    with (root / "cli.log").open("w") as log:
        proc = subprocess.Popen(cmd, cwd=dst, env=env, stdout=log, stderr=log)
        try:
            wait_for(lambda: health(18096), seconds=25)
            assert proc.poll() is None
            if started is not None:
                started(proc.pid)
            yield token
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(8)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            assert proc.returncode == 0


def _post(token, body, expected=200):
    with closing(HTTPConnection("127.0.0.1", 18096, timeout=22)) as http:
        http.request("POST", "/api/agent/query", json.dumps(body),
                     {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        response = http.getresponse()
        assert response.status == expected, response.status
        return json.load(response)


def _model(trace, receipt, timeout):
    from test.test_plan_cli_model import USAGE

    step, = [s for s in trace["steps"] if s["name"] == "model.select"]
    assert receipt["authorized"] and receipt["path"] == "/v1/chat/completions"
    assert receipt["thinking"] is False and receipt["schema"] == "json_schema"
    assert step["network_attempted"] and step["model"] == receipt["model"] == "demo-F"
    assert step["call_id"] and step["call_id"] == receipt["call_id"]
    assert step.get("server_response_id") == receipt["response_id"]
    assert bool(receipt["response_id"]) != timeout
    if timeout:
        assert step["status"] == "timeout"
    expected = {} if timeout else USAGE
    assert (step.get("usage") or {}) == expected
    usage = trace["model_usage"]
    assert usage["calls"] == usage["network_attempts"] == 1
    assert usage["missing_usage"] == int(timeout) and usage["known_total_tokens"] == expected.get("total_tokens")
    assert all(usage[k] == expected.get(k) for k in USAGE)


def _exercise(root, pid, key, mode, *, dst, stub):
    from test.fixtures.pilot_install import health
    from test.test_plan_bridge import ASK, DIRECT, ROAD, _approval, _check, _trace

    def reads():
        path = root / "reads"
        return [json.loads(s) for s in path.read_text().splitlines()] if path.exists() else []

    if mode == "default":
        _supply_table(root)
    initial, rows, queries = reads(), [], []
    # 原交接夹具在 enabled 下主动读仓一次，此处单列，不计入用户确认。
    assert len(initial) == int(mode == "enabled")

    def query(kind, body, status=200):
        start = stamp()
        result = _post(token, body, status)
        t = _trace(result)
        assert t["query_trace_id"]
        if kind not in ("planning", "timeout"):
            assert t["model_usage"]["calls"] == 0
        queries.append(dict(kind=kind, start=start, end=stamp(), http=status,
                            status=result["data"]["status"], trace=t, reads=len(reads()) - len(initial)))
        return result

    with socket.create_connection(("127.0.0.1", 18099), timeout=10) as client:
        def cycle():
            rows.append(_round(root, pid, client, len(rows)))
            return rows[-1]

        with _agent(dst, root, key, stub) as token:
            first = cycle()
            if mode != "enabled":
                assert query("bridge_unavailable", DIRECT, 503)["data"]["status"] == "unavailable"
                for _ in range(3):
                    cycle()
                assert reads() == initial and not stub.rows
            else:
                proposal = query("planning", ASK)
                approval = _approval(proposal)
                _model(queries[0]["trace"], stub.rows[0], False)
                assert reads() == initial
                second = cycle()
                assert first["batch_id"] != second["batch_id"] and first["program"] != second["program"]
                _check(second, query("approval", approval))
                assert queries[0]["trace"]["plan_ref"]
                assert queries[0]["trace"]["plan_ref"] == queries[1]["trace"]["plan_ref"]
                _check(second, query("direct", DIRECT))
                assert len(stub.rows) == 1
                stub.mode = "timeout"
                with ThreadPoolExecutor(1) as pool:
                    pending = pool.submit(query, "timeout", ASK)
                    try:
                        assert stub.stop.entered.wait(6)
                        fault = cycle()
                        assert not pending.done() and not stub.stop.finished.is_set()
                        assert pending.result(timeout=12)["data"]["status"] == "clarify"
                        queries[-1].update(stub_entered_ms=stub.stop.at, release_ms=stamp())
                        assert not stub.stop.finished.is_set()
                        assert stub.stop.at < fault["ingress_ms"] <= fault["received_ms"] < queries[-1]["end"]
                    finally:
                        stub.stop.release.set()
                _model(queries[-1]["trace"], stub.rows[1], True)
                withdrawn = cycle()
                missing = query("withdrawn", DIRECT)
                assert missing["data"]["status"] == "no_match"
                assert missing["data"].get("batch_id") is None and missing["data"].get("plan") is None
                assert withdrawn["status"] == "withheld" and len(stub.rows) == 2, withdrawn
        exited = stamp()
        cycle()
        assert health(18098)
    user_reads = reads()[len(initial):]
    from models.usage import token_totals
    from test.test_plan_cli_model import USAGE
    # 演练的汇总只取单次推理步骤，每轮自带的 model_usage 单独校对。
    steps = [s for q in queries for s in q["trace"]["steps"] if s["name"].startswith("model.") and s.get("invoked")]
    totals = token_totals(steps)
    assert len(steps) == len(stub.rows)
    if mode == "enabled":
        assert totals["total_tokens"] is None and totals["known_total_tokens"] == USAGE["total_tokens"]
    receipt_fields = ("model", "call_id", "response_id", "authorized", "path", "thinking", "schema")
    receipts = [{k: r[k] for k in receipt_fields} for r in stub.rows]
    report = dict(mode=mode, cross_id=ROAD, cycles=rows, startup_reads=len(initial), usage=totals,
                  agent_stopped_ms=exited, reads=user_reads, queries=queries, receipts=receipts)
    try:
        verify(report)
    except AssertionError:
        print(json.dumps(dict(report, verified=False), allow_nan=False), flush=True)
        raise
    print(json.dumps(dict(report, verified=True), allow_nan=False), flush=True)
    return [row["sha256"] for row in rows]


def verify(report):
    """跨进程关联及计量不变量，供实测和反例共同使用。"""
    cycles, queries = report["cycles"], report["queries"]
    assert [r["program"] for r in cycles] == ["1", "2", "2", None, "1"]
    assert [r["greens"] for r in cycles] == [[42, 35], [50, 35], [50, 35], None, [42, 35]]
    assert cycles[3]["reason"] == "no_matching_controller_reference"
    assert cycles[3]["withdrawn_batch"] == cycles[2]["batch_id"]
    assert [r["status"] for r in cycles] == ["published"] * 3 + ["withheld", "published"]
    for key in ("batch_id", "decision_trace_id", "broadcast_id"):
        assert all(r[key] for r in cycles) and len({r[key] for r in cycles}) == len(cycles)
    for i, row in enumerate(cycles):
        assert row["writes"] == i + 1 and row["frames"] == row["sent"] > 0
        assert row["ingress_ms"] <= row["inputs_observed_ms"] <= row["cycle_finished_ms"] <= row["received_ms"]
    assert cycles[3]["received_ms"] <= report["agent_stopped_ms"] <= cycles[4]["ingress_ms"]
    if report["mode"] != "enabled":
        assert not report["reads"] and not report["receipts"]
        assert len(queries) == 1 and queries[0]["http"] == 503 and queries[0]["end"] < cycles[1]["ingress_ms"]
        return
    assert [q["kind"] for q in queries] == ["planning", "approval", "direct", "timeout", "withdrawn"]
    assert [q["reads"] for q in queries] == [0, 1, 2, 2, 3]
    assert [q["status"] for q in queries] == ["confirmation_required", "published", "published", "clarify", "no_match"]
    held = queries[3]
    assert held["stub_entered_ms"] <= cycles[2]["ingress_ms"] <= cycles[2]["received_ms"] < held["end"]
    assert held["end"] <= held["release_ms"]
    assert cycles[0]["received_ms"] <= queries[0]["start"] < queries[0]["end"] < cycles[1]["ingress_ms"]
    assert cycles[1]["received_ms"] < queries[1]["start"]
    assert len({q["trace"]["query_trace_id"] for q in queries}) == len(queries)
    for query, read, i in zip((queries[1], queries[2], queries[4]), report["reads"], (1, 1, 3), strict=True):
        assert query["start"] <= read["at"] <= query["end"]
        assert read["road"] == report["cross_id"] and read["batch"] == cycles[i]["batch_id"]
        assert read["count"] == int(i == 1)
        tool, = [s for s in query["trace"]["steps"] if s["name"] == "tool"]
        assert tool["step_id"] and tool["tool"] == "query_latest_plan"
        assert bool(tool.get("tool_call_id")) == (query["kind"] == "approval")
        if i == 1:
            assert tool["batch_id"] == read["batch"]


def main(sha, wheels):
    if (not __debug__ or not os.getuid() or {name for _, name in socket.if_nameindex()} != {"lo"}
            or Path(".env").exists() or Path(".git").exists() or not re.fullmatch("[a-f0-9]{40}", sha)):
        raise SystemExit("仅用于非特权私有回环与干净源码副本")
    os.umask(0o077)
    from test.fixtures.pilot_install import delivery, install
    from test.test_plan_cli_model import _Stub

    with TemporaryDirectory() as tmp:
        dst = install(Path(tmp) / "agent", Path.cwd(), sha, Path(wheels).resolve(strict=True))
        digests = {}

        def exercise(root, pid, key, mode):
            with ThreadingHTTPServer(("127.0.0.1", 0), _Stub) as stub:
                stub.key, stub.rows, stub.mode, stub.stop = token_hex(32), [], "normal", Delay()
                Thread(target=stub.serve_forever, args=(0.05,), daemon=True).start()
                try:
                    digests[mode] = _exercise(root, pid, key, mode, dst=dst, stub=stub)
                finally:
                    stub.stop.release.set()
                    stub.shutdown()

        delivery(Path(tmp) / "TLSserver", sha, prepare=prepare, exercise=exercise)
        assert digests["default"] == digests["enabled"] == digests["occupied"]
        print(json.dumps(dict(commit=sha, model="http_stub", ordered_frames_equal=True)))


if __name__ == "__main__":
    main(*sys.argv[1:])
