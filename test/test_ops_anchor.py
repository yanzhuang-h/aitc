"""离线验证已查轮次与过车、失败补查的会话边界。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from agents.observation_queries import LEARNING, PASSAGES, SENT
from agents.ops_agent import OpsAgent
from agents.ops_conversation import handle_conversation
from agents.ops_memory import OpsMemory
from agents.ops_routing import SEND, WHY
from app.core.models import ToolResponse
from app.core.tool_registry import ToolRegistry
from models import ModelGateway
from models.providers import MockProvider
from models.schemas import ModelResponse


ROAD, DAY = "1900001", "2026-11-25"
AT = f"{ROAD} {DAY} 08:00"
ROUND = dict(cross_id=ROAD, date=DAY, time="08:00:23", batch_id="batch23")


def response(status, **data):
    return ToolResponse.ok(status, dict(cross_id=ROAD, status=status, **data)).to_dict()


def sent(at=f"{DAY}T08:00:23", state="matched"):
    return response("sent", sent=[dict(at=at, batch_id="batch23")], files_checked={"send": {"state": state}})


class AnchorTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = OpsMemory(root / "ops.db", ttl_seconds=600)
        self.provider = MockProvider()
        self.backend = Mock(spec=ToolRegistry)
        agent = OpsAgent(ModelGateway(self.provider), roads={ROAD: "东口", "1900002": "西口"},
                         ops_backend=self.backend)
        self.harness = SimpleNamespace(ops_agent=agent, handle_query=agent.run)

    def step(self, previous=None, question=None, goals=(), **proposal):
        body = {"memory": {"new": True}}
        if previous:
            meta = previous["meta"]["memory"]
            body["memory"] = dict(conversation_id=meta["conversation_id"], after_turn=meta["turn"])
        if question:
            body["request_text"] = question
            reply = json.dumps(dict(goals=goals, **proposal))
            self.provider.invoke = lambda _: ModelResponse(content=reply)
        else:
            body["approval"] = dict(previous["data"]["approval"], action="confirm")
        return handle_conversation(self.harness, body, self.store, "operator")

    def sent_flow(self, first, flow):
        self.backend.invoke.side_effect = [first, flow]
        return self.step(self.step(None, AT + "发送及过车", [SEND, PASSAGES]))

    def check_followup(self, last):
        planned = self.step(last, "同批配时依据呢", [WHY], reference="round")
        self.assertEqual(planned["data"]["plan"]["request"]["arguments"], ROUND)
        self.backend.invoke.side_effect = [response("located", batch_id="batch23")]
        self.step(planned)
        self.backend.invoke.assert_called_with(WHY, ROUND)

    def test_passages_preserves_send_without_claiming_flow_membership(self):
        result = self.sent_flow(sent(), response("matched", total=1, records=[{"observation_id": "a" * 32}]))
        self.backend.invoke.assert_called_with(PASSAGES, dict(cross_id=ROAD, date=DAY, time="08:00"))
        self.assertNotIn("batch_id", result["data"])
        self.check_followup(result)

    def test_resuming_learning_rechecks_only_failed_tool_and_keeps_round(self):
        self.backend.invoke.side_effect = [sent(), ToolResponse.error("offline").to_dict(),
                                           response("partial", decision_batch_id="batch23")]
        first = self.step(self.step(None, AT + "发送和同批经验", [SEND, LEARNING]))
        self.assertTrue(first["meta"]["memory"]["can_resume"])
        pending = self.step(first, "继续", reference="continue")
        self.assertEqual(self.backend.invoke.call_count, 2)
        self.assertEqual(pending["data"]["plan"]["request"]["goals"], [LEARNING])
        resumed = self.step(pending)
        self.assertEqual(self.backend.invoke.call_count, 3)
        self.backend.invoke.assert_called_with(LEARNING, dict(cross_id=ROAD, date=DAY, batch_id="batch23"))
        self.check_followup(resumed)

    def test_no_anchor_from_ambiguous_incomplete_or_outside_send(self):
        ambiguous = response("ambiguous", rounds=[dict(at=f"{DAY}T08:00:{v}", batch_id=f"b{v}") for v in (21, 23)])
        for first in (ambiguous, sent(state="partial"), sent(f"{DAY}T08:01:00"), sent("2026-11-26T08:00:23")):
            with self.subTest(first=first):
                result = self.sent_flow(first, response("no_match"))
                followup = self.step(result, "同批配时依据呢", [WHY], reference="round")
                self.assertEqual(followup["data"]["status"], "clarify")

    def test_no_anchor_when_last_tool_needs_clarification(self):
        result = self.sent_flow(sent(), response("clarify"))
        followup = self.step(result, "同批配时依据呢", [WHY], reference="round")
        self.assertEqual(followup["data"]["status"], "clarify")

    def test_explicit_changes_cannot_use_anchor(self):
        for changed in ("1900002", "2026-11-26", "08:00:25", "批次batch25"):
            with self.subTest(changed=changed):
                result = self.sent_flow(sent(), response("no_match"))
                followup = self.step(result, changed + " 同批配时依据呢", [WHY], reference="round")
                self.assertEqual(followup["data"]["status"], "clarify")

    def test_independent_new_query_does_not_carry_old_round(self):
        result = self.sent_flow(sent(), response("no_match"))
        self.backend.invoke.side_effect = [response("no_match")]
        last = self.step(self.step(result, AT + "仅过车", [PASSAGES]))
        followup = self.step(last, "同批配时依据呢", [WHY], reference="round")
        self.assertEqual(followup["data"]["status"], "clarify")

    def test_previous_day_hit_and_its_reason_do_not_replace_requested_cutoff(self):
        # 开发夹具与 030 不同。命中在前一日，最后一步查决策而非发送。
        hit = dict(date=DAY, time="23:59:56", batch_id="prior", cross_id=ROAD)
        self.backend.invoke.side_effect = [
            response("sent", at=f"{DAY}T23:59:56+08:00", batch_id="prior"),
            response("located", batch_id="prior"),
        ]
        plan = self.step(None, f"{ROAD} 截至 2026-11-26 00:02 最近发送并核对原因", [SENT, WHY])
        self.backend.invoke.assert_not_called()
        result = self.step(plan)
        self.backend.invoke.assert_called_with(WHY, hit)
        more = self.step(result, "同一截止点再查发送", [SENT], reference="cutoff")
        self.assertEqual(more["data"]["status"], "confirmation_required")
        self.assertEqual(more["data"]["plan"]["request"]["arguments"],
                         dict(cross_id=ROAD, date="2026-11-26", time="00:02"))
        self.assertEqual(self.backend.invoke.call_count, 2)

    def test_out_of_scope_send_never_authorizes_followup(self):
        for tool, at in [(SENT, "08:00:01"), (SEND, "08:01:00")]:
            with self.subTest(tool=tool):
                self.backend.invoke.reset_mock()
                hit = f"{DAY}T{at}+08:00"
                self.backend.invoke.side_effect = [
                    response("sent", at=hit, batch_id="future") if tool == SENT else sent(hit),
                    response("located", batch_id="future"),
                ]
                result = self.step(self.step(None, AT + "发送和原因", [tool, WHY]))
                self.assertEqual(self.backend.invoke.call_count, 1)
                self.assertEqual(result["status"], "error")
                self.assertNotIn("future", str(result))
                self.assertEqual(result["meta"]["trace"]["steps"][-2]["error"], "evidence_scope_mismatch")

    def test_resuming_after_midnight_retains_cutoff_and_reconfirms_only_reason(self):
        self.backend.invoke.side_effect = [
            response("sent", at=f"{DAY}T23:59:56+08:00", batch_id="prior"),
            ToolResponse.error("offline").to_dict(),
            response("located", batch_id="prior"),
        ]
        plan = self.step(None, f"{ROAD} 截至 2026-11-26 00:02 最近发送并核对原因", [SENT, WHY])
        partial = self.step(plan)
        resume = self.step(partial, "继续", reference="continue")
        self.assertEqual(self.backend.invoke.call_count, 2)
        completed = self.step(resume)
        self.assertEqual([call.args[0] for call in self.backend.invoke.call_args_list], [SENT, WHY, WHY])
        self.backend.invoke.assert_called_with(WHY, dict(cross_id=ROAD, date=DAY, time="23:59:56", batch_id="prior"))
        query = self.step(completed, "直到刚才的时间", [SENT], reference="cutoff")
        self.assertEqual(query["data"]["plan"]["request"]["arguments"],
                         dict(cross_id=ROAD, date="2026-11-26", time="00:02"))

    def test_non_beijing_hit_cannot_be_sliced_into_a_different_round(self):
        for hit in ("2026-11-25T16:00:01Z", 1795622401):
            with self.subTest(hit=hit):
                self.backend.invoke.reset_mock()
                self.backend.invoke.side_effect = [response("sent", at=hit, batch_id="wrong")]
                result = self.step(self.step(None, f"{ROAD} 截至 2026-11-26 00:02 最近发送并查因", [SENT, WHY]))
                self.assertEqual(result["status"], "error")
                self.backend.invoke.assert_called_once()
