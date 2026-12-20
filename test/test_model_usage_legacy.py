"""用本机 OpenAI 兼容端点核对旧 HTTP 入口的实际请求、重试和用量明细。"""

from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from agents.control_agent import ControlProcessAgent
from agents.harness import AgentHarness
from agents.qwen_agent import QwenSignalTimingAgent, QwenToolRouterAgent
from agents.tools import DataQueryTools
from app.core.tools.control_flow import CONTROL_STEPS
from models import OpenAICompatibleLLMClient, as_model_gateway
from models.usage_log import ModelUsageLog
from runtime import HttpRuntimeServer
from test.test_agent_tools import _QueryServiceStub
from test.test_http_runtime_server import _SignalTimingTool


class _Endpoint(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((self.path, body["model"]))
        n = len(self.server.requests)
        answer = next(self.server.answers, "PRIVATE_ANSWER")
        if answer == 503:
            self.send_error(503, "PRIVATE_ERROR")
            return
        payload = {
            "model": "served-model",
            "choices": [{"message": {"content": answer}}],
            "usage": {"prompt_tokens": n, "completion_tokens": 2, "total_tokens": n + 2},
        }
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode())

    def log_message(self, *args):
        pass


class LegacyModelUsageTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {"no_proxy": "127.0.0.1"}))
        endpoint = self.enterContext(HTTPServer(("127.0.0.1", 0), _Endpoint))
        self.requests = endpoint.requests = []
        worker = Thread(target=endpoint.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(endpoint.shutdown)
        self.endpoint = endpoint
        gateway = as_model_gateway(OpenAICompatibleLLMClient(
            base_url="http://%s:%d/v1" % endpoint.server_address,
            model="client-model", api_key="PRIVATE_KEY", max_retries=1, timeout_seconds=2,
        ))
        tools = DataQueryTools(_QueryServiceStub(), signal_timing_tool=_SignalTimingTool())
        harness = AgentHarness(
            qwen_tool_router_agent=QwenToolRouterAgent(gateway, tools),
            qwen_agent=QwenSignalTimingAgent(gateway, tools),
            control_process_agent=ControlProcessAgent(gateway),
            model_usage=ModelUsageLog(Path(self.enterContext(TemporaryDirectory()))),
        )
        self.server = HttpRuntimeServer(
            host="127.0.0.1", port=0, ingestor=None, config_service=None, query_service=None, agent_harness=harness,
        )
        self.server.start()
        self.addCleanup(self.server.stop)

    def request(self, path, body=None):
        with closing(HTTPConnection(*self.server.address, timeout=5)) as connection:
            connection.request("POST" if body else "GET", "/api/agent/" + path,
                               json.dumps(body) if body else None, {"Content-Type": "application/json"})
            response = connection.getresponse()
            payload = json.loads(response.read())
            self.assertEqual(response.status, 200, payload)
            return payload

    def test_invalid_tool_response_is_not_logged_verbatim(self):
        self.endpoint.answers = iter(['{"bad":"PRIVATE_MODEL_TEXT"}'])
        with self.assertLogs("aitc.qwen", level="WARNING") as log:
            self.request("tools", {"cross_id": "1300068", "request_text": "PRIVATE_INPUT"})
        self.assertNotIn("PRIVATE_", str(log.output))

    def test_each_http_attempt_is_counted_once_in_its_request(self):
        cases = [
            ("tools", "agent.tools", [503, '{"tool_name":"query_latest_results"}'],
             [("select", 1, "failed"), ("select", 2, "ok"), ("summary", 1, "ok")]),
            ("signal-timing", "agent.signal_timing", ['{"action":"signal.timing.single"}'],
             [("select", 1, "ok"), ("summary", 1, "ok")]),
            ("control-process", "control_process", [], [("explain", 1, "ok")] * len(CONTROL_STEPS)),
        ]
        expected = []
        for path, intent, answers, stages in cases:
            self.endpoint.answers = iter(answers)
            payload = self.request(path, {"cross_id": "1300068", "request_text": "PRIVATE_INPUT"})
            self.assertEqual(payload["result"]["summary"], "PRIVATE_ANSWER")
            if path != "control-process":
                self.assertEqual(payload["result"]["data"]["tool_result"]["status"], "ok")
            for stage, attempt, status in stages:
                n = len(expected) + 1
                usage = (n, 2, n + 2) if status == "ok" else None
                model = "served-model" if status == "ok" else "client-model"
                expected.append((intent, "model." + stage, attempt, status, model, usage))
            self.assertEqual(self.requests, [("/v1/chat/completions", "client-model")] * len(expected))

        details = self.request("usage/details")
        self.assertNotIn("PRIVATE_", json.dumps(details))
        calls = details["calls"]
        self.assertEqual(details["invalid_rows"], 0)
        self.assertEqual(details["process_write_errors"], 0)
        self.assertEqual(details["duplicate_rows"], 0)
        self.assertEqual(len({c["call_id"] for c in calls if c["call_id"]}), len(self.requests), details)
        traces = {c["query_trace_id"] for c in calls if c["query_trace_id"]}
        self.assertEqual(len(traces), len(cases))
        for _, intent, *_ in cases:
            self.assertEqual(len({c["query_trace_id"] for c in calls if c["intent"] == intent}), 1)
        actual = []
        for call in calls:
            u = call["usage"]
            usage = None if u is None else (u["prompt_tokens"], u["completion_tokens"], u["total_tokens"])
            actual.append((call["intent"], call["stage"], call["attempt"], call["status"], call["model"], usage))
        self.assertCountEqual(actual, expected)
