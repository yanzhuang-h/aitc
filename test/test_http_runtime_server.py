import http.client
import json
import unittest
from unittest.mock import Mock

from runtime import HttpRuntimeServer


class _Ingestor:
    def __init__(self):
        self.payloads = []

    def ingest_http(self, payload):
        self.payloads.append(payload)


class _ConfigService:
    def handle_request(self, _method, _path, _body):
        return None



class _QueryService:
    def result_snapshot(self):
        return [{"additional": {"tlLogic": {"id": "1300068", "programID": 3,
                                             "phase": [{"duration": 21}, {"duration": 42}]}}}], "B1"

    def get_controller_heartbeats(self):
        return {"1700035": {"status": "overdue", "last_stage_feedback_received_at": 1000.0}}

    def get_runtime_size(self, _kind):
        return 3
    def get_data_quality_snapshot(self):
        return {"total_issues": 2, "issues_by_kind": {"radar": 2}, "recent_issues": []}


class _SignalTimingTool:
    def __init__(self):
        self.calls = []

    def generate(self, **kwargs):
        self.calls.append(kwargs)
        return {"cross_id": kwargs["cross_id"], "signal_timing": [15, 20]}


class _QwenAgent:
    def __init__(self):
        self.calls = []

    def run(self, request):
        self.calls.append(request)
        return {"summary": "ok", "data": request}


class _ControlProcessAgent:
    def __init__(self):
        self.calls = []

    def run(self, request):
        self.calls.append(request)
        return {
            "summary": "ok",
            "data": {
                "steps": [
                    {"step": 1, "title": "任务与输入摘要", "llm_thought": "思考中", "data": {}}
                ]
            },
        }


class _QwenToolRouterAgent:
    def __init__(self):
        self.calls = []

    def run(self, request):
        self.calls.append(request)
        return {
            "status": "ok",
            "summary": "ok",
            "data": {"tool_name": "query_latest_results", "request_text": request["request_text"]},
            "meta": {"tool_name": "query_latest_results"},
        }


class _GreenWaveService:
    def status(self):
        return {"status": "success", "running": True}

    def config(self, corridor_id=None):
        return {"status": "success", "items": []}

    def plan(self):
        return {"status": "success", "plan": {}}

    def list_corridors(self, full=False):
        return {"status": "success", "items": []}

    def get_corridor(self, corridor_id):
        return {"status": "success", "corridor_id": corridor_id}

    def validate_corridor(self, body):
        return {"status": "success", "validated": True}

    def update_corridor(self, body):
        return {"status": "success", "saved": True}

    def delete_corridor(self, corridor_id):
        return {"status": "success", "enabled": False}

    def set_corridor_enabled(self, corridor_id, enabled):
        return {"status": "success", "enabled": enabled}


class HttpRuntimeServerTest(unittest.TestCase):
    def setUp(self):
        self.ingestor = _Ingestor()
        self.control_process_agent = _ControlProcessAgent()
        self.qwen_tool_router_agent = _QwenToolRouterAgent()
        self.server = HttpRuntimeServer(
            ops_planning=False,  # 旧版自然语言入口对照
            host="127.0.0.1",
            port=0,
            ingestor=self.ingestor,
            config_service=_ConfigService(),
            query_service=_QueryService(),
            signal_timing_tool=_SignalTimingTool(),
            qwen_agent=_QwenAgent(),
            control_process_agent=self.control_process_agent,
            qwen_tool_router_agent=self.qwen_tool_router_agent,
            green_wave_service=_GreenWaveService(),
        )
        self.server.start()

    def tearDown(self):
        self.server.stop()

    def _request(self, method, path, body=None):
        connection = http.client.HTTPConnection(*self.server.address, timeout=2)
        headers = {"Content-Type": "application/json"} if body is not None else {}
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        payload = json.loads(response.read().decode("utf-8"))
        connection.close()
        return response.status, payload

    def test_start_and_stop_are_repeatable_and_release_listener(self):
        first = self.server.address
        self.server.start()
        self.assertEqual(self.server.address, first)
        self.server.stop()
        self.server.stop()
        self.server.port = first[1]
        self.server.start()
        self.assertEqual(self.server.address, first)
        self.assertEqual(self._request("GET", "/health")[0], 200)

    def test_diagnostic_query_string_does_not_weaken_cache_or_log_policy(self):
        self.server.logger = Mock()
        client = http.client.HTTPConnection(*self.server.address, timeout=2)
        self.addCleanup(client.close)
        client.request("POST", "/api/agent/query?marker=fixture-private", body=b"{}")
        with client.getresponse() as response:
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            response.read()
        logs = str(self.server.logger.info.call_args_list)
        self.assertIn("/api/agent/query", logs)
        self.assertNotIn("fixture-private", logs)

    def test_call_history_is_private_even_with_a_query_string(self):
        self.server.logger = Mock()
        client = http.client.HTTPConnection(*self.server.address, timeout=2)
        self.addCleanup(client.close)
        client.request("GET", "/api/agent/calls?marker=private-calls")
        with client.getresponse() as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            response.read()
        self.assertNotIn("private-calls", str(self.server.logger.info.call_args_list))

    def test_post_ingests_radar_payload(self):
        status, payload = self._request("POST", "/radar", json.dumps({"deviceNo": "d1"}))

        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "success")
        self.assertEqual(self.ingestor.payloads, [{"deviceNo": "d1"}])

    def test_get_returns_radar_health(self):
        status, payload = self._request("GET", "/health")

        self.assertEqual(status, 200)
        self.assertEqual(payload["radar_cache_size"], 3)
        self.assertEqual(payload["data_quality"]["total_issues"], 2)


    def test_get_per_road_heartbeat_status(self):
        status, payload = self._request("GET", "/api/controller-heartbeats")
        self.assertEqual(status, 200)
        self.assertEqual(payload["1700035"]["status"], "overdue")
        self.assertEqual(payload["1700035"]["last_stage_feedback_received_at"], 1000.0)

    def test_get_root_returns_frontend_html(self):
        connection = http.client.HTTPConnection(*self.server.address, timeout=2)
        connection.request("GET", "/")
        response = connection.getresponse()
        payload = response.read().decode("utf-8")
        connection.close()

        self.assertEqual(response.status, 200)
        self.assertIn("AITC 路口方案查询", payload)

    def test_post_signal_timing_returns_result(self):
        status, payload = self._request("POST", "/api/signal-timing", json.dumps({"cross_id": "1300068"}))

        self.assertEqual(status, 200)
        self.assertEqual(payload["cross_id"], "1300068")
        self.assertEqual(payload["result"]["signal_timing"], [15, 20])

    def test_post_agent_signal_timing_returns_result(self):
        status, payload = self._request(
            "POST",
            "/api/agent/signal-timing",
            json.dumps({"cross_id": "1300068", "request_text": "请给出放行方案"}),
        )

        self.assertEqual(status, 200)
        self.assertEqual(payload["cross_id"], "1300068")
        self.assertEqual(payload["result"]["summary"], "ok")

    def test_post_control_process_returns_steps(self):
        status, payload = self._request(
            "POST",
            "/api/agent/control-process",
            json.dumps({"cross_id": "1300068", "request_text": "生成一次放行控制方案"}),
        )

        self.assertEqual(status, 200)
        self.assertEqual(payload["cross_id"], "1300068")
        self.assertEqual(payload["result"]["data"]["steps"][0]["title"], "任务与输入摘要")
        self.assertEqual(self.control_process_agent.calls[0]["cross_id"], "1300068")

    def test_post_agent_tools_returns_routed_tool(self):
        status, payload = self._request(
            "POST",
            "/api/agent/tools",
            json.dumps({"cross_id": "1300068", "request_text": "查询最新决策结果"}),
        )

        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "success")
        self.assertEqual(payload["cross_id"], "1300068")
        self.assertEqual(payload["result"]["meta"]["tool_name"], "query_latest_results")
        self.assertEqual(self.qwen_tool_router_agent.calls[0]["cross_id"], "1300068")

    def test_get_agent_tools_returns_405(self):
        status, payload = self._request("GET", "/api/agent/tools")

        self.assertEqual(status, 405)
        self.assertIn("multi-tool", payload["error"])

    def test_read_only_query_rejects_unknown_and_non_diagnostic_intents(self):
        self.server.agent_harness.ops_agent.registry.register("green_wave.update", "test", {}, self.fail)
        for intent in ("bogus", "green_wave.update", "agent.tools", "autonomous", ["ops_query"]):
            with self.subTest(intent=intent):
                status, response = self._request("POST", "/api/agent/query", json.dumps(
                    {"intent": intent, "cross_id": "1300068", "request_text": "查一下这个情况"}
                ))
                self.assertEqual(status, 400)
                self.assertIn("只读", response["error"])
        status, result = self._request("POST", "/api/agent/query", json.dumps(
            {"cross_id": "1300068", "request_text": "查一下这个情况"}
        ))
        self.assertEqual(status, 200)
        self.assertEqual(result["data"]["status"], "clarify")
        self.assertFalse(self.qwen_tool_router_agent.calls)

    def test_query_rejects_duplicate_keys_before_session_and_handler(self):
        self.server._session_scope = Mock(return_value=None)
        for body in (
            br'{"cross_id":"private-road","\u0063ross_id":"1300068","intent":"query_latest_plan"}',
            b'{"approval":{"action":"cancel","action":"confirm"}}',
            b'{"memory":{"nested":[{"turn":1,"turn":2}]}}',
            b'null', b'[]', b'{"bad":"\xff"}',
        ):
            status, reply = self._request("POST", "/api/agent/query?view=ops", body)
            self.assertEqual(status, 400)
            self.assertIn("error", reply)
            self.assertNotIn("private-road", str(reply))
        for values in (("-1",), ("2", "2"), ("xyz",)):
            conn = http.client.HTTPConnection(*self.server.address, timeout=2)
            try:
                conn.putrequest("POST", "/api/agent/query")
                for value in values:
                    conn.putheader("Content-Length", value)
                conn.endheaders(b"{}")
                self.assertEqual(conn.getresponse().status, 400)
            finally:
                conn.close()
        self.server._session_scope.assert_not_called()
        self.assertFalse(self.ingestor.payloads)

    def test_post_agent_query_reads_warehouse_without_legacy_router(self):
        status, payload = self._request(
            "POST",
            "/api/agent/query",
            json.dumps({"cross_id": "1300068", "request_text": "查询最新决策结果"}),
        )

        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["data"]["status"], "published")
        self.assertEqual(payload["data"]["plan"]["greens"], [21, 42])
        self.assertEqual(payload["data"]["batch_id"], "B1")
        self.assertFalse(self.qwen_tool_router_agent.calls)

    def test_get_agent_query_returns_405(self):
        status, payload = self._request("GET", "/api/agent/query")

        self.assertEqual(status, 405)
        self.assertIn("autonomous", payload["error"])

    def test_green_wave_plan_is_not_a_send_receipt(self):
        from unittest.mock import patch
        from control.synergy.green_wave_service import GreenWaveDataService, green_wave_coordination

        self.server.agent_harness.green_wave_service = GreenWaveDataService()
        saved = dict(green_wave_coordination._empty_state(),
                     green_plan_map={"demo": [30, 50]}, last_green_wave_send_time=120)
        with patch.multiple(green_wave_coordination, _ACTIVE_CORRIDOR_ID="next",
                            _GREEN_WAVE_STATE_MAP={"next": saved}, green_plan_map={"old": [20, 60]}):
            status, data = self._request("GET", "/api/green-wave/plan")
            _, clock = self._request("GET", "/api/green-wave/status")
        self.assertEqual(clock["last_coordination_time"], 120)
        self.assertIsNone(clock["last_send_time"])
        self.assertEqual(data["corridor_id"], "next")
        self.assertEqual(status, 200)
        self.assertEqual(data["plan"], {"demo": [30, 50]})
        self.assertEqual(data["source"], "green_plan_map")
        self.assertEqual(data["delivery_status"], "unverified")

    def test_get_green_wave_status_goes_through_harness(self):
        status, payload = self._request("GET", "/api/green-wave/status")

        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "success")
        self.assertEqual(payload["running"], True)

    def test_get_green_wave_list_goes_through_harness(self):
        status, payload = self._request("GET", "/green_wave")

        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "success")

    def test_get_green_wave_single_goes_through_harness(self):
        status, payload = self._request("GET", "/green_wave/lvbo_01")

        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "success")
        self.assertEqual(payload["corridor_id"], "lvbo_01")

    def test_patch_green_wave_enabled_goes_through_harness(self):
        status, payload = self._request(
            "PATCH",
            "/green_wave/lvbo_01/enabled",
            json.dumps({"enabled": False}),
        )

        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "success")
        self.assertEqual(payload["enabled"], False)

    def test_get_agent_calls_returns_log(self):
        # 先制造一次调用，再查询可观测记录
        self._request(
            "POST",
            "/api/agent/query",
            json.dumps({"cross_id": "1300068", "request_text": "查询最新决策结果"}),
        )
        status, payload = self._request("GET", "/api/agent/calls")

        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "success")
        self.assertGreaterEqual(payload["count"], 1)
        last = payload["calls"][-1]
        self.assertEqual(last["intent"], "ops_query")
        self.assertEqual(last["routed_by"], "registry")
        self.assertEqual(last["status"], "ok")


if __name__ == "__main__":
    unittest.main()
