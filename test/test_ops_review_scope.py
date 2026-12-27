"""4B 单口复核边界。经宿主、会话确认和受限 Core 读取，两个模型均为离线桩。"""

from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
import unittest
from unittest.mock import Mock, patch

from agents.harness import AgentHarness
from agents.observation_queries import GENERATED, PASSAGES
from agents.ops_backend import ReadScope, ScopedDiagnostics
from agents.ops_conversation import handle_conversation
from agents.ops_memory import OpsMemory
from agents.ops_specialists import ReviewPolicy
from agents.tools import DataQueryTools
from app.core.models import ToolResponse
from app.core.tool_registry import ToolRegistry
from models import ModelGateway
from models.providers import MockProvider
from models.schemas import ModelResponse


ROAD = "1900407"
ARGS = {"cross_id": ROAD}
SUMMARY = f"{ROAD} 当前结果仓批次 b4，方案 3，各阶段 [28, 53] 秒。"
VERDICT = ModelResponse(content='{"verdict":"consistent"}')


class ReviewScopeTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = OpsMemory(root / "ops.db", ttl_seconds=600)
        self.addCleanup(self.store.close)
        self.scope = ReadScope("core-dev", "v1", {ROAD: "试验路口"}, {GENERATED, PASSAGES}, all_roads=True)
        self.core = DataQueryTools.register_diagnostics(ToolRegistry())
        self.published = ToolResponse.ok(SUMMARY, dict(
            ARGS, status="published", batch_id="b4", plan=dict(program=3, greens=[28, 53]),
            sources={"plan": "result_warehouse"},
        )).to_dict()
        self.core.invoke = Mock(return_value=self.published)
        self.backend = ScopedDiagnostics(self.core, lambda: self.scope)
        self.plan, self.expert = MockProvider(), MockProvider()
        self.expert.invoke = Mock(return_value=VERDICT)
        self.count = Mock(return_value=100)
        policy = ReviewPolicy(gateway=ModelGateway(self.expert), count_tokens=self.count,
                              token_budget=1024, timeout=1.0)
        self.agent = AgentHarness(ops_gateway=ModelGateway(self.plan), ops_backend=self.backend,
                                  ops_review=policy)
        self.enterContext(patch("datahub.archive.verified_day", side_effect=AssertionError("读取了本地归档")))

    def confirm(self, goals=(GENERATED,), question=f"{ROAD} 最近生成的配时", **options):
        proposal = json.dumps(dict(goals=goals, **options))
        self.plan.invoke = Mock(return_value=ModelResponse(content=proposal))
        body = dict(request_text=question, memory={"new": True})
        pending = handle_conversation(self.agent, body, self.store, "operator")
        self.assertEqual(pending["data"]["status"], "confirmation_required")
        self.expert.invoke.assert_not_called()
        self.core.invoke.assert_not_called()
        if goals == (GENERATED,):
            self.assertIn("单口专家", str(pending["data"]["plan"]["notices"]))
        ref = pending["meta"]["memory"]
        confirm = dict(memory=dict(conversation_id=ref["conversation_id"], after_turn=ref["turn"]),
                       approval=dict(pending["data"]["approval"], action="confirm"))
        return handle_conversation(self.agent, confirm, self.store, "operator")

    def check_review(self, expected, calls, *, revoked=False):
        reply = self.confirm()
        if revoked:
            # 核权失败时原结果和工具 Trace 都要撤下。模型故障且仍获授权才可原样降级。
            self.assertEqual(reply["status"], "error")
            self.assertIsNone(reply["data"])
            for marker in (ROAD, "result_facts", "evidence_ref", SUMMARY):
                self.assertNotIn(marker, str(reply))
            for event in reply["meta"]["trace"]["steps"]:
                self.assertIsNone(event.get("batch_id"))
                self.assertIsNone(event.get("decision_trace_id"))
        else:
            self.assertEqual(reply["data"], self.published["data"])
            self.assertEqual(reply["summary"], SUMMARY)
        self.core.invoke.assert_called_once_with(GENERATED, ARGS)
        self.assertEqual(self.expert.invoke.call_count, calls)
        review = reply["meta"]["review"]
        self.assertEqual(review["status"], expected)
        if expected != "completed":
            self.assertNotIn("verdict", review)
        return reply

    def test_review_bound_to_this_call_and_current_scope(self):
        self.published["data"]["diagnostic_note"] = "private-extra"
        reply = self.check_review("completed", 1)
        trace = reply["meta"]["trace"]
        tool, = [event for event in trace["steps"] if event["name"] == "tool"]
        review = reply["meta"]["review"]
        self.assertEqual(review["verdict"], "consistent")
        self.assertEqual(review["evidence_ref"], f"{trace['query_trace_id']}/{tool['tool_call_id']}")
        request = self.expert.invoke.call_args.args[0]
        self.assertNotIn("private-extra", str(request.messages))
        self.assertEqual(request.max_retries, 0)
        self.assertLessEqual(request.max_tokens + 100, 1024)
        self.assertLessEqual(request.timeout_seconds, 1.0)

    def test_revision_changed_after_authorized_read_blocks_dispatch(self):
        read = self.backend.invoke_scoped

        def change(*args, **kwargs):
            result = read(*args, **kwargs)
            self.scope = replace(self.scope, revision="v2")
            return result

        self.backend.invoke_scoped = change
        self.check_review("scope", 0, revoked=True)
        self.count.assert_not_called()

    def test_revoked_by_the_time_token_count_returns(self):
        def revoke(_):
            self.scope = replace(self.scope, revision="v2")
            return 100

        self.count.side_effect = revoke
        self.check_review("scope", 0, revoked=True)
        self.count.assert_called_once()

    def test_revoked_during_review_discards_verdict(self):
        def revoke(_):
            self.scope = replace(self.scope, tools={PASSAGES})
            return ModelResponse(content='{"verdict":"conflict"}')

        self.expert.invoke.side_effect = revoke
        reply = self.check_review("scope", 1, revoked=True)
        self.assertNotIn("conflict", str(reply))

    def test_revocation_during_model_failure_also_withholds_trace(self):
        def fail(_):
            self.scope = replace(self.scope, source="other")
            raise TimeoutError

        self.expert.invoke.side_effect = fail
        self.check_review("scope", 1, revoked=True)

    def test_different_confirmation_owner_after_read_is_rejected(self):
        execute = self.agent.ops_agent._execute

        def switch(name, args, turn, **kwargs):
            result = execute(name, args, turn, **kwargs)
            turn.approval_ref = "other-owner"
            return result

        with patch.object(self.agent.ops_agent, "_execute", side_effect=switch):
            self.check_review("scope", 0, revoked=True)

    def test_only_warehouse_provenance_can_reach_the_specialist(self):
        self.published["data"]["decision_trace_id"] = "invented-trace"
        reply = self.check_review("completed", 1)
        self.assertNotIn("invented-trace", str(reply["meta"]))
        self.assertNotIn("invented-trace", str(self.expert.invoke.call_args))

    def test_expiry_after_read_prevents_review(self):
        execute = self.agent.ops_agent._execute

        def expire(name, args, turn, **kwargs):
            result = execute(name, args, turn, **kwargs)
            turn.approved_until = monotonic() - 1
            return result

        with patch.object(self.agent.ops_agent, "_execute", side_effect=expire):
            self.check_review("expired", 0, revoked=True)

    def test_missing_or_mismatched_tool_call_id_blocks_dispatch(self):
        execute = self.agent.ops_agent._execute

        def alter_id(name, args, turn, **kwargs):
            result = execute(name, args, turn, call_id=kwargs["call_id"] if stale else None)
            if stale:
                turn.tool_call_id = "f" * 32  # 同名事件仍在，但调用标识不匹配。
            return result

        for stale in (False, True):
            with self.subTest(stale=stale), patch.object(self.agent.ops_agent, "_execute", side_effect=alter_id):
                self.core.invoke.reset_mock()
                reply = self.confirm()
                self.assertIn(reply["meta"]["review"]["status"], ("scope", "not_applicable"))
                self.core.invoke.assert_called_once_with(GENERATED, ARGS)
                self.expert.invoke.assert_not_called()

    def test_policy_changed_while_waiting_invalidates_plan(self):
        body = dict(request_text=f"{ROAD} 最近生成的配时", memory={"new": True})
        self.plan.invoke = Mock(return_value=ModelResponse(content=json.dumps(dict(goals=[GENERATED]))))
        with patch.object(self.agent.ops_agent, "review", None):
            pending = handle_conversation(self.agent, body, self.store, "operator")
        ref = pending["meta"]["memory"]
        reply = handle_conversation(self.agent, dict(
            memory=dict(conversation_id=ref["conversation_id"], after_turn=ref["turn"]),
            approval=dict(pending["data"]["approval"], action="confirm")), self.store, "operator")
        self.assertEqual(reply["data"]["status"], "clarify")
        self.core.invoke.assert_not_called()
        self.expert.invoke.assert_not_called()

    def test_late_model_cannot_change_the_delivered_trace(self):
        release, done = Event(), Event()
        self.addCleanup(release.set)

        def slow(_):
            release.wait(3)
            done.set()
            return ModelResponse(content='{"verdict":"conflict"}')

        self.expert.invoke.side_effect = slow
        agent = self.agent.ops_agent
        agent.review = replace(agent.review, timeout=.25)
        reply = self.check_review("timeout", 1)
        self.assertFalse(done.is_set())
        before = json.dumps(reply["meta"]["trace"])
        release.set()
        self.assertTrue(done.wait(1))
        self.assertEqual(json.dumps(reply["meta"]["trace"]), before)

    def test_hung_post_review_scope_does_not_hold_the_main_answer(self):
        started, release, finished = Event(), Event(), Event()
        self.addCleanup(release.set)

        def stalled():
            started.set()
            release.wait(3)
            finished.set()
            return self.scope

        def reviewed(_):
            self.backend.scope = stalled
            return VERDICT

        self.expert.invoke.side_effect = reviewed
        agent = self.agent.ops_agent
        agent.review = replace(agent.review, timeout=.25)
        reply = self.check_review("timeout", 1, revoked=True)
        self.assertTrue(started.is_set())
        self.assertFalse(finished.is_set())
        release.set()
        self.assertTrue(finished.wait(1))
        self.assertNotIn("verdict", reply["meta"]["review"])

    def test_mixed_or_unbound_result_never_becomes_warehouse_evidence(self):
        for other in ({"sent": [dict(program=8, greens=[40, 40])]}, {"report": dict(program=8)},
                      {"plan": None, "program": 3, "greens": [28, 53]}):
            with self.subTest(fields=list(other)), patch.dict(self.published["data"], other):
                self.core.invoke.reset_mock()
                self.check_review("scope", 0)

    def test_prompt_exhausts_budget(self):
        self.count.return_value = 1024
        self.check_review("budget", 0)

    def test_reviewer_cannot_supply_actions_or_override_the_answer(self):
        for text in ('{"verdict":"consistent","action":"private-write"}',
                     '{"verdict":"conflict","verdict":"consistent"}'):
            with self.subTest(text=text):
                self.core.invoke.reset_mock()
                self.expert.invoke.reset_mock()
                self.expert.invoke.return_value = ModelResponse(content=text)
                reply = self.check_review("invalid", 1)
                self.assertNotIn("private-write", str(reply))

    def test_unreachable_reviewer_keeps_the_main_answer(self):
        self.expert.invoke.side_effect = ConnectionError("private-endpoint")
        reply = self.check_review("unavailable", 1)
        self.assertNotIn("private-endpoint", str(reply))

    def test_direct_request_never_delegates(self):
        self.plan.invoke = Mock()
        result = self.agent.handle_query(dict(ARGS, intent=GENERATED))
        self.assertEqual(result["data"], self.published["data"])
        self.core.invoke.assert_called_once_with(GENERATED, ARGS)
        self.plan.invoke.assert_not_called()
        self.expert.invoke.assert_not_called()

    def test_multi_goal_and_all_roads_never_delegate(self):
        for multi in (True, False):
            with self.subTest(multi=multi):
                self.core.invoke.reset_mock()
                flow = ToolResponse.ok("没有匹配", dict(status="no_match")).to_dict()
                self.core.invoke.side_effect = [flow, self.published] if multi else [flow]
                who = ROAD if multi else "全部路口"
                self.confirm([PASSAGES, GENERATED] if multi else [PASSAGES],
                             f"{who} 2026-07-09 11:46 过车" + ("和当前生成方案" if multi else ""),
                             all_roads=not multi)
                self.assertEqual(self.core.invoke.call_count, 2 if multi else 1)
                self.expert.invoke.assert_not_called()
