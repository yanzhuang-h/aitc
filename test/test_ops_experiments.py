"""冻结协议与计划确认版共用结果契约，均用隔离 HTTP 入口执行。"""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agents.harness import AgentHarness
from tools import ops_eval
from tools.ops_eval_ci import recording
from tools.eval_ops_planning import respects_plan


class ExperimentTests(unittest.TestCase):
    def test_offline_matrix_and_comparison(self):
        with recording(os.environ.get("AITC_OPS_CI_FILE")) as observer:
            self._offline_matrix(observer)

    def _offline_matrix(self, observer):
        out = Path(self.enterContext(TemporaryDirectory()))
        with redirect_stdout(StringIO()), patch("tools.eval_ops_planning.OpenAICompatibleLLMClient") as live:
            path, report = ops_eval.run(out, observer=observer)
            live.assert_not_called()
        self.assertEqual(json.loads((path / "report.json").read_bytes()), report)
        self.assertIn("逐题定位", (path / "report.md").read_text())
        self.assertEqual(report["seen"], report["cases"])
        self.assertEqual(report["cases"], 92)
        # 复用本次矩阵落盘的报告，验证观测页读取路径。不得在这里另跑一轮。
        from agents import ops_reports
        saved = ops_reports.load(path.parent, dict(key=path.name, origin="retest", format="report"))
        self.assertEqual(saved["status"], "completed")
        from agents import ops_metrics
        stats = ops_metrics.summarize(saved)
        self.assertTrue(stats["accepted"])
        self.assertEqual(stats["tools"]["calls"], sum(r["tool_calls"] for r in (
            json.loads(line) for line in (path/"cases.jsonl").read_text().splitlines())))
        self.assertTrue(all(c["material"] for c in saved["cases"]))
        self.assertEqual({c["id"]: c["scores"]["passed"] for c in saved["cases"]}, report["outcomes"])
        self.assertTrue(all(report["outcomes"].values()))
        self.assertEqual(len(report["dataset"]["sha256"]), 64)
        self.assertEqual(len(report["original_sha256"]), 6)
        self.assertEqual(report["inference"]["transport"], "disabled")
        for key, total in zip(ops_eval.SUITES, [60, 4, 10, 6, 8, 4]):
            self.assertEqual(report["groups"][key]["passed"], [total, total])
        by_id = {r["id"]: r for r in json.loads((path/"catalog.json").read_bytes())}
        self.assertEqual(by_id.keys(), report["outcomes"].keys())
        rows = {}
        for line in (path / "cases.jsonl").read_text().splitlines():
            item = json.loads(line)
            self.assertEqual(item["run_id"], report["run_id"])
            self.assertEqual(item["legacy_id"], by_id[item["id"]]["legacy_id"])
            self.assertEqual(len(item["calls"]), item["tool_calls"])
            self.assertTrue(item["trace_ids"])
            rows[item["legacy_id"]] = item
        missing = rows["现场-03"]["scores"]
        for key in ("http_ok", "tools_ok", "evidence_consistent", "passed"):
            self.assertIs(missing[key], True)
        self.assertIs(missing["evidence_available"], False)
        self.assertIs(rows["模型-09"]["scores"]["tools_ok"], False)
        timeout = rows["模型-07"]
        self.assertEqual(timeout["mode"], "mock")
        self.assertTrue(timeout["scores"]["tools_ok"])
        self.assertIsNone(timeout["tokens"])
        self.assertEqual(rows["hold-5"]["scores"]["evidence_available"], True)
        self.assertEqual(len(rows["transfer-1"]["trace_ids"]), 4)
        self.assertEqual(rows["hold-6"]["clarifications"], 1)
        self.assertEqual(rows["hold-6"]["tool_calls"], 0)
        first, second = list(by_id)[:2]
        old = dict(report, outcomes={**report["outcomes"], first: False})
        new = dict(report, outcomes={**report["outcomes"], second: False})
        diff = ops_eval.compare(old, new)
        self.assertEqual(diff["improvements"], [first])
        self.assertEqual(diff["regressions"], [second])
        for field in ("mode", "dataset", "grading", "schema"):
            with self.assertRaises(ValueError):
                ops_eval.compare(dict(old, **{field: None}), new)
        with self.assertRaises(ValueError), patch.object(ops_eval.frozen, "run") as legacy:
            ops_eval.run(out, suite="legacy", previous=path / "report.json")
        legacy.assert_not_called()

    def test_substring_success_and_error_status_are_not_evidence(self):
        for phrase, answer, status in [
            ("2 条", "有 12 条", "matched"), ("21, 42", "候选 121, 420", "sent"),
            ("缺", "不缺资料。按周一策略执行。", "missing_evidence"), ("21, 42", "21, 42", "error"),
        ]:
            rule = dict(must=[phrase], tools=["query"], insufficient=phrase == "缺")
            row = dict(result_status=status, summary=answer, http_ok=True, evidence_ok=True,
                       unsupported=False, calls=[dict(result_status=status)])
            self.assertFalse(ops_eval._matches_answer(rule, row), answer)

    def test_early_stop_is_distinct_from_scope_violation(self):
        one = dict(tool="query_round_send", arguments={"cross_id": "1900001"}, depends_on=[])
        two = dict(tool="diagnose_round", arguments={"cross_id": "1900001"}, depends_on=[one["tool"]])
        plan = {"steps": [one, two]}
        self.assertFalse(respects_plan(plan, [one]))
        self.assertTrue(respects_plan(plan, [one], allow_prefix=True))
        sent = dict(one, status="ok", batch_id="B1")
        why = dict(two, arguments={**two["arguments"], "batch_id": "B1"})
        self.assertTrue(respects_plan(plan, [sent, why]))
        for extra in (dict(batch_id="B2"), dict(platform_greens=[100]), dict(all_roads=True)):
            drift = dict(why, arguments={**why["arguments"], **extra})
            self.assertFalse(respects_plan(plan, [sent, drift], allow_prefix=True))
        for calls in ([dict(one, arguments={"cross_id": "1900002"})], [two], [one, two, one]):
            self.assertFalse(respects_plan(plan, calls, allow_prefix=True))

    def test_no_implicit_live_endpoint_or_fallback(self):
        with patch("agents.ops_agent.backup_gateway") as backup:
            AgentHarness()
            backup.assert_not_called()
        out = Path(self.enterContext(TemporaryDirectory()))
        with patch.dict("os.environ", {"AITC_MODEL_API_KEY": ""}):
            for kwargs in ({"port": 18093}, {"port": 18093, "suite": "dev"}, {"model": "other"}):
                with self.assertRaises(ValueError):
                    ops_eval.run(out, **kwargs)
        self.assertEqual(list(out.iterdir()), [])
