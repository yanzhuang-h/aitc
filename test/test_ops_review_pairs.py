"""通过回环 HTTP 对照专家开关，故意让主答与未改动的工具事实发生偏差。"""

import json
import unittest

from tools.ops_review_pairs import QUESTION, run


class ReviewPairsTests(unittest.TestCase):
    def test_paired_development_fixtures_and_sanitized_trace(self):
        report = run()
        self.assertEqual(report["extra_reads"], 0)
        self.assertEqual(report["unauthorized"], [])
        for key in ("off", "on"):
            result = report["summary"][key]
            self.assertEqual(result["evidence"], [7, 7])
            self.assertEqual(result["facts"], [4, 7])
            self.assertEqual(result["task"], [4, 7])
            self.assertEqual((result["reads"], result["repeat_confirms"], result["network"], result["writes"]),
                             (7, 0, 0, 0))
        for row in report["cases"]:
            self.assertTrue(row["unchanged"])
            for arm, n in (("off", 0), ("on", 1)):
                self.assertEqual(row[arm]["review_calls"], n)
                self.assertEqual(row[arm]["model_calls"], 1 + n)
                self.assertEqual(row[arm]["confirmations"], 1)
        self.assertEqual(report["conflicts"], dict(tp=[2, 2], fn=[0, 2], fp=[0, 3]))
        self.assertEqual(report["timeouts"], [1, 7])
        self.assertEqual(report["review_failed_ids"], ["single-review-005", "single-review-006"])
        self.assertEqual(report["extra_tokens"]["known_total_tokens"], 5 * 107)
        self.assertIsNone(report["extra_tokens"]["total_tokens"])
        self.assertEqual(report["cases"][-1]["on"]["usage"]["known_total_tokens"], 210)
        self.assertIsNone(report["cases"][-1]["on"]["usage"]["total_tokens"])
        plan, confirm = report["example"]["requests"]
        self.assertEqual((plan["kind"], confirm["kind"]), ("plan", "confirm"))
        by_stage = {s["stage"]: s for s in confirm["steps"]}
        self.assertEqual(by_stage["specialist"]["evidence_ref"],
                         confirm["query_trace_id"] + "/" + by_stage["tool"]["tool_call_id"])
        self.assertEqual(by_stage["tool"]["result_facts"]["program"], 3)
        self.assertEqual(report["example"]["answer"]["program"], 7)
        self.assertEqual(by_stage["specialist"]["verdict"], "conflict")
        self.assertEqual(by_stage["model.review"]["parent_step_id"], by_stage["specialist"]["step_id"])
        for secret in (QUESTION, "batch-private", "plan_id", "sqlite", "conversation_id", "request_text"):
            self.assertNotIn(secret, json.dumps(report, ensure_ascii=False))
