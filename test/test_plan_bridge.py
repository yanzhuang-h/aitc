"""跨进程验收。启动/命令各 25s，HTTP 30s，MCP 单次 3s，退出 5s。
错源、超时、确认外读取、撤回后复活、旧授权可用或批号与帧不一致均失败。
正式 CI 仅跑模型桩。真实规划需另行授权且手动注入密钥。
"""
from contextlib import closing, contextmanager
from http.client import HTTPConnection
import json
from multiprocessing import get_context
import os
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from agents.observation_queries import GENERATED, plan_reply
from agents.ops_backend import ReadScope
from agents.ops_memory import OpsMemory
from agents.plan_bridge import PlanBackend, PlanBridge, checked_reply
from agents.plan_service import PlanService
from models import ModelGateway, MockProvider
from models.schemas import ModelResponse

ROAD = "1700452"
DIRECT = {"intent": GENERATED, "cross_id": ROAD}
ASK = {"request_text": ROAD + " 最近一次生成的配时是什么？请查当前结果仓。"}


def _core(pipe, secret, port):
    from tools.phase5_probe import isolated_core, round_trip
    with isolated_core() as (app, client):
        service = app.http_server.query_service
        counts = {"catalog": 0, "reads": 0}
        scope = ReadScope("probe", "v1", {ROAD: "示例路口"}, {GENERATED})

        # 只计资源处理器真正收到的目录读取，不把 ASGI 每次鉴权计为一次往返。
        from core.mcp import plans
        register = plans.register_scope

        def register_counted(server, uri, current):
            def catalog():
                counts["catalog"] += 1
                return current()

            return register(server, uri, catalog)

        with patch.object(plans, "register_scope", register_counted):
            bridge = PlanBridge(service, grants={secret: scope}, port=port)
        snapshot = service.result_snapshot

        def read(cross_id=None):
            if cross_id is not None:
                counts["reads"] += 1
            return snapshot(cross_id)

        service.result_snapshot = read
        bridge.start()
        try:
            pipe.send(bridge.port)
            while pipe.poll(60):
                cmd = pipe.recv()
                if cmd == "exit":
                    break
                if cmd == "withdraw":
                    app.decision_pipeline.result_warehouse.withdraw_unobserved({}, 0)
                if cmd == "revoke":
                    bridge.revoke(secret)
                if cmd == "rotate":
                    bridge.grant(secret, scope)
                if type(cmd) is int:
                    row = round_trip(app, client, cmd)
                    frames, batch = snapshot(ROAD)
                    logic = frames[0]["additional"]["tlLogic"]
                    assert (logic["id"], batch) == (ROAD, row["batch_id"])
                    assert str(logic["programID"]) == row["program"]
                    assert [s["duration"] for s in logic["phase"]] == row["greens"]
                    pipe.send({k: row[k] for k in ("program", "greens", "batch_id", "decision_trace_id")})
                else:
                    pipe.send(counts)
        finally:
            bridge.stop()


@contextmanager
def live_core(secret, port=0):
    ctx = get_context("spawn")
    parent, child = ctx.Pipe()
    proc = ctx.Process(target=_core, args=(child, secret, port))
    proc.start()
    child.close()

    def command(value=None):
        if value is not None:
            parent.send(value)
        if not parent.poll(25):
            raise TimeoutError("Core 未在限时内响应")
        return parent.recv()

    try:
        yield command, command(), proc.pid
    finally:
        if proc.is_alive():
            parent.send("exit")
        proc.join(5)
        parent.close()
        if proc.is_alive():
            proc.kill()
            proc.join(2)
        assert proc.exitcode == 0, proc.exitcode


@contextmanager
def agent(port, secret, gateway):
    token, other = token_hex(32), token_hex(32)
    backend = PlanBackend(port=port, token=secret)
    with TemporaryDirectory() as d, closing(OpsMemory(Path(d) / "query.db", ttl_seconds=600)) as memory:
        host = PlanService(sessions={token: backend, other: backend}, memory=memory, gateway=gateway).start()

        def ask(body, *, user=token, expected=200):
            with closing(HTTPConnection(*host.address, timeout=30)) as conn:
                conn.request("POST", "/api/agent/query", json.dumps(body),
                             {"Authorization": "Bearer " + user, "Content-Type": "application/json"})
                response = conn.getresponse()
                assert response.status == expected, (response.status, expected)
                return json.load(response)
        try:
            yield ask, other
        finally:
            host.stop()


def _approval(result):
    data, memory = result["data"], result["meta"]["memory"]
    assert data["status"] == "confirmation_required", data["status"]
    step, = data["plan"]["steps"]
    assert step["tool"] == GENERATED and step["arguments"] == {"cross_id": ROAD}
    return dict(memory=dict(conversation_id=memory["conversation_id"], after_turn=memory["turn"]),
                approval=dict(data["approval"], action="confirm"))


def _check(row, result):
    data = result["data"]
    assert data["status"] == "published" and data["sources"] == {"plan": "result_warehouse"}
    assert data["cross_id"] == ROAD and data["batch_id"] == row["batch_id"]
    assert str(data["plan"]["program"]) == row["program"] and data["plan"]["greens"] == row["greens"]
    assert result["summary"] == plan_reply(ROAD, "published", row["batch_id"], data["plan"])["summary"] + "信号机执行需另核同批现场反馈。"


def _trace(result):
    t = result["meta"]["trace"]
    keys = ("name", "step_id", "parent_step_id", "status", "tool", "tool_call_id", "result_status",
            "execution", "transport", "scope_ref", "elapsed_ms", "network_attempted", "invoked",
            "server_response_id", "call_id", "http_status", "api_ms", "contract", "revision_ref", "source_ref", "model", "usage", "source", "batch_id", "operation")
    return {k: t.get(k) for k in ("request_id", "query_trace_id", "host_ms", "login_ref", "session_ref",
                                   "authority_ref", "plan_ref", "plan_version", "model_usage")} | {
        "steps": [{k: s[k] for k in keys if k in s} for s in t["steps"] if s["name"] in ("tool", "transport")
                  or s["name"].startswith("model.")],
    }


def check_confirmation(core, ask, row, other=None):
    initial = core("counts")
    result = ask(ASK)
    approval = _approval(result)
    counts = [core("counts")["reads"]]
    if other:
        assert ask(approval, user=other)["meta"]["memory"]["state"] == "not_found"
        counts.append(core("counts")["reads"])
    assert counts == [initial["reads"]] * len(counts)
    answer = ask(approval)
    _check(row, answer)
    counts.append(core("counts")["reads"])
    if other:
        assert ask(approval)["meta"]["memory"]["state"] == "conflict"
        counts.append(core("counts")["reads"])
    expected = [initial["reads"], initial["reads"] + 1]
    assert counts == ([expected[0]] * 2 + [expected[1]] * 2 if other else expected)
    traces = [_trace(result), _trace(answer)]
    assert traces[0]["plan_ref"] and traces[0]["plan_ref"] == traces[1]["plan_ref"]
    tool, = [s for s in traces[1]["steps"] if s["name"] == "tool"]
    assert tool["tool_call_id"] and tool["batch_id"] == row["batch_id"]
    return dict(row=row, cross_id=ROAD, traces=traces, reads=counts,
                authority_checks=core("counts")["catalog"] - initial["catalog"])


class LivePlanTests(TestCase):
    def test_real_core_restart_decoy_and_confirm(self):
        secret = token_hex(32)
        provider = MockProvider()
        provider.invoke = Mock(return_value=ModelResponse(content=json.dumps({"goals": [GENERATED]})))
        decoy = plan_reply(ROAD, "published", "decoy", {"program": "99", "greens": [99]})
        from agents.observation_queries import ObservationQueries
        local = self.enterContext(patch.object(ObservationQueries, "generated", return_value=decoy))
        with live_core(secret) as (core, port, pid):
            self.assertNotEqual(pid, os.getpid())
            ask, other = self.enterContext(agent(port, secret, ModelGateway(provider)))
            first = core(0)
            record = check_confirmation(core, ask, first, other)
            self.assertEqual(record["reads"], [0, 0, 1, 1])
            self.assertEqual(first["greens"], [42, 35])
            second = core(2)
            self.assertNotEqual(first["batch_id"], second["batch_id"])
            self.assertEqual(second["greens"], [50, 35])
            _check(second, ask(DIRECT))
            provider.invoke.assert_called_once()
            core("withdraw")
            self.assertEqual(ask(DIRECT)["data"]["status"], "no_match")
            old = _approval(ask(ASK))
        self.assertEqual(ask(DIRECT, expected=503)["data"]["status"], "unavailable")
        with live_core(secret, port) as (new, _, pid2):
            self.assertNotEqual(pid2, pid)
            self.assertEqual(ask(old)["meta"]["memory"]["state"], "not_found")
            self.assertEqual(new("counts")["reads"], 0)
            self.assertEqual(ask(DIRECT)["data"]["status"], "no_match")
            current = new(0)
            _check(current, ask(_approval(ask(ASK))))
            self.assertNotEqual(current["batch_id"], first["batch_id"])
        local.assert_not_called()

    def test_only_the_confirming_login_reads_the_batch_current_at_confirmation(self):
        secret = token_hex(32)
        provider = MockProvider()
        provider.invoke = Mock(return_value=ModelResponse(content=json.dumps({"goals": [GENERATED]})))
        with live_core(secret) as (core, port, _), agent(port, secret, ModelGateway(provider)) as (ask, other):
            old = core(0)
            planned = ask(ASK)
            approval = _approval(planned)
            counts = [core("counts")]
            wrong = ask(approval, user=other)
            self.assertEqual(wrong["meta"]["memory"]["state"], "not_found")
            counts.append(core("counts"))
            current = core(2)
            self.assertNotEqual(old["batch_id"], current["batch_id"])
            answer = ask(approval)
            _check(current, answer)
            counts.append(core("counts"))
            duplicate = ask(approval)
            self.assertEqual(duplicate["meta"]["memory"]["state"], "conflict")
            counts.append(core("counts"))
            self.assertEqual([c["reads"] for c in counts], [0, 0, 1, 1])
            self.assertTrue(all(c["catalog"] > 0 for c in counts))
            if __name__ == "__main__":
                for name, item, count in zip(("plan","wrong","confirm","repeat"),
                                             (planned, wrong, answer, duplicate), counts, strict=True):
                    trace = item["meta"]["trace"]
                    print(json.dumps(dict(stage=name, cumulative=count, host_ms=trace["host_ms"],
                                          query_id=trace["query_trace_id"], calls=trace["model_usage"]["calls"],
                                          scope_ms=[e["elapsed_ms"] for e in trace["steps"]
                                                    if e.get("operation") == "scope"])))
            provider.invoke.assert_called_once()
            core("revoke")
            rejected = ask(DIRECT, expected=503)
            self.assertNotIn(current["batch_id"], json.dumps(rejected))
            self.assertEqual(core("counts")["reads"], 1)

    def test_idle_connection_deadline_and_eof(self):
        import socket
        from datahub import MemoryQueryLayer, ResultWarehouse, ShortTermMemory, ConfigService
        service = MemoryQueryLayer(ShortTermMemory(), ResultWarehouse(), ConfigService())
        token = token_hex(32)
        grant = ReadScope("source", "r1", {ROAD: "示例"}, {GENERATED})
        bridge = PlanBridge(service, grants={token: grant}, timeout=0.5).start()
        self.addCleanup(bridge.stop)
        with socket.create_connection(("127.0.0.1", bridge.port), timeout=4) as idle:
            idle.sendall(b"POST /mcp HTTP/1.1")
            self.assertEqual(idle.recv(1), b"")
        self.assertIn(ROAD, PlanBackend(port=bridge.port, token=token).scope().roads)

    def test_untrusted_reply_and_scope(self):
        plan = {"program": "3", "greens": [0, 53]}
        good = plan_reply(ROAD, "published", "b1", plan)
        self.assertEqual(checked_reply(good, ROAD), good)
        for changed in (dict(batch_id=None), dict(cross_id="1700125"), dict(sources={"plan": "disk"}),
                        dict(plan=dict(plan, greens=[True])), dict(plan=dict(plan, program="-1"))):
            with self.assertRaises(ValueError):
                checked_reply(dict(good, data={**good["data"], **changed}), ROAD)
        with self.assertRaises(ValueError):
            checked_reply(dict(good, summary="不同结论"), ROAD)

    def test_revoke_during_read_and_bad_identity(self):
        from datahub import MemoryQueryLayer, ResultWarehouse, ShortTermMemory, ConfigService
        service = MemoryQueryLayer(ShortTermMemory(), ResultWarehouse(), ConfigService())
        token = token_hex(32)
        bridge = PlanBridge(service, grants={token: ReadScope("source", "r1", {ROAD: "示例"}, {GENERATED})})
        service.result_snapshot = Mock(side_effect=lambda road: (bridge.revoke(token), ([], None))[1])
        bridge.start()
        self.addCleanup(bridge.stop)
        backend = PlanBackend(port=bridge.port, token=token)
        scope = backend.scope()
        with self.assertRaises(ConnectionError):
            PlanBackend(port=bridge.port, token=token_hex(32)).scope()
        with self.assertRaises(ConnectionError):
            backend.invoke_scoped(GENERATED, dict(cross_id="1900002"), expected_scope=scope.ref)
        service.result_snapshot.assert_not_called()
        with self.assertRaises(ConnectionError):
            backend.invoke_scoped(GENERATED, dict(cross_id=ROAD), expected_scope=scope.ref)
        service.result_snapshot.assert_called_once_with(ROAD)


def authorized_sample():
    """手动联调，一次规划与一次模拟确认。仅子进程启动后给 Agent 注入模型凭据。"""
    from agents.plan_cli import local_gateway
    key = os.environ.pop("AITC_MODEL_API_KEY")
    secret = token_hex(32)
    with live_core(secret) as (core, port, pid):
        row = core(0)
        with patch.dict(os.environ, AITC_MODEL_API_KEY=key):
            gateway = local_gateway()
        with agent(port, secret, gateway) as (ask, _):
            record = check_confirmation(core, ask, row)
            print(json.dumps(dict(record, core_pid=pid, agent_pid=os.getpid())))


if __name__ == "__main__":
    import unittest
    unittest.main()
