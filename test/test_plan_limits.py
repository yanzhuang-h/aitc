"""隔离入口的换源、失联与误规划回归。走真实 HTTP，目录桩刻意在请求中途变更。"""
from contextlib import closing
from dataclasses import replace
from http.client import HTTPConnection
import json
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from agents.observation_queries import GENERATED
from agents.ops_backend import ReadScope
from agents.ops_memory import OpsMemory
from agents.ops_trace import step
from agents.plan_service import PlanService
from app.core.models import ToolResponse
from models import ModelGateway
from models.providers import MockProvider
from models.schemas import ModelResponse

ROAD = "1900001"
DIRECT = {"intent": GENERATED, "cross_id": ROAD}


class PlanLimitsTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        memory = OpsMemory(root / "memory.db", ttl_seconds=600)
        self.addCleanup(memory.close)
        self.scope = ReadScope("first", "r1", {ROAD: "测试路口"}, {GENERATED})
        self.calls = 0
        self.scopes = lambda: self.scope

        def directory():
            with step("transport", operation="scope"):
                self.calls += 1
                return self.scopes()

        self.backend = Mock()
        self.backend.scope.side_effect = directory
        self.backend.invoke_scoped.return_value = ToolResponse.ok(
            "private-evidence", dict(cross_id=ROAD, batch_id="hidden-batch", status="published")
        ).to_dict()
        self.token = token_hex(32)
        gateway = ModelGateway(MockProvider([ModelResponse(content=json.dumps({"goals": [GENERATED]}))] * 10))
        self.app = PlanService(sessions={self.token: self.backend}, memory=memory, gateway=gateway).start()
        self.addCleanup(self.app.stop)

    def post(self, body):
        with closing(HTTPConnection(*self.app.address, timeout=10)) as conn:
            conn.request("POST", "/api/agent/query", json.dumps(body), {
                "Authorization": "Bearer " + self.token, "Content-Type": "application/json",
            })
            response = conn.getresponse()
            result = json.load(response)
            self.assertNotIn(self.token, str(result))
            return response.status, result

    def test_source_changed_before_read_refuses_even_same_road(self):
        self.scopes = lambda: self.scope if self.calls == 1 else replace(self.scope, source="second")
        code, result = self.post(DIRECT)
        self.assertIn(code, (403, 503))
        self.assertNotIn("private-evidence", str(result))
        self.backend.invoke_scoped.assert_not_called()

    def test_initial_and_final_directory_transports_share_query_trace(self):
        code, result = self.post(DIRECT)
        self.assertEqual(code, 200)
        trace = result["meta"]["trace"]
        scopes = [s for s in trace["steps"] if s.get("operation") == "scope"]
        self.assertEqual(len(scopes), self.calls)
        self.assertEqual(trace["model_usage"]["calls"], 0)

    def test_revoke_after_read_or_unavailable_still_has_redacted_trace(self):
        for after_read in (True, False):
            with self.subTest(after_read=after_read):
                self.backend.invoke_scoped.reset_mock()

                def scope():
                    if not after_read:
                        raise ConnectionError("private-endpoint")
                    return replace(self.scope, revision="r2") if self.backend.invoke_scoped.called else self.scope

                self.scopes = scope
                code, result = self.post(DIRECT)
                self.assertIn(code, (403, 503))
                self.assertNotIn("private-", str(result))
                self.assertNotIn("hidden-batch", str(result))
                trace = result["meta"]["trace"]
                self.assertEqual(trace["status"], "failed")
                self.assertTrue(trace["query_trace_id"])
                self.assertTrue(trace["request_id"])
                self.assertGreaterEqual(trace["host_ms"], 0)

    def test_model_must_not_relabel_sent_or_older_target_as_current(self):
        for suffix in ("最近发的是哪套方案", "前一批生成的方案", "不查入仓只查发送", "上周入仓的方案"):
            with self.subTest(suffix=suffix):
                code, result = self.post({"request_text": ROAD + " " + suffix})
                self.assertEqual(code, 200)
                self.assertEqual(result["data"]["status"], "clarify")
                self.assertNotIn("approval", result["data"])
        self.backend.invoke_scoped.assert_not_called()
