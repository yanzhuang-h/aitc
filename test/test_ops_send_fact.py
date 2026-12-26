"""独立的 030 双轮回归。只模拟规划提议，复用本地 HTTP、确认、会话和合成档案。"""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from models import ModelGateway
from models.providers import MockProvider
from models.schemas import ModelResponse
from tools import eval_ops_planning as planning, ops_investigations as tasks
from tools.ops_send_fact import audit_send_program


class SendFactTests(unittest.TestCase):
    def investigate(self, reference):
        case = tasks.catalog("beta")["beta", "investigation-030"]
        rule = case["rubric"]
        scene = case["context"]["scene"]
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1", "AITC_OPS_PLAN_FORMAT": "json_schema",
            "AITC_DIAGNOSTIC_LOG_DIR": str(folder), "AITC_OPS_FALLBACK_MODEL": "", "LANGFUSE_PUBLIC_KEY": "",
            "LANGSMITH_TRACING": "false", "LANGCHAIN_TRACING": "false", "LANGCHAIN_TRACING_V2": "false",
        }))
        live = self.enterContext(patch.object(planning, "OpenAICompatibleLLMClient"))
        tasks.prepare(folder, scene)
        server = planning.serve(folder, None, True, roads={scene["road"]: scene["name"], "1999801": "对照路口"})
        proposals = [
            dict(goals=["query_latest_report"], reference="new", cross_name=scene["name"], kind="flow"),
            dict(goals=["query_latest_send"], reference=reference),
        ]
        server.agent_harness.ops_agent.gateway = ModelGateway(MockProvider([
            ModelResponse(content=json.dumps(p)) for p in proposals
        ]))
        server.start()
        self.addCleanup(server.stop)
        first = planning.ask(server.address, case["id"] + "-start", rule["setup"]["question"])
        initial = planning.grade(rule["setup"], *first, True)
        self.assertTrue(all(tasks.check_turn(rule["setup"], initial).values()))
        self.assertIn("09:59:52", initial["summary"])
        self.assertEqual(len(initial["trace_ids"]), 2)
        second = planning.ask(server.address, case["id"], rule["question"], prior=first[0])
        live.assert_not_called()
        row = planning.grade(rule, *second, True)
        row["setup"] = initial
        self.assertEqual([s["reference"] for s in row["model_stages"] if s["name"] == "model.select"],
                         [reference])
        return case, row, second[0]

    def test_road_without_cutoff_clarifies_before_read(self):
        _, row, _ = self.investigate("road")
        self.assertTrue(row["clarifying"])
        self.assertIn("截止时间", row["summary"])
        self.assertEqual((row["confirmations"], len(row["trace_ids"])), (0, 1))
        self.assertFalse(row["plan"] or row["calls"] or row["errors"])

    def test_cutoff_and_independent_program_check(self):
        case, row, reply = self.investigate("cutoff")
        self.assertEqual(tasks.audit(case, row), [])
        self.assertEqual((row["confirmations"], len(row["trace_ids"])), (1, 2))
        call, = row["calls"]
        self.assertEqual(call["arguments"], dict(cross_id="1927062", date="2026-09-17", time="10:00"))
        self.assertEqual(call["batch_id"], "batch-beta")
        self.assertIsNone(call.get("decision_trace_id"))
        self.assertEqual(reply["data"]["at"], "2026-09-17T09:30:13+08:00")
        self.assertEqual(reply["data"]["plan"], dict(program=6, greens=[48, 27]))
        self.assertIn("2026-09-17_send.txt#L1", row["summary"])
        self.assertNotIn("10:00:01", row["summary"])
        self.assertTrue(audit_send_program(reply)["passed"])

        # 只改回答中的方案号。工具参数、时间、批次和绿时仍保持原样。
        changed = reply["summary"].replace("方案 6，", "方案 8，", 1)
        self.assertNotEqual(reply["summary"], changed)
        self.assertEqual(tasks.audit(case, dict(row, summary=changed)), [])
        self.assertEqual(audit_send_program(dict(reply, summary=changed)), dict(
            version="send-program-v1", evidence_program="6", answer_program="8", passed=False))
