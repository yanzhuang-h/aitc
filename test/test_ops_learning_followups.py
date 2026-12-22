"""总控会话查证。使用隔离发送和决策档，禁止用来源日或不唯一的结果代替配时批次。"""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agents.harness import AgentHarness
from agents.ops_conversation import handle_conversation
from agents.ops_memory import OpsMemory

ROAD = "1700035"
DAY = "2026-11-25"
T0 = 1795564800  # 北京时间 08:00


class LearningFollowupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, AITC_DIAGNOSTIC_LOG_DIR=str(self.root)))
        self.memory = OpsMemory(self.root / "memory.sqlite3", ttl_seconds=600)
        self.harness = AgentHarness(ops_planning=False)
        self.first = f"{ROAD} {DAY} 08:00 实际发了什么"
        self.send(14, "B1")
        trace = dict(event="aitc.decision", intersection_id=ROAD, input_timestamp=T0 + 2,
                     trace_id="D1", batch_id="B1", status="published")
        (self.root / "server.log").write_text(json.dumps(trace) + "\n")

    def send(self, delta, batch):
        frame = dict(id=ROAD, programID=1, phase=[dict(duration=28), dict(duration=53)])
        with (self.root / f"{DAY}_send.txt").open("a") as stream:
            print(json.dumps(dict(AITC_DECISION_BATCH_ID=batch, AITC_SYS_TS=T0 + delta,
                                  additional={"tlLogic": frame})), file=stream)

    def ask(self, text, previous=None):
        command = {"new": True, "remember": True}
        if previous:
            meta = previous["meta"]["memory"]
            command = dict(conversation_id=meta["conversation_id"], after_turn=meta["turn"])
        body = dict(intent="ops_query", request_text=text, memory=command)
        return handle_conversation(self.harness, body, self.memory, "owner")

    def clarify(self, reply):
        self.assertEqual(reply["data"]["status"], "clarify", reply["summary"])
        self.assertNotIn("tool", [s["name"] for s in reply["meta"]["trace"]["steps"]])

    def test_from_unique_send_latest_or_decision_rechecks_same_batch(self):
        for first, question in (
            (self.first, "同批经验是否影响绿时"),
            (f"{ROAD} 最近一次实际发了什么", "这轮用了经验吗"),
            (f"{ROAD} {DAY} 08:00 为什么这么发", "当批经验有无命中"),
        ):
            with self.subTest(first=first):
                reply = self.ask(question, self.ask(first))
                self.assertEqual(reply["data"]["decision_trace_id"], "D1", reply["summary"])
                self.assertEqual(reply["data"]["decision_batch_id"], "B1")
                self.assertEqual(reply["data"]["road"], ROAD)
                self.assertEqual(reply["data"]["source_date"], DAY)
                self.assertIn("同日学习记录仅供对照", reply["summary"])
                self.assertEqual(self.ask("同轮经验是否影响绿时", reply)["data"]["decision_trace_id"], "D1")

    def test_displayable_send_without_id_is_not_a_batch(self):
        self.send(42, None)
        reply = self.ask(f"{ROAD} {DAY} 08:00:42 实际发了什么")
        self.assertEqual(reply["data"]["status"], "sent")
        self.clarify(self.ask("那这批经验是否改变了绿时", reply))

    def test_explicit_recall_rechecks_decision_and_never_supplies_source_day(self):
        self.ask(self.first)
        self.assertTrue(self.memory.compact_once())
        topic, = self.memory.recall("owner")["topics"]

        def recall(question):
            body = dict(intent="ops_query", request_text=question, memory={"new": True, "from": topic["from"]})
            return handle_conversation(self.harness, body, self.memory, "owner")

        self.clarify(recall("该路口补训是否成功"))
        self.assertEqual(recall("同批经验有无命中")["data"]["decision_trace_id"], "D1")
        (self.root / "server.log").write_text("")
        fresh = recall("同批经验有无命中")
        self.assertNotIn("decision_trace_id", fresh["data"])

    def test_ambiguous_send_waits_then_checks_only_chosen_batch(self):
        self.send(44, "B2")
        for selection, batch in (("批次 B1", "B1"), ("第二轮", "B2")):
            with self.subTest(selection=selection):
                pending = self.ask("同批经验是否影响绿时", self.ask(self.first))
                self.clarify(pending)
                self.assertIn("多个候选", pending["summary"])
                reply = self.ask(selection, pending)
                self.assertEqual(reply["data"]["batch_id"], batch, reply["summary"])

    def test_direct_ordinal_anchors_only_a_listed_batch_never_a_daily_run(self):
        self.clarify(self.ask("第二轮这批经验是否影响绿时", self.ask(self.first)))
        self.send(44, "B2")
        for question in ("第二轮经验是否影响绿时", "第二轮经验有没有影响绿时"):
            reply = self.ask(question, self.ask(self.first))
            self.assertEqual(reply["data"]["batch_id"], "B2", reply["summary"])
            self.assertEqual(reply["data"]["source_date"], DAY)
        for question in ("第一轮的补训是否成功", "这个路口补训是否成功"):
            pending = self.ask("同批经验是否影响绿时", self.ask(self.first))
            self.clarify(self.ask(question, pending))

    def test_daily_result_needs_its_own_source_date_after_learning_lookup(self):
        for question in ("这个口为什么 completed_already_applied", "这次经验表有没有更新", "这个口经验为什么没更新"):
            with self.subTest(question=question):
                confirmed = self.ask("同批经验是否影响绿时", self.ask(self.first))
                self.clarify(self.ask(question, confirmed))

    def test_no_implicit_batch_or_cross_day_or_cross_road(self):
        for first, question in (
            (self.first, "1700036 同批经验是否影响绿时"),
            (self.first, "2026-11-26 同批经验是否影响绿时"),
            (self.first, "同批经验是否影响绿时 批次 B2"),
            (self.first, "这个路口今天这轮用了经验吗"),
            (f"{ROAD} {DAY} 09:00 实际发了什么", "同批经验是否影响绿时"),
            (f"{ROAD} {DAY} 在线学习", "同批经验是否影响绿时"),
            (f"{ROAD} {DAY} 批次 B2 经验是否改变了绿时", "这批经验是否影响绿时"),
            (self.first, "这个路口在线学习"),
            (self.first, "这次补训经验是否更新"),
        ):
            with self.subTest(first=first, question=question):
                self.clarify(self.ask(question, self.ask(first)))

    def test_same_day_latest_does_not_drop_lower_bound_or_invent_cutoff(self):
        self.send(1500, "B2")
        for question in ("那天这个路口最近实际发了什么", "当天最近一次上报", "那天最新生成了什么方案"):
            with self.subTest(question=question):
                self.clarify(self.ask(question, self.ask(self.first)))
        reply = self.ask("截至当天 08:20 最近一次实际发了什么", self.ask(self.first))
        self.assertEqual(reply["data"]["batch_id"], "B1")
        reply = self.ask("这个路口最近一次实际发了什么", self.ask(self.first))
        self.assertEqual(reply["data"]["batch_id"], "B2")
