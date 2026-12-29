"""真实本机 HTTP + SQLite 和 Harness。模型、Core 结果仓为受控夹具。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from http.client import HTTPConnection
import json
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from agents.observation_queries import GENERATED
from agents.ops_backend import ReadScope
from agents.ops_memory import OpsMemory
from agents.plan_service import PlanService
from app.core.models import ToolResponse
from app.core.tool_registry import ToolRegistry
from models import ModelGateway
from models.providers import MockProvider
from models.schemas import ModelResponse

ROAD = "1900001"
DIRECT = dict(intent=GENERATED, cross_id=ROAD)
ASK = dict(request_text="演示路口最近生成的配时")
PUBLISHED = dict(status="published", cross_id=ROAD, batch_id="b1", plan=dict(program="3", greens=[0, 53]),
                 sources={"plan": "result_warehouse"})


def _turn(reply):
    memory = reply["meta"]["memory"]
    return dict(conversation_id=memory["conversation_id"], after_turn=memory["turn"])


def _decision(reply, action="confirm"):
    return dict(memory=_turn(reply), approval=dict(reply["data"]["approval"], action=action))


class PlanServiceTests(unittest.TestCase):
    def setUp(self):
        self.now = 1800000000
        root = Path(self.enterContext(TemporaryDirectory()))
        self.memory = OpsMemory(root / "sessions.db", ttl_seconds=600, clock=lambda: self.now)
        self.addCleanup(self.memory.close)
        self.scope = ReadScope("private-core", "r1", {ROAD: "演示路口"}, {GENERATED})
        self.core = Mock()
        self.core.scope.side_effect = lambda: self.scope
        self.core.invoke_scoped.return_value = ToolResponse.ok("已入仓", PUBLISHED).to_dict()
        self.provider = MockProvider()
        self.provider.invoke = Mock(return_value=ModelResponse(content=json.dumps({"goals": [GENERATED]})))
        self.token, self.other = token_hex(32), token_hex(32)
        self.enterContext(patch("agents.ops_agent.backup_gateway", side_effect=AssertionError("禁止环境备用模型")))
        self.local = self.enterContext(patch("datahub.archive.verified_day", side_effect=AssertionError("本地日包")))
        self.launch()

    def launch(self):
        self.app = PlanService(sessions={self.token: self.core, self.other: self.core}, memory=self.memory,
                               gateway=ModelGateway(self.provider)).start()
        self.addCleanup(self.app.stop)

    def query(self, body, *, token=None, status=200, path="/api/agent/query", **headers):
        with closing(HTTPConnection(*self.app.address, timeout=15)) as conn:
            auth = "Bearer " + (token or self.token)
            conn.request("POST", path, body=json.dumps(body).encode() if isinstance(body, dict) else body,
                         headers={"Authorization": auth, "Content-Type": "application/json", **headers})
            response = conn.getresponse()
            self.assertEqual(response.status, status)
            raw = response.read().decode()
            self.assertNotIn("private-", raw)
            self.assertNotIn(self.token, raw)
            return json.loads(raw)

    def test_direct_no_model_no_match_and_backend_unavailable_are_different(self):
        with closing(HTTPConnection(*self.app.address, timeout=5)) as conn:
            conn.request("GET", "/health")
            self.assertEqual(json.load(conn.getresponse()), {"status": "ok"})
        result = self.query(DIRECT)
        self.assertEqual(result["data"], PUBLISHED)
        self.assertEqual(result["meta"]["trace"]["model_usage"]["calls"], 0)
        self.core.invoke_scoped.return_value = ToolResponse.ok("未命中", {"cross_id": ROAD, "status": "no_match"}).to_dict()
        self.assertEqual(self.query(DIRECT)["data"]["status"], "no_match")
        self.core.invoke_scoped.side_effect = TimeoutError("private-timeout")
        self.assertEqual(self.query(DIRECT, status=503)["data"]["status"], "unavailable")
        self.provider.invoke.assert_not_called()
        self.assertEqual(self.core.invoke_scoped.call_count, 3)

    def test_plan_wrong_session_confirm_repeat_and_trace(self):
        plan = self.query(ASK)
        self.assertEqual(plan["data"]["status"], "confirmation_required")
        request = _decision(plan)
        self.core.invoke_scoped.assert_not_called()
        self.assertEqual(self.query(request, token=self.other)["meta"]["memory"]["state"], "not_found")
        self.core.invoke_scoped.assert_not_called()
        # 单步确认直接用工具摘要，模型中断也不重复读仓。
        self.provider.invoke.side_effect = TimeoutError("private-model")
        completed = self.query(request)
        self.assertEqual(completed["data"], PUBLISHED)
        self.provider.invoke.assert_called_once()
        self.core.invoke_scoped.assert_called_once_with(GENERATED, {"cross_id": ROAD}, expected_scope=self.scope.ref)
        self.assertEqual(self.query(request)["meta"]["memory"]["state"], "conflict")
        self.core.invoke_scoped.assert_called_once()
        trace = completed["meta"]["trace"]
        self.assertNotEqual(trace["query_trace_id"], plan["meta"]["trace"]["query_trace_id"])
        for key in ("login_ref", "authority_ref", "plan_ref", "plan_version", "session_ref"):
            self.assertEqual(trace[key], plan["meta"]["trace"][key])
        tool, = (step for step in trace["steps"] if step["name"] == "tool")
        self.assertTrue(tool["tool_call_id"])
        self.assertEqual(tool["arguments"], {"cross_id": ROAD})
        self.assertEqual(tool["batch_id"], "b1")

    def test_cancel_expiry_modified_old_plan_and_concurrency(self):
        plan = self.query(ASK)
        newer = self.query({**_decision(plan, "modify"), **ASK})
        self.assertEqual(self.query(_decision(plan))["meta"]["memory"]["state"], "conflict")
        self.assertEqual(self.query(_decision(newer, "cancel"))["data"]["status"], "cancelled")
        self.assertEqual(self.query(_decision(newer))["meta"]["memory"]["state"], "conflict")
        stale = _decision(self.query(ASK))
        self.now += 301
        self.assertEqual(self.query(stale)["meta"]["memory"]["state"], "expired")
        self.core.invoke_scoped.assert_not_called()
        request = _decision(self.query(ASK))
        with ThreadPoolExecutor(max_workers=2) as pool:
            states = list(pool.map(lambda _: self.query(request)["data"]["status"], range(2)))
        self.assertCountEqual(states, ["published", "clarify"])
        self.core.invoke_scoped.assert_called_once()

    def test_no_other_endpoints_authorization_or_argument_override(self):
        self.query(DIRECT, status=404, path="/api/control")
        self.query(DIRECT, status=403, Origin="http://localhost")
        self.query(DIRECT, status=401, token=self.token[::-1])
        self.query(dict(DIRECT, cross_id="1900002"), status=403)
        self.query(b'{"intent":"query_latest_plan","cross_id":"1900002","cross_id":"1900001"}', status=400)
        for field in ("scope_ref", "source", "session", "endpoint", "token", "date", "all_roads", "arguments"):
            self.query({**DIRECT, field: "x"}, status=400)
            self.query({**ASK, field: "x"}, status=400)
        for intent in ("query_latest_send", "diagnose_round", "green_wave.update", "signal_timing", "agent.tools"):
            self.query(dict(DIRECT, intent=intent), status=400)
        self.query(dict(ASK, memory={"recall": True}), status=400)
        self.provider.invoke.assert_not_called()
        self.core.invoke_scoped.assert_not_called()

    def test_send_or_history_or_bad_tool_cannot_become_a_current_plan(self):
        for request in ("1900001 最近发了什么", "1900001 推给信号机的方案", "1900001 2026-11-25 08:00 的方案"):
            self.assertEqual(self.query(dict(request_text=request))["data"]["status"], "clarify")
        self.provider.invoke.return_value = ModelResponse(content='{"goals":["query_latest_send"]}')
        self.assertEqual(self.query(ASK)["data"]["status"], "clarify")
        self.provider.invoke.side_effect = TimeoutError("private-model")
        self.assertIn("模型不可用", self.query(ASK)["summary"])
        self.core.invoke_scoped.assert_not_called()

    def test_no_legacy_backend_local_archive_or_reuse_across_source_and_restart(self):
        for invalid in (None, ToolRegistry()):
            with self.assertRaises(ValueError):
                PlanService(sessions={self.token: invalid}, memory=self.memory)
        with self.assertRaises(ValueError):
            PlanService(sessions={"weak": self.core}, memory=self.memory)
        for change in (dict(source="private-other"), dict(revision="r2")):
            request = _decision(self.query(ASK))
            self.scope = replace(self.scope, **change)
            self.assertEqual(self.query(request)["meta"]["memory"]["state"], "not_found")
        request = _decision(self.query(ASK))
        self.app.stop()
        self.launch()
        self.assertEqual(self.query(request)["meta"]["memory"]["state"], "not_found")
        self.scope = replace(self.scope, tools={GENERATED, "query_latest_send"})
        self.query(ASK, status=403)
        self.core.scope.side_effect = ConnectionError("private-endpoint")
        self.query(ASK, status=503)
        self.query(DIRECT, status=503)
        self.local.assert_not_called()
        self.core.invoke_scoped.assert_not_called()

    def test_logout_and_scope_revocation_in_flight_discard_evidence(self):
        for logout in (False, True):
            pending, release = Event(), Event()

            def read(*args, **kwargs):
                pending.set()
                release.wait(timeout=5)
                return ToolResponse.ok("private-redacted", PUBLISHED).to_dict()

            self.core.invoke_scoped.side_effect = read
            with ThreadPoolExecutor(max_workers=1) as pool:
                waiting = pool.submit(self.query, DIRECT, status=403)
                self.assertTrue(pending.wait(timeout=5))
                if logout:
                    self.app.revoke(self.token)
                else:
                    self.scope = replace(self.scope, revision="revoked")
                release.set()
                self.assertNotIn("batch_id", str(waiting.result()))
        self.query(DIRECT, status=401)
        self.assertEqual(self.core.invoke_scoped.call_count, 2)

    def test_reauthorization_requires_new_plan_and_evidence_even_for_remembered_road(self):
        draft = self.query(dict(request_text="最新生成的配时", memory={"new": True, "remember": True}))
        self.assertEqual(draft["data"]["status"], "clarify")
        self.provider.invoke.return_value = ModelResponse(content='{"goals":[],"reference":"pending"}')
        plan = self.query(dict(request_text=ROAD, memory=_turn(draft)))
        self.assertEqual(plan["data"]["status"], "confirmation_required")
        self.core.invoke_scoped.assert_not_called()
        first = self.query(_decision(plan))
        remembered = _turn(first)
        self.assertTrue(self.memory.compact_once())
        self.provider.invoke.return_value = ModelResponse(content=json.dumps({"goals": [GENERATED], "reference": "road"}))
        again = dict(request_text="同一口最新的入仓方案", memory={"new": True, "from": dict(remembered, turn=3)})
        self.assertEqual(self.query(again, token=self.other)["meta"]["memory"]["state"], "not_found")
        next_plan = self.query(again)
        self.assertNotEqual(_turn(next_plan)["conversation_id"], remembered["conversation_id"])
        self.assertEqual(next_plan["data"]["status"], "confirmation_required")
        self.core.invoke_scoped.assert_called_once()
        self.core.invoke_scoped.return_value = ToolResponse.ok("新批次", dict(PUBLISHED, batch_id="b2")).to_dict()
        latest = self.query(_decision(next_plan))
        self.assertEqual(latest["data"]["batch_id"], "b2")
        self.assertEqual(self.core.invoke_scoped.call_count, 2)
        self.assertGreater(latest["meta"]["trace"]["host_ms"], 0)

    def test_missing_store_or_forged_approval_does_not_trigger_stateless_execution(self):
        request = _decision(self.query(ASK))
        forged = dict(request, approval=dict(request["approval"], version=99))
        self.assertEqual(self.query(forged)["meta"]["memory"]["state"], "conflict")
        self.query(dict(request, cross_id=ROAD), status=400)
        self.app.memory = None
        self.assertEqual(self.query(request)["meta"]["memory"]["state"], "unavailable")
        self.core.invoke_scoped.assert_not_called()

    def test_ambiguous_confirmation_does_not_claim_plan_or_consult_core(self):
        request = _decision(self.query(ASK))
        self.core.scope.reset_mock()
        ambiguous = json.dumps(request).replace('"action": "confirm"', '"action":"cancel","action":"confirm"').encode()
        self.assertEqual(self.query(ambiguous, token="bad", status=401)["data"]["status"], "rejected")
        self.assertEqual(self.query(ambiguous, status=400)["data"]["status"], "rejected")
        self.core.scope.assert_not_called()
        self.core.invoke_scoped.assert_not_called()
        self.assertEqual(self.query(request)["data"], PUBLISHED)
        self.core.invoke_scoped.assert_called_once()
