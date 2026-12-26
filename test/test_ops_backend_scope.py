"""远端契约通过进程内 Core 替身验证，不连接 MCP、模型或实际交通系统。"""

from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from agents.harness import AgentHarness
from agents.observation_queries import GENERATED, PASSAGES
from agents.ops_agent import OpsAgent
from agents.ops_backend import ReadScope, ScopedDiagnostics
from agents.ops_conversation import handle_conversation
from agents.ops_memory import OpsMemory
from agents.ops_routing import SEND, WHY
from agents.tools import DataQueryTools
from app.core.models import ToolResponse
from app.core.tool_registry import ToolRegistry
from models import ModelGateway
from models.providers import MockProvider
from models.schemas import ModelResponse

ROAD = "1900001"
LOCAL = "1900002"
DAY = "2026-11-25"
ASK = "演示路口最近生成的配时"
ARGS = {"cross_id": ROAD}


class BackendScopeTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = OpsMemory(root / "ops.db", ttl_seconds=600)
        self.addCleanup(self.store.close)
        self.scope = ReadScope("core-demo", "rev-1", {ROAD: "演示路口"}, {GENERATED, PASSAGES, SEND, WHY})
        self.core = DataQueryTools.register_diagnostics(ToolRegistry())
        self.core.invoke = Mock(return_value=ToolResponse.ok("查到结果", dict(ARGS, status="published")).to_dict())
        self.provider = MockProvider()
        self.backend = ScopedDiagnostics(self.core, lambda: self.scope)
        self.agent = AgentHarness(ops_gateway=ModelGateway(self.provider), ops_backend=self.backend,
                                  ops_roads={LOCAL: "演示路口", ROAD: "错误路名"})
        self.enterContext(patch("datahub.archive.verified_day", side_effect=AssertionError("读取了本地日包")))

    def query(self, question=ASK, goals=(GENERATED,), *, after=None, **kwargs):
        body = {"memory": {"new": True}}
        if after:
            ref = after["meta"]["memory"]
            body["memory"] = dict(conversation_id=ref["conversation_id"], after_turn=ref["turn"])
        if question:
            self.provider.invoke = Mock(return_value=ModelResponse(content=json.dumps(dict(goals=goals, **kwargs))))
            body["request_text"] = question
        else:
            body["approval"] = dict(after["data"]["approval"], action="confirm")
        return handle_conversation(self.agent, body, self.store, "operator")

    def test_authoritative_name_and_confirmation_without_local_fallback(self):
        planned = self.query()
        self.assertEqual(planned["data"]["status"], "confirmation_required")
        self.assertEqual(planned["data"]["plan"]["cross_id"], ROAD)
        self.assertNotIn("core-demo", str(planned))
        self.core.invoke.assert_not_called()
        result = self.query(None, after=planned)
        self.assertEqual(result["data"]["status"], "published")
        self.core.invoke.assert_called_once_with(GENERATED, ARGS)
        self.assertEqual(self.query(f"{LOCAL} 最近生成的配时")["data"]["status"], "clarify")
        self.assertEqual(self.core.invoke.call_count, 1)

    def test_confirmation_refuses_changed_scope_or_unavailable_source(self):
        original = self.scope
        for delta in ({"source": "other"}, {"revision": "rev-2"}, {"roads": {}},
                      {"tools": {SEND}}, {"all_roads": True}, None):
            with self.subTest(change=delta):
                self.scope = original
                planned = self.query()
                self.scope = replace(original, **delta) if delta else None
                self.assertEqual(self.query(None, after=planned)["data"]["status"], "clarify")
        self.core.invoke.assert_not_called()

    def test_explicit_and_registry_calls_share_limits_including_whole_archive(self):
        invoke = self.agent.ops_agent.registry.invoke
        for args in (dict(ARGS, all_roads=True), dict(all_roads=True), {"cross_id": LOCAL}):
            with self.assertRaises((ValueError, PermissionError)):
                invoke(PASSAGES, dict(args, date=DAY, time="08:00"))
        self.assertEqual(self.agent.handle_query(dict(intent=GENERATED, cross_id=LOCAL))["status"], "error")
        self.core.invoke.assert_not_called()
        self.scope = replace(self.scope, all_roads=True)
        args = dict(date=DAY, time="08:00", all_roads=True)
        invoke(PASSAGES, args)
        self.core.invoke.assert_called_once_with(PASSAGES, args)
        self.scope = replace(self.scope, tools={SEND})
        self.assertEqual(self.query()["data"]["status"], "clarify")
        self.assertEqual(self.agent.handle_query(dict(intent=GENERATED, **ARGS))["status"], "error")
        self.assertEqual(self.core.invoke.call_count, 1)

    def test_scope_error_sanitized_and_invoke_only_proxy_cannot_use_local_directory(self):
        for provider in (Mock(side_effect=TimeoutError("/secret")), lambda: {}, None):
            self.backend.scope = provider
            reply = self.query()
            self.assertEqual(reply["data"]["status"], "clarify")
            self.assertNotIn("/secret", str(reply))
        proxy = Mock(spec=["invoke"])
        result = OpsAgent(ops_backend=proxy, roads={ROAD: "演示路口"}).run(ARGS, GENERATED)
        self.assertEqual(result["status"], "error")
        proxy.invoke.assert_not_called()
        self.core.invoke.assert_not_called()

    def test_core_rechecks_scope_during_dispatch_and_drops_stale_result(self):
        before = self.scope.ref
        self.scope = replace(self.scope, revision="rev-2")
        with self.assertRaises(PermissionError):
            self.backend.invoke_scoped(GENERATED, ARGS, expected_scope=before)
        self.core.invoke.assert_not_called()

        def changed(*_):
            self.scope = replace(self.scope, revision="rev-3")
            return ToolResponse.ok("stale-secret", dict(ARGS, status="published")).to_dict()

        self.core.invoke.side_effect = changed
        reply = self.agent.handle_query(dict(intent=GENERATED, **ARGS))
        self.assertEqual(reply["status"], "error")
        self.assertNotIn("stale-secret", str(reply))
        self.core.invoke.assert_called_once()

    def test_change_between_two_tools_keeps_first_and_denies_second(self):
        plan = self.query(f"{ROAD} {DAY} 08:00 先查发送再看原因", [SEND, WHY])
        self.core.invoke.return_value = ToolResponse.ok(
            "发送已查", dict(ARGS, status="sent", sent=[dict(at=DAY + "T08:00:23", batch_id="b1")],
                          files_checked={"send": {"state": "matched"}}),
        ).to_dict()
        first = self.backend.invoke_scoped

        def revoke(*args, **kwargs):
            reply = first(*args, **kwargs)
            self.scope = replace(self.scope, tools={SEND})
            return reply

        self.backend.invoke_scoped = revoke
        reply = self.query(None, after=plan)
        self.assertEqual(self.core.invoke.call_count, 1)
        self.assertIn("发送已查", reply["summary"])
        self.assertEqual(reply["meta"]["completion"], "partial")
        self.assertEqual(self.query("继续", (), after=reply, reference="continue")["data"]["status"], "clarify")
        self.core.invoke.assert_called_once()

    def test_previous_road_cannot_cross_sources(self):
        completed = self.query(None, after=self.query())
        same = self.query("还是这个路口", after=completed, reference="road")
        self.assertEqual(same["data"]["status"], "confirmation_required")
        completed = self.query(None, after=same)
        self.scope = replace(self.scope, source="other")
        changed = self.query("还是这个路口", after=completed, reference="road")
        self.assertEqual(changed["data"]["status"], "clarify")
        self.assertEqual(self.core.invoke.call_count, 2)

    def test_no_permission_fields_on_model_or_tool_input(self):
        with self.assertRaises(ValueError):
            replace(self.scope, revision="")
        with self.assertRaises(ValueError):
            replace(self.scope, tools={"green_wave.delete"})
        with self.assertRaises(ValueError):
            self.agent.ops_agent.registry.invoke(GENERATED, dict(ARGS, scope_ref=self.scope.ref))
        with self.assertRaises(ValueError):
            self.backend.invoke_scoped(GENERATED, dict(ARGS, path="other"), expected_scope=self.scope.ref)
        self.assertEqual(self.query(scope_ref=self.scope.ref)["data"]["status"], "clarify")
        self.core.invoke.assert_not_called()
