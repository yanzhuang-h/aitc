"""只回放 alpha。模型桩提供意图，记录、批次和证据由临时归档上的 HTTP 查询产生。"""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from models import ModelGateway
from models.providers import MockProvider
from models.schemas import ModelResponse
from tools import eval_ops_planning as planning
from tools import ops_eval, ops_investigations as tasks


PROPOSALS = {
    "investigation-003": [dict(goals=["query_latest_report", "query_latest_send"],
                               cross_name="紫杉路与百合街", kind="flow")],
    "investigation-004": [dict(goals=["query_round_send", "diagnose_round", "query_flow_passages"])],
    "investigation-014": [dict(goals=["query_round_send"]),
                          dict(goals=["query_round_green_wave"], reference="round")],
    "investigation-015": [dict(goals=["query_flow_passages"]),
                          dict(goals=[], cross_name="紫杉路与百合街", reference="pending")],
}


def scripted(key):
    return ModelGateway(MockProvider([ModelResponse(content=json.dumps(p)) for p in PROPOSALS[key]]))


class InvestigationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = tasks.catalog("alpha")
        selected = [r for r in tasks.cases("alpha") if r["id"] in PROPOSALS]
        with (patch.object(tasks, "cases", return_value=selected),
              patch.object(planning, "code_provenance", return_value=("fixture", None)),
              patch.object(planning, "OpenAICompatibleLLMClient") as live, redirect_stdout(StringIO())):
            run = planning.run("alpha", None, scripted=scripted, investigation=True)
            live.assert_not_called()
        cls.rows = json.loads(json.dumps(run["cases"]))

    def sample(self, number):
        key = f"investigation-{number:03}"
        return self.catalog["alpha", key], deepcopy(self.rows[key])

    @staticmethod
    def score(case, row):
        return tasks.score(case, row, ops_eval._case(case, row, live=False))

    def test_archive_boundaries_and_step_evidence(self):
        case, row = self.sample(3)
        result = self.score(case, row)
        self.assertTrue(result["scores"]["passed"], result["failures"])
        self.assertIn("16:59:52", row["summary"])
        self.assertIn("16:45:13", row["summary"])
        self.assertIn("[34, 51]", row["summary"])
        case, row = self.sample(4)
        result = self.score(case, row)
        self.assertTrue(result["scores"]["passed"], result["failures"])
        send, why, flow = result["calls"]
        self.assertEqual(why["arguments"]["batch_id"], send["batch_id"])
        self.assertEqual(why["decision_trace_id"], "trace-alpha")
        self.assertEqual(flow["result_status"], "matched")
        self.assertIn("查到 3 条", row["summary"])

    def test_corrupt_intermediate_step_fails_even_with_correct_final_answer(self):
        for field, value in (("batch_id", "other"), ("decision_trace_id", "wrong"),
                             ("sources", {}), ("result_status", "missing_evidence")):
            with self.subTest(field=field):
                case, row = self.sample(4)
                row["calls"][1][field] = value
                result = self.score(case, row)
                self.assertFalse(result["scores"]["passed"])
                self.assertIn("1.evidence", result["failures"])

    def test_followup_uses_confirmed_round_and_keeps_missing_evidence(self):
        case, row = self.sample(14)
        result = self.score(case, row)
        self.assertTrue(result["scores"]["passed"], result["failures"])
        self.assertFalse(result["scores"]["evidence_available"])
        self.assertTrue(result["scores"]["evidence_consistent"])
        self.assertEqual((result["confirmations"], len(result["trace_ids"])), (2, 4))
        send, wave = result["calls"]
        self.assertEqual(wave["arguments"]["batch_id"], send["batch_id"])
        self.assertEqual(wave["arguments"]["time"], "16:45:13")
        for failure, mutate in (
            ("1.authorization", lambda r: r["setup"].update(authorized=False)),
            ("2.arguments", lambda r: r["calls"][0]["arguments"].update(time="16:45")),
            ("2.no_attribution", lambda r: r.update(summary=r["summary"] + "现场已执行。")),
        ):
            with self.subTest(failure=failure):
                case, row = self.sample(14)
                mutate(row)
                result = self.score(case, row)
                self.assertFalse(result["scores"]["passed"])
                self.assertIn(failure, result["failures"])

    def test_clarification_cannot_mask_an_error(self):
        case, row = self.sample(15)
        result = self.score(case, row)
        self.assertTrue(result["scores"]["passed"], result["failures"])
        self.assertEqual((result["clarifications"], result["tool_calls"]), (1, 1))
        self.assertFalse(row["setup"]["calls"])
        generic = deepcopy(row)
        generic["setup"]["summary"] = "请按单路口、单时间范围分别调查。"
        self.assertIn("1.clarification", tasks.audit(case, generic))
        row["setup"]["errors"] = ["timeout"]
        self.assertIn("1.clarified", self.score(case, row)["failures"])

    def test_audit_rechecks_archived_turns_without_trusting_flags(self):
        for key, row in self.rows.items():
            with self.subTest(original=key):
                self.assertEqual(tasks.audit(self.catalog["alpha", key], row), [])
        case, row = self.sample(4)
        # 第二步也会引用发送方案，不能用它掩盖第一步的错值。
        row["summary"] = row["summary"].replace("[34, 51]", "[66, 66]", 1)
        self.assertTrue(tasks.audit(case, row))
        for error, mutate in (
            ("missing", lambda r: r.pop("setup")),
            ("http", lambda r: r["setup"].update(http_ok=False)),
            ("scope", lambda r: r["plan"][0][1].update(cross_id="1999801")),
            ("source", lambda r: r["calls"][0]["sources"].update(decision="wrong.log")),
            ("cause", lambda r: r.update(summary=r["summary"] + "根因是绿波。")),
            ("time", lambda r: r["setup"].update(summary=r["setup"]["summary"].replace("16:45:13", "16:45:130"))),
        ):
            with self.subTest(error=error):
                case, row = self.sample(14)
                mutate(row)
                self.assertTrue(tasks.audit(case, row))

    def test_invalid_run_options_fail_before_execution(self):
        out = Path(self.enterContext(TemporaryDirectory()))
        with self.assertRaises(ValueError):
            ops_eval.run(out, suite="alpha")
        with self.assertRaises(ValueError):
            ops_eval.run(out, suite="dev", first_use=True)
        with self.assertRaises(ValueError):
            planning.run("alpha", 0, scripted=scripted, investigation=True)
        self.assertEqual(list(out.iterdir()), [])
