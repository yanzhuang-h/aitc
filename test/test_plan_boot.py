"""原启动装配与独立入口共用桥；禁用、缺依赖和端口冲突不阻塞业务。"""
import os
from secrets import token_hex
from socket import create_server
from unittest import TestCase
from unittest.mock import Mock, patch

from agents.observation_queries import GENERATED
from agents.ops_backend import ReadScope
from agents.ops_mcp import plan_scope
from runtime.plan_core import serve
import Server_AITC


class BridgeBootTests(TestCase):
    def test_optional_import_and_invalid_settings_preserve_original_run(self):
        app = Mock()
        with (patch.object(Server_AITC, "setup_logging", return_value=Mock()),
              patch("runtime.create_application", return_value=app),
              patch("signal.signal"), patch("app.run_history.record") as record,
              patch.dict(os.environ, {}, clear=True),
              patch("runtime.plan_core.start_read_bridge", side_effect=ImportError) as start):
            Server_AITC.main()
            start.assert_not_called()
            os.environ["AITC_PLAN_BRIDGE_ENABLED"] = "1"
            Server_AITC.main()
            start.assert_not_called()
            os.environ.update(AITC_PLAN_BRIDGE_PORT="18095", AITC_PLAN_BRIDGE_ROAD="1700452")
            Server_AITC.main()
            start.assert_called_once_with(app, port=18095, road="1700452", name=None)
            self.assertEqual(app.run.call_count, 3)
            self.assertEqual(record.call_count, 6)

    def test_cannot_steal_tcp_or_http_port_or_require_mcp(self):
        app = Mock()
        app.http_server.port, app.tcp_server.port = 10001, 10002
        with (patch.dict(os.environ, AITC_CORE_READ_KEY=token_hex(32)),
              patch("core.mcp.bridge.PlanBridge") as bridge):
            for port in (10001, 10002):
                with self.assertLogs(level="WARNING"):
                    serve(app, port=port, road="1700452")
            bridge.assert_not_called()
        self.assertEqual(app.tcp_server.serve_forever.call_count, 2)

    def test_unavailable_port_does_not_stop_core(self):
        from threading import Event
        app, observed = Mock(), Event()
        app.tcp_server.serve_forever.side_effect = lambda: self.assertTrue(observed.wait(5))
        with (create_server(("127.0.0.1", 0)) as used,
              patch.dict(os.environ, AITC_CORE_READ_KEY=token_hex(32)),
              patch("runtime.plan_core.logging.warning", side_effect=lambda *_: observed.set())):
            serve(app, port=used.getsockname()[1], road="1700452")
        app.start.assert_called_once()
        app.stop.assert_called_once()

    def test_single_road_means_exactly_one(self):
        for roads in ({}, {"1700452": "A", "1700453": "B"}):
            with self.assertRaises(PermissionError):
                plan_scope(ReadScope("probe", "v1", roads, {GENERATED}))

    def test_optional_adapter_failure_never_changes_serving_or_hides_core_error(self):
        from contextlib import ExitStack
        import sys
        from threading import Event
        from agents.plan_bridge import PlanBridge as old
        from core.mcp.bridge import PlanBridge

        self.assertIs(old, PlanBridge)
        for case in ("missing_sdk", "failed", "held"):
            with self.subTest(guard=case), ExitStack() as stack:
                app, ready, release = Mock(), Event(), Event()
                app.http_server.port, app.tcp_server.port = 10001, 10002
                key = token_hex(32)
                stack.enter_context(patch.dict(os.environ, AITC_CORE_READ_KEY=key))
                warning = stack.enter_context(patch("logging.warning", side_effect=lambda *_: ready.set()))

                def serve_control():
                    self.assertTrue(ready.wait(5))
                    release.set()
                    raise RuntimeError("core-only-error")

                def held(*args, **kwargs):
                    ready.set()
                    if not release.wait(8):
                        raise TimeoutError("主循环被适配器卡住")
                    raise RuntimeError("adapter-only-error")

                if case == "missing_sdk":
                    stack.enter_context(patch.dict(sys.modules, {"mcp.server.mcpserver": None}))
                else:
                    bridge = stack.enter_context(patch("core.mcp.bridge.PlanBridge",
                        side_effect=held if case == "held" else RuntimeError("adapter-only-error")))
                app.tcp_server.serve_forever.side_effect = serve_control
                try:
                    with self.assertRaisesRegex(RuntimeError, "core-only-error"):
                        serve(app, port=18095, road="1900001")
                finally:
                    release.set()
                app.start.assert_called_once()
                app.tcp_server.serve_forever.assert_called_once()
                app.stop.assert_called_once()
                warning.assert_called_once_with("只读 MCP 不可用，Core 继续运行")
                if case != "missing_sdk":
                    self.assertIs(bridge.call_args.args[0], app.http_server.query_service)
                    self.assertEqual(bridge.call_args.kwargs["grants"][key].roads, {"1900001": "1900001"})
