"""旧业务 HTTP 契约必须在未装配智能体时独立工作。"""

from http.client import HTTPConnection
import json
import unittest
from unittest.mock import Mock

from runtime.http_server import HttpRuntimeServer


class HttpCoreBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.timing = Mock()
        self.timing.generate.return_value = {"signal_timing": [28, 53]}
        self.wave = Mock()

    def start_server(self, harness=None, **services):
        self.server = HttpRuntimeServer(
            host="127.0.0.1", port=0, agent_harness=harness, ingestor=None,
            config_service=None, query_service=None, **services,
        )
        self.server.start()
        self.addCleanup(self.server.stop)

    def request(self, method, path, body=None, **headers):
        conn = HTTPConnection(*self.server.address, timeout=5)
        try:
            conn.request(method, path, json.dumps(body) if body is not None else None, headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_single_intersection_adapter_is_the_same_without_agent(self):
        from app.core.tools import SingleIntersectionSignalTimingTool
        from core.signal_timing import SingleIntersectionSignalTimingTool as Adapter
        import Lambdas
        from control.single_point import plan_generator
        from lib.control_functions.dqn_control import call_dqn_select
        from runtime import application

        self.assertIs(SingleIntersectionSignalTimingTool, Adapter)
        self.assertIs(application.SingleIntersectionSignalTimingTool, Adapter)
        default = plan_generator.SinglePointPlanGenerator().signal_timing_tool
        self.assertIs(type(default), Adapter)
        self.assertIs(default.lambdas, Lambdas)
        self.assertIs(default.dqn_select, call_dqn_select)
        select = Mock(return_value=([28, 53], {}, {}, []))
        clock = Mock(return_value=123.5)
        tool = Adapter(lambdas_module=Mock(map_lambda={}), dqn_select=select, clock=clock)
        self.start_server(signal_timing_tool=tool)
        self.assertIs(self.server.traffic_handlers.signal_timing_tool, tool)
        status, reply = self.request("POST", "/api/signal-timing", {
            "cross_id": " 1700035 ", "traffic_vector": [4, 1],
            "traffic_vector_duration2": [2, 0], "queue_vector": {},
        })
        self.assertEqual((status, reply["result"]["signal_timing"]), (200, [28, 53]))
        select.assert_called_once()
        clock.assert_called_once_with()
        request, = select.call_args.args
        self.assertEqual((request.cross_id, request.current_time), ("1700035", 123.5))
        self.assertEqual((request.traffic_vector, request.traffic_vector_duration2), ([4, 1], [2, 0]))
        self.assertEqual(self.request("POST", "/api/signal-timing", {"cross_id": ""})[0], 400)
        select.assert_called_once()

    def test_single_intersection_adapter_does_not_hide_failures(self):
        from core.signal_timing import SingleIntersectionSignalTimingTool

        select = Mock(side_effect=RuntimeError("selector failed"))
        tool = SingleIntersectionSignalTimingTool(lambdas_module=Mock(map_lambda={}), dqn_select=select)
        with self.assertRaisesRegex(RuntimeError, "selector failed"):
            tool.generate("1700035", current_time=0, traffic_vector=[], traffic_vector_duration2=[],
                          queue_vector={})
        select.assert_called_once()
        self.assertEqual(select.call_args.args[0].current_time, 0)

    def test_without_agent_preserves_core_contracts(self):
        self.start_server(signal_timing_tool=self.timing, green_wave_service=self.wave)
        self.assertEqual(self.request("POST", "/api/agent/query", {})[0], 503)
        self.assertEqual(self.request("GET", "/api/agent/calls")[0], 503)
        self.assertEqual(self.request("GET", "/api/signal-timing")[0], 405)
        self.assertEqual(self.request("POST", "/api/signal-timing", {"cross_id": " "})[0], 400)
        self.assertEqual(
            self.request("POST", "/api/signal-timing", {"cross_id": " 1700035 ", "plan": 3}),
            (200, {"status": "success", "cross_id": "1700035", "result": {"signal_timing": [28, 53]}}),
        )
        self.timing.generate.assert_called_once_with(cross_id="1700035", plan=3)
        corridor = {"corridor_id": "demo"}
        for method, path, body, op, args in (
            ("GET", "/api/green-wave/status", None, "status", ()),
            ("GET", "/api/green-wave/plan", None, "plan", ()),
            ("GET", "/api/green-wave/config", None, "config", (None,)),
            ("GET", "/api/green-wave/config/demo", None, "config", ("demo",)),
            ("GET", "/green_wave/demo", None, "get_corridor", ("demo",)),
            ("POST", "/green_wave/validate", corridor, "validate_corridor", (corridor,)),
            ("POST", "/green_wave/update", corridor, "update_corridor", (corridor,)),
            ("POST", "/green_wave/delete", {"corridor_id": " demo "}, "delete_corridor", ("demo",)),
            ("PATCH", "/green_wave/demo/enabled", {"enabled": False}, "set_corridor_enabled", ("demo", False)),
        ):
            with self.subTest(path=path):
                fn = getattr(self.wave, op)
                fn.return_value = {"operation": op}
                self.assertEqual(self.request(method, path, body), (200, fn.return_value))
                fn.assert_called_with(*args)
        self.wave.list_corridors.return_value = {"items": []}
        for query, full in (("", False), ("?full=false", False), ("?full=0", True)):
            self.assertEqual(self.request("GET", "/green_wave" + query), (200, {"items": []}))
            self.wave.list_corridors.assert_called_with(full=full)

    def test_no_agent_does_not_relax_input_or_origin_checks(self):
        self.start_server(green_wave_service=self.wave)
        self.assertEqual(self.request("POST", "/api/signal-timing", {})[0], 503)
        self.assertEqual(self.request("POST", "/green_wave/update", {}, Origin="https://example.org")[0], 403)
        self.assertEqual(self.request("PATCH", "/green_wave/demo/enabled", {"enabled": 1})[0], 400)
        self.assertEqual(self.request("POST", "/green_wave/delete", {})[0], 400)
        self.assertEqual(self.request("GET", "/green_wave/update")[0], 405)
        self.assertFalse(self.wave.mock_calls)

    def test_explicit_services_win_and_errors_remain_sanitized(self):
        from agents.harness import AgentHarness

        legacy = AgentHarness(signal_timing_tool=Mock(), green_wave_service=Mock())
        self.start_server(legacy, signal_timing_tool=self.timing, green_wave_service=self.wave)
        self.timing.generate.side_effect = RuntimeError("private detail")
        result = self.request("POST", "/api/signal-timing", {"cross_id": "1700035"})
        self.assertEqual(result, (500, {"error": "internal server error"}))
        self.wave.update_corridor.side_effect = ValueError("invalid corridor")
        self.assertEqual(self.request("POST", "/green_wave/update", {}), (400, {"error": "invalid corridor"}))
        legacy.signal_timing_tool.generate.assert_not_called()
        legacy.green_wave_service.update_corridor.assert_not_called()

    def test_legacy_injection_routes_around_harness_and_keeps_ops_read_only(self):
        from agents.harness import AgentHarness

        harness = AgentHarness(signal_timing_tool=self.timing, green_wave_service=self.wave)
        harness.handle = Mock(side_effect=AssertionError("unexpected Agent routing"))
        self.start_server(harness)
        self.wave.plan.return_value = {"plan": []}
        self.assertEqual(self.request("GET", "/api/green-wave/plan"), (200, {"plan": []}))
        self.assertEqual(self.request("POST", "/api/signal-timing", {"cross_id": "1700035"})[0], 200)
        self.assertEqual(self.request("POST", "/api/agent/query", {"intent": "green_wave.update"})[0], 400)
        self.wave.update_corridor.assert_not_called()
        harness.handle.assert_not_called()
