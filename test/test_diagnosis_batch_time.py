"""查因时批次须与候选、决策或同批发送的至少一个北京时间相符。"""

from datetime import datetime
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agents.harness import AgentHarness
from agents.round_diagnosis import BJ


class DiagnosisBatchTimeTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, AITC_DIAGNOSTIC_LOG_DIR=directory))
        self.root = Path(directory)
        self.base = datetime(2026, 11, 25, 8, tzinfo=BJ).timestamp()
        self.args = dict(intent="diagnose_round", cross_id="1900001", date="2026-11-25", batch_id="B1")
        self.harness = AgentHarness()

    def query(self, time):
        return self.harness.handle_query(dict(self.args, time=time))

    def append(self, file, **fields):
        with (self.root / file).open("a") as out:
            print(json.dumps(fields), file=out)

    def send(self, second, batch="B1"):
        self.append("2026-11-25_send.txt", AITC_SYS_TS=self.base + second, AITC_DECISION_BATCH_ID=batch,
                    additional={"tlLogic": {"id": "1900001", "programID": 1, "phase": [{"duration": 42}]}})

    def decision(self):
        self.append("flow_time_allocator_2026-11-25.jsonl", road_id="1900001",
                    observed_at=self.base + 2.5, batch_id="B1")
        self.append("server.log", event="aitc.decision", intersection_id="1900001",
                    input_timestamp=self.base + 4, batch_id="B1", trace_id="decisionB1", status="published")

    def test_candidate_decision_and_send_are_valid_anchors(self):
        self.decision()
        self.send(74)
        for time in ("08:00:02", "08:00:04", "08:01:14", "08:00", "08:01"):
            with self.subTest(time=time):
                data = self.query(time)["data"]
                self.assertEqual(data["status"], "located")
                self.assertEqual(data["decision"]["trace_id"], "decisionB1")
                self.assertEqual(data["sent"][0]["greens"], [42])

    def test_unrelated_time_does_not_disclose_or_replay_another_round(self):
        self.decision()
        self.send(14)
        self.send(59, "B2")
        for time in ("08:00:59", "09:00"):
            with self.subTest(time=time):
                answer = self.query(time)
                self.assertEqual(answer["data"]["status"], "clarify")
                self.assertIn("核对", answer["summary"])
                self.assertNotIn("decisionB1", str(answer))
                self.assertNotIn("[42]", str(answer))
                self.assertFalse({"candidate_replay", "batch_replay_check"} &
                                 {s["name"] for s in answer["meta"]["trace"]["steps"]})

    def test_missing_and_send_only_evidence(self):
        self.assertEqual(self.query("08:00")["data"]["status"], "missing_evidence")
        self.send(14)
        self.assertEqual(self.query("09:00")["data"]["status"], "clarify")
        data = self.query("08:00:14")["data"]
        self.assertEqual(data["status"], "missing_evidence")
        self.assertEqual(data["sent"][0]["greens"], [42])
