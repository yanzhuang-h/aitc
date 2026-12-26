"""4A 独立开发夹具。只读 HTTP 直查，区分入仓、发送、执行及当批检查。"""

import json
import os
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.request import Request, urlopen

from agents.round_diagnosis import BJ
from runtime.http_server import HttpRuntimeServer
from safety.coverage import bounds_check


class EvidenceGapTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, AITC_DIAGNOSTIC_LOG_DIR=tmp.name)
        env.start()
        self.addCleanup(env.stop)
        self.road = "1900461"
        self.at = datetime(2026, 7, 9, 14, 31, 3, tzinfo=BJ)
        self.args = dict(date=str(self.at.date()), time="14:31", batch_id="focus")
        self.frame = dict(id=self.road, programID=4, phase=[{"duration": 28}, {"duration": 43}])
        service = Mock(spec=["result_snapshot"])
        service.result_snapshot.return_value = ([{"additional": {"tlLogic": self.frame}}], "focus")
        server = HttpRuntimeServer(host="127.0.0.1", port=0, ingestor=None, config_service=None,
                                   query_service=service)
        server.start()
        self.addCleanup(server.stop)
        self.url = "http://%s:%d/api/agent/query" % server.address

    def query(self, name, **args):
        body = dict(intent=name, cross_id=self.road, **args)
        req = Request(self.url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        with urlopen(req, timeout=10) as response:
            answer = json.load(response)
        self.assertEqual(answer["status"], "ok", answer)
        steps = answer["meta"]["trace"]["steps"]
        self.assertEqual([step["tool"] for step in steps if step["name"] == "tool"], [name])
        self.assertFalse(any(step["name"].startswith("model") for step in steps))
        return answer

    def publish(self, **report):
        decision = dict(event="aitc.decision", intersection_id=self.road, batch_id="focus",
                        input_timestamp=self.at.timestamp(), status="published",
                        safety_report=report, formatted_plan=self.frame)
        (self.root / "server.log").write_text(json.dumps(decision) + "\n")

    def send(self, batch):
        row = dict(AITC_DECISION_BATCH_ID=batch, AITC_SYS_TS=self.at.timestamp() + 5,
                   AITC_SOCKET_SENT_AT_MS=int((self.at.timestamp() + 4) * 1000),
                   additional={"tlLogic": dict(self.frame, programID=9)})
        (self.root / "2026-07-09_send.txt").write_text(json.dumps(row) + "\n")

    def test_warehouse_only_never_claims_to_have_read_send(self):
        answer = self.query("query_latest_plan")
        self.assertEqual(answer["data"]["batch_id"], "focus")
        self.assertEqual(answer["data"]["sources"], {"plan": "result_warehouse"})
        self.assertIn("方案 4", answer["summary"])
        self.assertIn("未查", answer["summary"])
        self.assertIn("同批发送", answer["summary"])

    def test_published_with_only_neighbour_send_keeps_batch_gap(self):
        self.publish()
        self.send("other")
        answer = self.query("diagnose_round", **self.args)
        data = answer["data"]
        self.assertEqual(data["files_checked"]["send"]["state"], "no_match")
        self.assertEqual(data["send_records_total"], 0)
        self.assertIsNone(data["sent_timing_matches_published"])
        self.assertNotIn("9 号", answer["summary"])
        self.assertIn("已发布 4 号", answer["summary"])
        self.assertIn("未找到同批发送", answer["summary"])
        self.assertIn("请核对", answer["summary"])
        self.assertNotIn("未发送", answer["summary"])

    def test_missing_send_file_does_not_mean_zero_matches(self):
        self.publish()
        answer = self.query("diagnose_round", **self.args)
        self.assertIsNone(answer["data"]["send_records_total"])
        self.assertIn("缺发送日志", answer["summary"])
        self.assertNotIn("未找到同批发送", answer["summary"])

    def test_send_without_device_receipt(self):
        self.send("focus")
        for name, args in (("query_round_send", self.args), ("query_latest_send", {}),
                           ("diagnose_round", self.args)):
            with self.subTest(name=name):
                answer = self.query(name, **args)
                self.assertIn("本机写入完成", answer["summary"])
                self.assertIn("信号机执行未核实", answer["summary"])
                self.assertIn("回读", answer["summary"])

    def test_partial_does_not_cancel_checked_bounds(self):
        self.publish(safety_status="partial", missing_rules=["intersection_config"],
                     bounds_check=bounds_check([0, 1], [], [0, 1], []))
        answer = self.query("diagnose_round", **self.args)
        decision = answer["data"]["decision"]
        self.assertEqual(decision["safety_status"], "partial")
        self.assertEqual(decision["bounds_check"]["status"], "checked")
        self.assertIn("第 1、2 阶段已按 road_info 检查", answer["summary"])
        self.assertIn("安全校验仍为部分覆盖", answer["summary"])
        self.assertIn("核对同期独立", answer["summary"])
        self.assertNotIn("未检查绿时", answer["summary"])
