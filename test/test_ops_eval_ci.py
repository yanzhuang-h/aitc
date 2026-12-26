"""只用小型伪造结果测试 CI 归档，不运行第二次矩阵。"""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools import ops_eval_ci as ci


class SummaryTests(unittest.TestCase):
    def setUp(self):
        self.file = Path(self.enterContext(TemporaryDirectory())) / "ops-ci.json"
        self.enterContext(patch.dict(os.environ, AITC_OPS_CI_SHA="a"*40))
        self.report = dict(mode="offline", code="a"*40, schema=1, working_diff_sha256=None,
                           dataset={"sha256": "b"*64}, grading={"sha256": "c"*64},
                           tools_sha256="d"*64, prompt_sha256={"agents/ops_prompts.md": "e"*64},
                           environment={"python": "3.11.16"},
                           groups={k: {"passed": [1, 1]} for k in ci.SUITES})
        self.cases = {("base", "one"): {"id": "tool-001"}}

    def read(self):
        text = self.file.read_text()
        for term in ("private-canary", "model-raw", "/srv/", "prompt_text", "token-secret", "test-owner"):
            self.assertNotIn(term, text)
        return json.loads(text)

    def record(self, observer, passed):
        observer.begin("20261226T090001Z-abcdef0123", self.report, self.cases)
        observer.suite("base")
        trace = dict(query_trace_id="1"*32, steps=[
            dict(name="model.select", status="ok", reference="cutoff", prompt_text="private-canary",
                 usage={"total_tokens": 123, "test-owner": "private-canary"}),
            dict(name="tool", decision_trace_id="test-owner", tool="query_latest_send", tool_call_id="2"*32,
                 arguments={"cross_id": "1927062", "date": "2026-09-17", "time": "10:00",
                            "batch_id": "private-canary", "owner": "test-owner"},
                 sources={"/srv/private-canary/2026-09-17_send.txt": {}, "token-secret": "model-raw"},
                 error="private-canary", status="ok", result_status="sent"),
        ])
        observer.received("one", dict(trace=trace, summary="model-raw",
                                       assertions={"conclusion": passed, "token-secret": True}))
        observer.graded(dict(id="tool-001", scores={"passed": passed, "token-secret": False}, mode="mock",
                             tokens=None, missing_usage=1, latency_ms=9.5))
        observer.finish(self.report)

    def test_console_filters_exceptions_and_raw_output(self):
        output = StringIO()
        with redirect_stdout(output):
            ci.console(["FAIL: test_x (test_module.Case.test_x)", "Traceback /srv/private-canary",
                        "model-raw", "FAIL: test_x (x) token-secret", "FAILED (failures=1)"])
        self.assertEqual(output.getvalue().splitlines(),
                         ["FAIL: test_x (test_module.Case.test_x)", "FAILED (failures=1)"])

    def test_pass_and_redaction(self):
        with ci.recording(self.file) as capture:
            self.record(capture, True)
        result = self.read()
        self.assertEqual((result["status"], result["completed"]), ("passed", 1))
        self.assertEqual(result["version"]["grading_sha256"], "c"*64)
        case, = result["cases"]
        self.assertIsNone(case["usage"]["tokens"])
        req, = case["turns"][0]["requests"]
        self.assertEqual(req["query_trace_id"], "1"*32)
        model, tool = req["steps"]
        self.assertEqual(model["usage"], {"total_tokens": 123})
        self.assertEqual(tool["arguments"]["time"], "10:00")
        self.assertEqual(tool["tool_call_id"], "2"*32)
        self.assertIsNone(tool["decision_trace_id"])
        self.assertTrue(tool["decision_ref"])
        self.assertEqual(tool["evidence"], ["2026-09-17_send.txt"])

    def test_assertion_preserves_case_and_propagates(self):
        with self.assertRaisesRegex(AssertionError, "private-canary"):
            with ci.recording(self.file) as capture:
                self.record(capture, False)
                raise AssertionError("private-canary")
        result = self.read()
        self.assertEqual(result["status"], "assertion_failed")
        self.assertEqual(result["failed_cases"], ["tool-001"])
        self.assertFalse(result["cases"][0]["assertions"]["conclusion"])

    def test_interrupted_has_counts_and_no_raw_or_stale_data(self):
        with ci.recording(self.file) as capture:
            self.record(capture, True)
        with self.assertRaises(RuntimeError):
            with ci.recording(self.file) as capture:
                capture.begin("20261226T090002Z-1234567890", self.report, self.cases)
                capture.suite("base")
                capture.received("one", {"trace": {}})
                raise RuntimeError("/srv/private-canary")
        result = self.read()
        self.assertEqual((result["status"], result["completed"], result["stage"], result["error_type"]),
                         ("interrupted", 1, "execute", "RuntimeError"))
        self.assertNotIn("cases", result)
        self.assertEqual(result["last_case"], "tool-001")
        self.assertEqual(result["run_id"], "20261226T090002Z-1234567890")

    def test_not_run_and_version_mismatch(self):
        self.file.write_text("private-canary")
        ci._write(self.file, ci._initial())
        self.assertEqual(self.read()["status"], "not_run")
        with self.assertRaises(ValueError):
            with ci.recording(self.file) as capture:
                self.report["code"] = "f"*40
                self.record(capture, True)
        self.assertEqual(self.read()["completed"], 0)
        self.assertEqual(self.read()["status"], "interrupted")

    def test_projection_and_write_failure_cannot_hide_original_assertion(self):
        with self.assertRaisesRegex(AssertionError, "original"):
            with patch.object(ci, "_write", side_effect=[None, OSError("private-canary")]):
                with ci.recording(self.file):
                    raise AssertionError("original")
        self.assertFalse(self.file.exists())
