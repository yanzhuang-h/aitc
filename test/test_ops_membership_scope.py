"""FLOW 计入证据的日期属于决策，不得拿过车时间或文件写入日替代。"""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agents.harness import AgentHarness
from agents.observation_queries import MEMBER
from datahub.archive_index import build_evidence_index


DAY = "2026-12-09"
OBS = "a" * 32
ROAD = "1900001"


class MembershipScopeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.index = self.root / "index"
        self.enterContext(patch.dict(os.environ, AITC_DIAGNOSTIC_LOG_DIR=str(self.root),
                                     AITC_ARCHIVE_INDEX_DIR=str(self.index)))
        self.server = self.root / "server.log"
        self.harness = AgentHarness()
        self.row = dict(event="aitc.decision", intersection_id=ROAD, batch_id="B", trace_id="T",
                        input_timestamp="2026-12-08T16:00:02+00:00",
                        flow_evidence={"primary": {"ids": [OBS], "accepted": 1, "unidentified": 0}})
        (self.root / "cross_info.json").write_text("{}")
        (self.root / "2026-12-08_flow.txt").write_text(json.dumps(
            dict(CrossId=ROAD, ts=1796745579000, AITC_FLOW_ID=OBS)
        ) + "\n")

    def write(self, file, *rows):
        file.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def ask(self, day=DAY):
        params = dict(intent=MEMBER, cross_id=ROAD, batch_id="B", observation_id=OBS)
        if day:
            params["date"] = day
        reply = self.harness.handle_query(params)
        self.assertEqual(reply["status"], "ok", reply)
        return reply

    def test_wrong_day_not_credited_and_cross_day_flow_still_linked(self):
        previous = dict(self.row, trace_id="T0", input_timestamp="2026-12-08T23:59:59+08:00", flow_evidence={})
        self.write(self.server, previous)
        missing = self.ask()
        self.assertEqual(missing["data"]["status"], "unknown")
        self.assertIn("日期不符", missing["summary"])
        self.assertIsNone(missing["data"]["decision"]["trace_id"])
        self.write(self.server, previous, self.row, self.row)
        hit = self.ask()["data"]
        self.assertEqual(hit["status"], "included")
        self.assertEqual(hit["decision"], {"trace_id": "T", "time_basis": "input_timestamp"})
        self.assertEqual(hit["raw"]["record"], "2026-12-08_flow.txt#L1")
        self.assertEqual(self.ask(day=None)["data"]["status"], "unknown")

    def test_conflicting_decisions_rejected_in_scan_and_index(self):
        self.write(self.server, self.row, dict(self.row, flow_evidence={}))
        for indexed in (False, True):
            if indexed:
                build_evidence_index(self.server, self.index, "trace")
            result = self.ask()
            event = next(s for s in result["meta"]["trace"]["steps"] if s["name"] == "archive_lookup")
            self.assertEqual(event["mode"], "index" if indexed else "scan")
            self.assertEqual(result["data"]["status"], "unknown")
            self.assertIn("冲突", result["summary"])
            self.assertIsNone(result["data"]["decision"]["trace_id"])
            self.assertFalse(result["data"]["matched_windows"])

    def test_undated_trace_cannot_prove_requested_date_outside_daily_archive(self):
        old = dict(self.row)
        del old["input_timestamp"]
        self.write(self.server, old)
        self.assertEqual(self.ask()["data"]["status"], "unknown")
        self.assertEqual(self.ask(day=None)["data"]["status"], "included")
        dated = self.root / ("server.log." + DAY)
        self.server.rename(dated)
        result = self.ask()
        self.assertEqual(result["data"]["decision"]["time_basis"], "archive_day")
        self.assertIn("缺少决策时刻", result["summary"])
        self.write(dated, dict(old, input_timestamp="invalid"))
        self.assertEqual(self.ask()["data"]["status"], "unknown")

    def test_corrupt_same_batch_line_blocks_unique_match(self):
        self.write(self.server, self.row)
        with self.server.open("a") as stream:
            stream.write('{"event":"aitc.decision","batch_id":"B",\n')
        answer = self.ask()["data"]
        self.assertEqual(answer["status"], "unknown")
        self.assertEqual(answer["sources"][str(self.server)]["state"], "parse_failed")
