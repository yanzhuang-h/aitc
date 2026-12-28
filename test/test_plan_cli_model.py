"""真实独立 CLI、HTTP、MCP 与内存结果仓，仅两台临时模型桩。直接运行可输出脱敏对账行。"""
import asyncio
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from importlib.machinery import EXTENSION_SUFFIXES
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from secrets import token_hex
from select import select
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest
from unittest.mock import AsyncMock, Mock, patch

from agents.plan_bridge import PlanBridge
from agents.plan_cli import local_gateway, main
from datahub import ConfigService, MemoryQueryLayer, ResultWarehouse, ShortTermMemory
from models.errors import ModelRequestError
from models.schemas import ModelRequest
from test.test_plan_service import ASK, DIRECT, GENERATED, PUBLISHED, ROAD, ReadScope, _decision

USAGE = dict(prompt_tokens=11, completion_tokens=7, total_tokens=18)


class _Stub(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):  # 302 若被跟随，将产生第二个端点的 GET。
        self.server.rows.append({"redirected": True})
        self.send_error(403)

    def do_POST(self):
        mode = self.server.mode
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        body = json.loads(raw)
        rid = "chatcmpl-" + token_hex(12)
        self.server.rows.append(dict(
            call_id=self.headers.get("X-Request-ID"), path=self.path,
            authorized=self.headers.get("Authorization") == "Bearer " + self.server.key,
            model=body["model"], chinese="演示路口".encode() in raw,
            thinking=body.get("chat_template_kwargs", {}).get("enable_thinking"),
            schema=body.get("response_format", {}).get("type"), nested="response_format" in body.get("extra_body", {}),
            response_id=rid if mode not in ("timeout", "redirect", "busy", "slow", "overflow", "encoded") else None,
        ))
        if mode == "timeout":
            self.server.stop.wait(4)
            return
        if mode in ("redirect", "busy"):
            self.send_response(302 if mode == "redirect" else 503)
            self.send_header("Location", self.server.target)
            self.end_headers()
            return
        msg = dict(content=json.dumps({"goals": [GENERATED]}))
        reply = dict(id=rid, model=body["model"], choices=[dict(message=msg, finish_reason="stop")])
        if mode == "malformed":
            reply["choices"][0]["message"] = "private-response"
        if mode != "missing":
            reply["usage"] = USAGE if mode != "partial" else {"prompt_tokens": 11}
        raw = json.dumps(reply).encode()
        if mode in ("bound", "overflow"):
            # 不声明长度，靠实际读取字节计数。两者都是有效 JSON。
            raw = raw.ljust(65536 + int(mode == "overflow"))
        self.send_response(200)
        if mode == "encoded":
            self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        try:
            if mode == "slow":
                # 约 2.4 s 才给完整 JSON，每块间隔均短于 250 ms。
                for _ in range(60):
                    self.wfile.write(b" ")
                    if self.server.stop.wait(0.04):
                        return
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass


class PlanCliTests(unittest.TestCase):
    def setUp(self):
        self.login, self.core, self.key = token_hex(32), token_hex(32), token_hex(32)
        self.a, self.b = self.stub("demo-a"), self.stub("demo-b")
        self.a.target = self.b.base
        warehouse = ResultWarehouse()
        logic = dict(id=ROAD, programID="3", phase=[dict(duration=0), dict(duration=53)])
        warehouse.replace([{"additional": {"tlLogic": logic}}], batch_id="b1")
        service = MemoryQueryLayer(ShortTermMemory(), warehouse, ConfigService())
        service.result_snapshot = self.read = Mock(wraps=service.result_snapshot)
        grants = {self.core: ReadScope("test", "v1", {ROAD: "演示路口"}, {GENERATED})}
        self.bridge = PlanBridge(service, grants=grants).start()
        self.addCleanup(self.bridge.stop)

    def stub(self, name):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
        server.base = f"http://127.0.0.1:{server.server_port}/v1"
        server.rows, server.stop, server.mode = [], Event(), "normal"
        server.model, server.key = name, self.key
        Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.stop.set)
        return server

    @contextmanager
    def cli(self, target=None, *, schema=False, memory=None):
        with TemporaryDirectory() as root:
            args = [sys.executable, "-B", "-m", "agents.plan_cli", "--core-port", str(self.bridge.port),
                    "--port", "0", "--memory", str(memory or Path(root) / "memory.db")]
            env = dict(HOME=root, PATH=os.defpath, LANG="C.UTF-8", AITC_AGENT_SESSION_KEY=self.login,
                       AITC_CORE_READ_KEY=self.core, http_proxy=self.b.base, OPENBLAS_NUM_THREADS="1")
            if target:
                args.append("--qwen")
                env.update(AITC_MODEL_API_KEY=self.key, AITC_MODEL_NAME=target.model,
                           AITC_MODEL_BASE_URL=target.base, AITC_LLM_TIMEOUT_SECONDS="0.25",
                           AITC_OPS_FALLBACK_MODEL="forbidden", AITC_OPS_FALLBACK_BASE_URL=self.b.base)
            if schema:
                env["AITC_OPS_PLAN_FORMAT"] = "json_schema"
            with subprocess.Popen(args, env=env, stdout=subprocess.PIPE, text=True) as proc:
                try:
                    self.assertTrue(select([proc.stdout], [], [], 25)[0])
                    ready = proc.stdout.readline()
                    self.assertTrue(ready.startswith("只读 Agent 就绪"))
                    self.port = int(ready.split()[-1])
                    yield
                finally:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        self.fail("CLI 未在限时内退出")

    def post(self, body, status=200):
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=20)) as http:
            http.request("POST", "/api/agent/query", json.dumps(body, ensure_ascii=False).encode(),
                         {"Authorization": "Bearer " + self.login, "Content-Type": "application/json"})
            response = http.getresponse()
            self.assertEqual(response.status, status)
            payload = response.read()
            for key in (self.key, self.core, self.login, "private-response"):
                self.assertFalse(key.encode() in payload)
            return json.loads(payload)

    def check_call(self, target, mode, *, schema=False):
        target.mode = mode
        other = self.b if target == self.a else self.a
        first, untouched, reads = len(target.rows), len(other.rows), self.read.call_count
        reply = self.post(ASK)
        self.assertEqual(self.read.call_count, reads)
        self.assertEqual(len(other.rows), untouched)
        receipt, = target.rows[first:]
        self.assertEqual(receipt["path"], "/v1/chat/completions")
        self.assertTrue(receipt["authorized"] and receipt["chinese"])
        self.assertIs(receipt["thinking"], False)
        self.assertEqual(receipt["schema"], "json_schema" if schema else None)
        self.assertFalse(receipt["nested"])
        trace = reply["meta"]["trace"]
        step, = [s for s in trace["steps"] if s["name"] == "model.select"]
        self.assertTrue(step["network_attempted"])
        self.assertRegex(receipt["call_id"], "^[0-9a-f]{32}$")
        self.assertEqual(step["call_id"], receipt["call_id"])
        self.assertEqual(step.get("server_response_id"), receipt["response_id"])
        self.assertEqual(step.get("finish_reason"), "stop" if receipt["response_id"] else None)
        self.assertEqual(step["model"], receipt["model"])
        self.assertEqual(step["model"], target.model)
        usage = trace["model_usage"]
        self.assertEqual((usage["calls"], usage["network_attempts"]), (1, 1))
        expected = USAGE if receipt["response_id"] and mode != "missing" else {}
        if mode == "partial":
            expected = {"prompt_tokens": 11}
        self.assertEqual(step.get("usage") or {}, expected)
        for field in USAGE:
            self.assertEqual(usage[field], expected.get(field))
        self.assertEqual(usage["missing_usage"], int("total_tokens" not in expected))
        self.assertEqual(usage["known_total_tokens"], expected.get("total_tokens"))
        self.assertEqual(reply["data"]["status"], "confirmation_required"
                         if mode in ("normal", "missing", "partial", "bound") else "clarify")
        if __name__ == "__main__":
            fields = ("call_id", "model", "server_response_id", "finish_reason", "http_status", "status", "api_ms")
            print(json.dumps(dict(mode=mode, request_id=trace["request_id"], query_id=trace["query_trace_id"],
                                  step={k: step.get(k) for k in fields}, usage=usage, other_calls=0, reads=0)))
        return reply, step

    def test_switch_confirm_and_direct(self):
        with self.cli():
            self.assertEqual(self.post(ASK)["data"]["status"], "clarify")
            self.read.assert_not_called()
            direct = self.post(DIRECT)
            self.assertEqual(direct["data"], PUBLISHED)
            self.assertEqual(direct["meta"]["trace"]["model_usage"]["calls"], 0)
            self.read.assert_called_once_with(ROAD)
            self.assertFalse(self.a.rows or self.b.rows)
        for target in (self.a, self.b):
            with self.cli(target, schema=True):
                self.read.reset_mock()
                self.post(dict(ASK, model="other"), 400)
                self.post(dict(ASK, base_url=self.b.base), 400)
                self.post(dict(ASK, memory={"model": "other"}), 400)
                plan, _ = self.check_call(target, "normal", schema=True)
                answer = self.post(_decision(plan))
                self.assertEqual(answer["data"], PUBLISHED)
                self.assertEqual(answer["meta"]["trace"]["model_usage"]["calls"], 0)
                self.read.assert_called_once_with(ROAD)
                self.assertEqual(len(target.rows), 1)

    def test_restart_keeps_session_db_but_invalidates_unconfirmed_access(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "private.db"
            with self.cli(self.a, memory=path):
                plan, _ = self.check_call(self.a, "normal")
            self.assertTrue(path.is_file())
            # 相同 CLI、登录令牌、Core、SQLite。重启后旧计划仍须失效。
            with self.cli(self.a, memory=path):
                stale = self.post(_decision(plan))
                self.assertEqual(stale["meta"]["memory"]["state"], "not_found")
                self.assertEqual(len(self.a.rows), 1)
                self.read.assert_not_called()
                self.assertEqual(self.post(DIRECT)["data"], PUBLISHED)
                self.read.assert_called_once_with(ROAD)

    def test_lost_core_returns_unavailable_instead_of_cached_plan(self):
        with self.cli():
            self.assertEqual(self.post(DIRECT)["data"], PUBLISHED)
            self.bridge.stop()
            failed = self.post(DIRECT, 503)
            self.assertEqual(failed["data"], {"status": "unavailable"})
            self.assertEqual(failed["meta"]["trace"]["model_usage"]["calls"], 0)
            self.read.assert_called_once_with(ROAD)
            self.assertFalse(self.a.rows or self.b.rows)

    def test_response_limit_and_whole_transfer_timeout(self):
        with self.cli(self.a):
            for mode in ("bound", "overflow", "encoded", "slow"):
                with self.subTest(mode):
                    _, step = self.check_call(self.a, mode)
                    self.assertEqual(step["http_status"], 200)
                    if mode == "slow":
                        self.assertEqual(step["status"], "timeout")
                        self.assertTrue(150 < step["api_ms"] < 1800)
                    elif mode != "bound":
                        self.assertEqual(step["error"], "ModelResponseError")
            self.assertEqual(self.post(DIRECT)["data"], PUBLISHED)
            self.read.assert_called_once_with(ROAD)
            self.assertEqual(len(self.a.rows), 4)

    def test_no_proxy_redirect_retry_or_hidden_fallback(self):
        with self.cli(self.a):
            for mode in ("missing", "partial", "malformed", "redirect", "busy", "timeout"):
                with self.subTest(mode):
                    _, step = self.check_call(self.a, mode)
                    self.assertEqual(step.get("http_status"),
                                     {"redirect": 302, "busy": 503, "timeout": None}.get(mode, 200))
                    if mode == "timeout":
                        self.assertEqual(step["status"], "timeout")
                        self.assertTrue(150 < step["api_ms"] < 2000)
            self.assertEqual(self.post(DIRECT)["data"], PUBLISHED)
            self.read.assert_called_once_with(ROAD)
            self.assertEqual(len(self.a.rows), 6)
            self.assertFalse(self.b.rows)


class HostConfigurationTests(unittest.TestCase):
    def setUp(self):
        # C6a 后公开入口和编译包装都应转发到唯一的 agent.plan_cli。
        self.cli = sys.modules[main.__module__]
        root = Path(__file__).resolve().parents[1]
        self.assertEqual(self.cli.__name__, "agent.plan_cli")
        self.assertEqual(Path(sys.modules["agents.plan_cli"].__file__).resolve(), root / "agents/plan_cli.py")
        native = sys.modules.get("agents._plan_cli")
        if native is None:
            self.assertEqual(Path(self.cli.__file__).resolve(), root / "agent/plan_cli.py")
        else:
            self.assertIs(native.main, main)
            self.assertIn(Path(native.__file__).resolve(),
                          [root / "agents" / ("_plan_cli" + s) for s in EXTENSION_SUFFIXES])
            self.assertIn(Path(self.cli.__file__).resolve(),
                          [root / "agent" / ("plan_cli" + s) for s in EXTENSION_SUFFIXES])
        self.assertIs(self.cli.main, main)
        self.assertIs(self.cli.local_gateway, local_gateway)
        self.connect = self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("真实连接")))
        self.addCleanup(self.connect.assert_not_called)

    def test_reject_untrusted_settings_and_reused_credentials(self):
        settings = dict(AITC_MODEL_BASE_URL=["http://localhost:18093/v1", "http://127.0.0.1:0/v1",
                                           "http://127.0.0.1:65536/v1", "http://127.0.0.1:80@invalid/v1",
                                           "http://127.0.0.1:18093/v1?other", "https://example.org/v1"],
                        AITC_MODEL_NAME=["", "private\nheader"], AITC_LLM_TIMEOUT_SECONDS=["nan", "inf", "-1", "0", "x"],
                        AITC_MODEL_API_KEY=["", "login", "core", "header\nvalue"])
        for field, values in settings.items():
            for value in values:
                env = dict(AITC_MODEL_API_KEY="test", AITC_AGENT_SESSION_KEY="login", AITC_CORE_READ_KEY="core")
                env[field] = value
                with self.subTest(field=field), patch.dict(os.environ, env, clear=True), self.assertRaises(ValueError):
                    local_gateway()

    def test_reject_overlapping_service_ports_before_startup(self):
        env = dict(AITC_AGENT_SESSION_KEY=token_hex(32), AITC_CORE_READ_KEY=token_hex(32),
                   AITC_MODEL_API_KEY=token_hex(32))
        for core, agent in [(0, 18094), (18094, 18094), (18093, 0), (18094, 18093)]:
            args = ["plan_cli", "--core-port", str(core), "--port", str(agent), "--memory", "unused", "--qwen"]
            with (self.subTest(core=core, agent=agent), patch.dict(os.environ, env, clear=True),
                  patch.object(sys, "argv", args), patch("sys.stderr"), patch("os.umask"),
                  patch.object(self.cli, "OpsMemory") as memory):
                with self.assertRaises(SystemExit) as error:
                    main()
                self.assertEqual(error.exception.code, 2)
                memory.assert_not_called()

    def test_valid_ports_reach_memory_in_implementation(self):
        env = dict(AITC_AGENT_SESSION_KEY=token_hex(32), AITC_CORE_READ_KEY=token_hex(32))
        args = ["plan_cli", "--core-port", "18094", "--port", "18096", "--memory", "unused"]
        with (patch.dict(os.environ, env, clear=True), patch.object(sys, "argv", args),
              patch("os.umask"), patch("signal.signal"), patch.object(self.cli, "PlanService", side_effect=AssertionError("意外启动")) as service,
              patch.object(self.cli, "OpsMemory", side_effect=OSError("memory disabled")) as memory):
            with self.assertRaisesRegex(OSError, "memory disabled"):
                main()
            memory.assert_called_once_with(Path("unused"), ttl_seconds=600)
            service.assert_not_called()

    def test_defaults_and_remaining_harness_budget(self):
        with patch.dict(os.environ, {"AITC_MODEL_API_KEY": "test"}, clear=True):
            gateway = local_gateway()
            self.assertEqual(gateway.base_url, "http://127.0.0.1:18093/v1")
            self.assertEqual(gateway.model, "Qwen3-8B")
            client = gateway.provider.client
            self.assertIs(type(client), self.cli._LoopbackClient)
            with patch.object(client, "_receive", new_callable=AsyncMock) as receive:
                receive.return_value = b'{"choices":[{"message":{}}]}'
                for budget in (8, 0.01):
                    query = ModelRequest(messages=[dict(role="user", content="test")], timeout_seconds=budget)
                    gateway.invoke_sync(query)
                    self.assertEqual(receive.await_args.args[1], budget)

                async def check_async():
                    with self.assertRaises(ModelRequestError):
                        gateway.invoke_sync(query)
                    await gateway.invoke(query)

                asyncio.run(check_async())
                self.assertEqual(receive.await_count, 3)
                receive.side_effect = ModelRequestError("transport blocked")
                with self.assertRaisesRegex(ModelRequestError, "transport blocked"):
                    gateway.invoke_sync(query)
                self.assertEqual(receive.await_count, 4)


if __name__ == "__main__":
    unittest.main()
