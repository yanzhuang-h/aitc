"""模型装配与真实周期控制隔离，HTTP Agent 共用网关的回归。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
import asyncio
import json
import os
import sys
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError

from app.config import RuntimeSettings
from models import (
    DisabledProvider, ModelDisabledError, ModelGateway, ModelRequest, ModelResponse,
    ModelResponseError, ModelTimeoutError, ModelUnavailableError, MockProvider, QwenProvider,
)
from runtime.application import create_application
from test.fixtures.v2_acceptance import source_payloads, without_platform_observations
from test.fixtures.v2_baseline_controller import FIXED_TIME, isolated_runtime


@contextmanager
def model_application(provider="qwen", *, enabled=True, required=False):
    with tempfile.TemporaryDirectory(prefix="aitc-model-gateway-") as directory:
        root = Path(directory)
        settings = RuntimeSettings(
            model_provider=provider, llm_enabled=enabled, llm_required=required,
            runtime_data_dir=root / "history", runtime_output_dir=root / "output",
            prediction_data_dir=root / "prediction", control_snapshot_dir=root / "snapshot",
            enable_config_sync=False, enable_prediction_scheduler=False,
            enable_experience_pool_scheduler=False,
        )
        app = create_application(settings=settings)
        try:
            yield app
        finally:
            app.stop()


@contextmanager
def startup_without_servers(app):
    with patch.object(app.http_server, "start"), patch.object(
        app.tcp_server, "start_broadcast_thread",
    ), patch.object(app, "_run_decision_loop"):
        yield


class ModelGatewayIntegrationTest(unittest.TestCase):
    def test_qwen_composition_and_all_agents_share_one_gateway(self):
        with model_application() as app:
            gateway = app.model_gateway
            self.assertIsInstance(gateway, ModelGateway)
            self.assertIsInstance(gateway.provider, QwenProvider)
            self.assertIs(app.llm_client, gateway)
            self.assertEqual(gateway.model, RuntimeSettings.llm_model)
            harness = app.http_server.agent_harness
            for agent in (harness.symbolic_agent, harness.qwen_tool_router_agent):
                self.assertIn("query_latest_results", agent.tools.registry)
                for name in ("process_all_intersections", "generate_intersection_plan",
                             "generate_single_intersection_signal_timing"):
                    self.assertNotIn(name, agent.tools.registry)
            for agent in (harness.qwen_agent, harness.qwen_tool_router_agent,
                          harness.control_process_agent):
                self.assertIs(agent.model_gateway, gateway)
                self.assertIs(agent.llm_client, gateway)

    def test_disabled_flag_and_provider_never_construct_or_check_network_client(self):
        for provider, enabled in (("qwen", False), ("mock", False), ("disabled", True)):
            with self.subTest(provider=provider, enabled=enabled), patch(
                "models.OpenAICompatibleLLMClient",
                side_effect=AssertionError("disabled must not construct a client"),
            ), model_application(provider, enabled=enabled, required=True) as app:
                self.assertIsInstance(app.model_gateway.provider, DisabledProvider)
                self.assertIsNone(app.llm_client)
                self.assertFalse(app.llm_required)
                harness = app.http_server.agent_harness
                self.assertIsNone(harness.qwen_agent)
                self.assertIsNone(harness.qwen_tool_router_agent)
                self.assertIsNone(harness.control_process_agent)
                with startup_without_servers(app), patch.object(
                    app.model_gateway, "check_ready", side_effect=AssertionError("disabled health"),
                ) as ready:
                    app.start()
                    ready.assert_not_called()
                with self.assertRaises(ModelDisabledError):
                    app.model_gateway.invoke_sync(ModelRequest(
                        messages=[{"role": "user", "content": "test"}],
                    ))

    def test_mock_startup_and_symbolic_queries_need_no_model_service(self):
        with patch("models.OpenAICompatibleLLMClient") as client, patch(
            "models.openai_compatible.request.urlopen",
            side_effect=AssertionError("mock must not use a model service"),
        ) as network, model_application("mock", required=True) as app:
            self.assertIsInstance(app.model_gateway.provider, MockProvider)
            self.assertEqual(app.model_gateway.model, "mock")
            with startup_without_servers(app):
                app.start()
            response = app.http_server.agent_harness.handle("symbolic", {
                "action": "results.latest", "arguments": {"limit": 1},
            })
            self.assertEqual(response["result"]["status"], "ok")
            client.assert_not_called()
            network.assert_not_called()

    def test_both_qwen_agents_use_gateway_for_routing_and_summary(self):
        cases = (
            ("agent.signal_timing", {"action": "signal.timing.single", "arguments": {}}),
            ("agent.tools", {"tool_name": "query_latest_results", "arguments": {"limit": 1}}),
        )
        with model_application("mock") as app:
            for intent, choice in cases:
                with self.subTest(intent=intent):
                    app.model_gateway.provider = MockProvider([
                        ModelResponse(content=json.dumps(choice)),
                        ModelResponse(content="已通过网关完成查询。"),
                    ])
                    with patch.object(
                        app.model_gateway, "invoke_sync", wraps=app.model_gateway.invoke_sync,
                    ) as invoke:
                        response = app.http_server.agent_harness.handle(intent, {
                            "request_text": "查看路口结果", "cross_id": "1300068",
                        })
                    self.assertEqual(response["result"]["status"], "ok")
                    self.assertEqual(response["result"]["summary"], "已通过网关完成查询。")
                    self.assertEqual(invoke.call_count, 2)
                    self.assertEqual(invoke.call_args_list[0].args[0].temperature, 0.2)
                    self.assertEqual(invoke.call_args_list[1].args[0].temperature, 0.4)

    def test_control_process_uses_gateway_but_rules_still_compute_every_step(self):
        with model_application("mock") as app:
            app.model_gateway.provider = MockProvider([
                ModelResponse(content="该步已由规则完成。") for _ in range(10)
            ])
            with patch.object(
                app.model_gateway, "invoke_sync", wraps=app.model_gateway.invoke_sync,
            ) as invoke:
                result = app.http_server.agent_harness.handle("control_process", {
                    "cross_id": "1300068",
                })
            self.assertEqual(invoke.call_count, 10)
            self.assertEqual(len(result["result"]["data"]["steps"]), 10)
            self.assertTrue(all(step["data"] for step in result["result"]["data"]["steps"]))

    def test_unavailable_qwen_can_start_and_does_not_change_186_road_control(self):
        outputs = []
        for provider in ("disabled", "mock", "qwen"):
            with self.subTest(provider=provider), isolated_runtime(), patch(
                "models.openai_compatible.request.urlopen",
                side_effect=URLError("no model server"),
            ) as network, model_application(provider) as app, startup_without_servers(app):
                app.start()
                app.decision_pipeline.worker_count = 1
                outputs.append(app.decision_pipeline.run_once())
                self.assertCountEqual((r["additional"]["tlLogic"]["id"] for r in outputs[-1]),
                                      without_platform_observations())
                self.assertEqual(outputs[-1], app.decision_pipeline.result_warehouse.snapshot())
                # qwen 只有启动检查，其失败不引入周期图中的模型调用。
                if app._llm_probe is not None:
                    app._llm_probe.join(timeout=2)
                    self.assertFalse(app._llm_probe.is_alive())
                self.assertEqual(network.call_count, 1 if provider == "qwen" else 0)
        self.assertEqual(outputs[1], outputs[0])
        self.assertEqual(outputs[2], outputs[0])

    def test_pending_required_probe_allows_real_decision_broadcast_and_shutdown(self):
        entered, release, broadcast = threading.Event(), threading.Event(), threading.Event()

        def pending():
            entered.set()
            release.wait(timeout=45)
            raise TimeoutError("model service unavailable")

        def capture(_clients, _results, *, batch_id, connection_ids):
            self.assertEqual(connection_ids, {})
            broadcast.set()
            return []

        with isolated_runtime(), model_application(required=True) as app, patch.object(
            app.model_gateway, "check_ready", side_effect=pending,
        ) as probe, patch.object(app.http_server, "start") as http, patch.object(
            app.tcp_server, "serve_forever",
        ) as listen, patch.object(app.tcp_server.result_sender, "send_batch", side_effect=capture) as sender:
            app.decision_pipeline.worker_count = 1
            app.tcp_server.send_interval = 0.02
            try:
                app.run()
                self.assertTrue(entered.wait(timeout=2))
                http.assert_called_once()
                listen.assert_called_once()
                self.assertTrue(broadcast.wait(timeout=30))
                frames, batch = app.decision_pipeline.result_warehouse.snapshot_with_batch()
                self.assertCountEqual([r["additional"]["tlLogic"]["id"] for r in frames],
                                      without_platform_observations())
                self.assertTrue(batch)
                sender.assert_called_with([], frames, batch_id=batch, connection_ids={})
                app.stop()
                self.assertFalse(app._decision_thread.is_alive())
                self.assertTrue(app.tcp_server._stop_event.is_set())
                self.assertTrue(app._llm_probe.is_alive())
                probe.assert_called_once()
            finally:
                release.set()
                if app._llm_probe is not None:
                    app._llm_probe.join(timeout=2)

    def test_failed_or_timed_out_model_invoke_does_not_pollute_control(self):
        def run_round(failure):
            with isolated_runtime(), model_application() as app:
                if failure is not None:
                    with patch.object(app.model_gateway.provider.client, "chat", side_effect=failure):
                        with self.assertRaises((ModelTimeoutError, ModelUnavailableError)):
                            app.model_gateway.invoke_sync(ModelRequest(
                                messages=[{"role": "user", "content": "read state"}],
                            ))
                app.decision_pipeline.worker_count = 1
                return app.decision_pipeline.run_once()

        expected = run_round(None)
        for failure in (TimeoutError("socket read expired"), URLError("no model server")):
            with self.subTest(failure=failure):
                self.assertEqual(run_round(failure), expected)

    def test_qwen_required_preserves_independent_strict_check(self):
        for models in (None, [], {"error": "not ready"}):
            with self.subTest(models=models), model_application(required=True) as app, patch.object(
                app.model_gateway.provider.client, "list_models", return_value=models,
            ), patch.object(app.http_server, "start") as http, patch.object(
                app.tcp_server, "start_broadcast_thread",
            ) as tcp:
                with self.assertRaises(RuntimeError) as error:
                    app._check_llm_ready()
                self.assertIsInstance(error.exception.__cause__, ModelResponseError)
                http.assert_not_called()
                tcp.assert_not_called()
                self.assertIsNone(app._decision_thread)

        with model_application(required=True) as app, patch.object(
            app.model_gateway.provider.client, "list_models", side_effect=URLError("unavailable"),
        ), patch.object(app.http_server, "start") as http:
            with self.assertRaises(RuntimeError) as error:
                app._check_llm_ready()
            self.assertIsInstance(error.exception.__cause__, ModelUnavailableError)
            http.assert_not_called()
            with startup_without_servers(app):
                app.start()
                app._llm_probe.join(timeout=2)
                self.assertFalse(app._llm_probe.is_alive())
                self.assertIsNotNone(app._decision_thread)

    def test_bad_model_config_disables_model_only_and_keeps_explicit_validation(self):
        with patch("app.config._load_dotenv"), patch.dict(os.environ, {
            "AITC_LLM_TIMEOUT_SECONDS": "bad-private-data", "AITC_LLM_REQUIRED": "true",
            "AITC_RUN_MODE": "replay",
        }, clear=True):
            with self.assertRaises(ValueError):
                RuntimeSettings.from_environment()
            with self.assertLogs("aitc.runtime", "WARNING") as logs:
                app = create_application()
            try:
                self.assertFalse(app.model_gateway.enabled)
                self.assertIsNotNone(app.http_server.agent_harness)
                handler = app.http_server._build_handler()
                for intent in ("green_wave.update", "green_wave.enabled", "process_all_intersections", "agent.tools"):
                    self.assertEqual(self.post(handler, "/api/agent/query", {"intent": intent}), 400)
                self.assertNotIn("bad-private-data", str(logs.output))
            finally:
                app.stop()
            with patch.dict(os.environ, {"AITC_TCP_PORT": "0"}), self.assertLogs("aitc.runtime", "WARNING"):
                with self.assertRaisesRegex(ValueError, "tcp_port"):
                    create_application()
        with self.assertRaises(ValueError):
            RuntimeSettings(llm_timeout_seconds=-1).validate()
        with self.assertLogs("aitc.runtime", "WARNING"):
            app = create_application(settings=RuntimeSettings(llm_timeout_seconds=-1))
        try:
            self.assertFalse(app.model_gateway.enabled)
            self.assertIsNotNone(app.http_server.agent_harness)
        finally:
            app.stop()

    @staticmethod
    def post(handler, path, body):
        # 复用实际 HTTP 分发和锁，不绑定任何网络端口。
        request = object.__new__(handler)
        request.path = path
        request.headers = {}
        request._reject_cross_origin_request = lambda: False
        request._read_json_body = lambda: body
        request._send_json = Mock()
        request.do_POST()
        return request._send_json.call_args.args[0]

    def test_slow_agent_requests_do_not_hold_http_ingestion_lock(self):
        with model_application("mock") as app, ThreadPoolExecutor(max_workers=2) as pool:
            handler = app.http_server._build_handler()
            radar = source_payloads(FIXED_TIME)[2][2]
            for endpoint in ("control-process", "signal-timing", "tools", "query"):
                entered, release = threading.Event(), threading.Event()

                def slow(*args, **kwargs):
                    entered.set()
                    release.wait(timeout=8)
                    return {"status": "unavailable"}

                harness = app.http_server.agent_harness
                with self.subTest(endpoint=endpoint), patch.object(harness, "handle", side_effect=slow), \
                        patch.object(harness, "handle_query", side_effect=slow):
                    try:
                        pending = pool.submit(self.post, handler, "/api/agent/" + endpoint, {})
                        self.assertTrue(entered.wait(timeout=2))
                        self.assertEqual(pool.submit(self.post, handler, "/", radar).result(timeout=2), 200)
                        self.assertFalse(pending.done())
                    finally:
                        release.set()
                    self.assertEqual(pending.result(timeout=2), 200)

    def test_agent_or_mcp_absence_preserves_receive_decide_send_content_and_order(self):
        outputs = []
        cases = {
            "none": nullcontext(),
            "gateway": patch("models.OpenAICompatibleLLMClient", side_effect=ConnectionError),
            "agent": patch("agents.harness.AgentHarness", side_effect=RuntimeError),
            "missing_modules": patch.dict(sys.modules, {
                "agents.harness": None, "agent.harness": None,
                "agents.mcp_server": None, "core.mcp": None, "core.mcp.plans": None, "mcp": None,
            }),
            "mcp_disconnect": nullcontext(),
        }
        for fault, simulate in cases.items():
            provider = "qwen" if fault == "gateway" else "disabled"
            with self.subTest(fault=fault, guard=fault), isolated_runtime(), simulate, \
                    model_application(provider) as app, startup_without_servers(app):
                app.start()
                handler = app.http_server._build_handler()
                if fault in ("agent", "missing_modules"):
                    self.assertIsNone(app.http_server.agent_harness)
                    self.assertEqual(self.post(handler, "/api/agent/query", {}), 503)
                else:
                    self.assertIsNotNone(app.http_server.agent_harness)
                if fault == "mcp_disconnect":
                    # 用 SDK 的进程内双向流挂载同一查询层，客户端退出后再次调用必须失败。
                    from mcp import Client
                    from agents.mcp_server import create_mcp_server
                    from agents.ops_backend import authorized_diagnostics

                    async def disconnect():
                        registry = authorized_diagnostics(app.http_server.query_service, allowed_tools={"query_round_send"})
                        async with Client(create_mcp_server(registry)) as client:
                            result = await client.call_tool("query_round_send", {
                                "cross_id": "1700035", "date": "2026-11-25", "time": "08:00",
                            })
                            self.assertFalse(result.is_error)
                        with self.assertRaises(RuntimeError):
                            await client.list_tools()

                    with tempfile.TemporaryDirectory() as archive, patch.dict(os.environ, AITC_DIAGNOSTIC_LOG_DIR=archive):
                        asyncio.run(disconnect())
                flow, queue, radar = source_payloads(FIXED_TIME)
                app.tcp_server._ingest_line(json.dumps([flow[2], queue[2]]))
                self.assertEqual(self.post(handler, "/", radar[2]), 200)
                for kind, _, _ in (flow, queue, radar):
                    self.assertEqual(app.http_server.query_service.get_runtime_size(kind), 1)
                app.decision_pipeline.worker_count = 1
                frames = app.decision_pipeline.run_once()
                self.assertTrue(frames)
                client = Mock()
                app.tcp_server._clients.append(client)
                app.tcp_server.broadcast_once()
                wire = [call.args[0] for call in client.sendall.call_args_list]
                self.assertEqual([json.loads(frame) for frame in wire], frames)
                outputs.append(wire)
        self.assertEqual(len(outputs), len(cases))
        for output in outputs[1:]:
            self.assertEqual(output, outputs[0])


if __name__ == "__main__":
    unittest.main()
