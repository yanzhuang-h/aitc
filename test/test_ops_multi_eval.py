import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.eval_ops_agent import DATASET, STEPS, grade, install_inputs, make_agent, run


class MultiEvidenceEvaluationTests(unittest.TestCase):
    def test_http_multi_separates_missing_evidence_from_early_stop(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            with self.assertRaises(ValueError):
                run(out, loop=True, multi=True)
            report = run(out, multi=True)
            self.assertEqual(report["stats"]["correct"], [10, 10])
            self.assertEqual(report["stats"]["grounded_summary"], [4, 4])
            self.assertEqual(report["stats"]["unsupported_cause"], [0, 10])
            self.assertTrue((out / "multi/latest.json").is_file())
            self.assertFalse((out / "latest.json").exists())
            self.assertFalse((out / "loop").exists())
            results = report["cases"]
            self.assertEqual(results["多查-四项"]["tool_calls"], 4)
            self.assertEqual(results["中断-第二步超时"]["timeouts"], 1)
            self.assertEqual(results["中断-跳过原因"]["tool_calls"], 1)
            for key in ("边界-跨日", "边界-跨路口"):
                self.assertEqual(results[key]["model_calls"], 0)
                self.assertEqual(results[key]["tool_calls"], 0)

            # 仅核验 live 的筛题和输出隔离。网关仍用脚本桩，不向外部模型发起请求。
            cases = json.loads((DATASET / "multi/cases.json").read_text())
            eligible = [c for c in cases if c["live_eligible"]]
            actions = [step for c in eligible for step in STEPS[c["model"]]]
            with (
                patch.dict(STEPS, {"local_live_stub": actions}),
                patch("tools.eval_ops_agent.configured_agent", return_value=make_agent("local_live_stub")),
            ):
                filtered = run(out, multi=True, live=True)
            self.assertEqual(list(filtered["cases"]), [c["id"] for c in eligible])
            self.assertEqual(filtered["stats"]["correct"], [4, 4])
            self.assertTrue((out / "multi/live/latest.json").is_file())
            self.assertFalse(filtered["comparable_previous"])

    def test_grade_rejects_mismatched_evidence_even_if_summary_looks_right(self):
        key = "续查-经验"
        case = next(c for c in json.loads((DATASET / "loop/cases.json").read_text()) if c["id"] == key)
        rule = json.loads((DATASET / "loop/rubric.json").read_text())[key]
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"AITC_DIAGNOSTIC_LOG_DIR": tmp}):
            install_inputs(Path(tmp), case["available"], json.loads((DATASET / "fixtures.json").read_text()))
            response = make_agent(case["model"]).run(case["input"])
        self.assertTrue(all(grade(case, rule, response)[0].values()))
        meta = response["meta"]
        steps = meta["trace"]["steps"]
        follow = [s for s in steps if s["name"] == "tool"][1]
        for section, change, check in (
            (follow["arguments"], {"cross_id": "1900002"}, "same_scope"),
            (follow["arguments"], {"date": "2026-11-27"}, "same_scope"),
            (follow["arguments"], {"batch_id": "B2"}, "same_batch"),
            (follow, {"batch_id": "B2"}, "same_batch"),
            (response["data"], {"decision_batch_id": "B2"}, "result_batch"),
            (meta, {"completion": "partial"}, "completion"),
            (steps[-1], {"pending_tools": ["diagnose_round"]}, "completion"),
            (meta, {"evidence": {}}, "retained_evidence"),
        ):
            with self.subTest(change=change), patch.dict(section, change):
                self.assertFalse(grade(case, rule, response)[0][check])
