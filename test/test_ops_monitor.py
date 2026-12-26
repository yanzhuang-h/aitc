"""总控新增回归。首组按 12 月 21 日终端照片重建字段子集，其他均为隔离样例。"""

from http.client import HTTPConnection
import json
import os
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agents.ops_monitor import OpsMonitor
from tools.eval_ops_agent import DATASET, install_inputs, make_agent
from tools.ops_memory_local import local_server


class OpsMonitorTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.archive = root / "archive"
        runs = self.archive / "experience_pool/runs"
        runs.mkdir(parents=True)
        self.day = "2026-11-14"
        self.road = "1700035"
        self.row = dict(status="completed_already_applied", source_date=self.day, candidate_count=305,
                        table_updated=False, rebuild_required_roads=[self.road, "1700036"])
        (runs / f"{self.day}.json").write_text(json.dumps(self.row))
        (runs / "2026-11-13.json").write_text("{")
        self.token = token_hex(32)
        self.reports = root / "reports"
        self.reports.mkdir()
        self.enterContext(patch.dict(os.environ, AITC_OPS_LOCAL_TOKEN=self.token, AITC_OPS_EVAL_DIR=str(self.reports)))
        self.server = self.enterContext(local_server(archive=self.archive, db=root / "db/ops.db", ttl_seconds=600, port=0, legacy=True))

    def send(self, body=None, *, path="/api/agent/observability", expected=200, auth=True):
        client = HTTPConnection(*self.server.address, timeout=10)
        try:
            headers = {"Authorization": "Bearer " + self.token} if auth else {}
            client.request("POST" if body else "GET", path, json.dumps(body) if body else None, headers)
            response = client.getresponse()
            raw = response.read().decode()
            self.assertEqual(response.status, expected, raw)
            self.assertNotIn(self.token, raw)
            self.assertIn("no-store", response.headers["Cache-Control"])
            return raw if path == "/ops" else json.loads(raw)
        finally:
            client.close()

    def test_learning_questions_only_access_the_requested_scope(self):
        cases = [
            ("补训-01", "1700035 2026-11-14 为什么 table_updated=False", "partial"),
            ("补训-02", "2026-11-14 哪些路口需要顺序重建？", "partial"),
            ("补训-03", "1700035 2026-11-13 补训结果", "error"),
            ("补训-04", "1700035 2026-11-12 入池了吗", "missing"),
            ("补训-05", "2026-11-14 补训结果", "clarify"),
            ("补训-06", "1700035 和 1700036 2026-11-14 补训情况", "clarify"),
            ("补训-07", "帮我执行补训 1700035 2026-11-14", "clarify"),
            ("补训-08", "通州区 2026-11-14 哪些路口需要顺序重建", "clarify"),
            ("补训-09", "1700035 2026-11-14 复核任务编号 ../R1 补训情况", "clarify"),
            ("补训-10", "2026-11-14 全部路口 补训 1700035", "clarify"),
            ("补训-11", "1700035 2026-11-14 批次 B2 经验是否改变了绿时", "partial"),
            ("补训-12", "1700035 2026-11-14 排除复核任务 R2 的补训结果", "clarify"),
            ("补训-13", "1700035 2026-11-14 复核任务 R2 以外补训", "clarify"),
            ("补训-14", "1700035 2026-11-14 复核编号 R1 或 R2 补训情况", "clarify"),
            ("补训-15", "1700035 2026-11-14 为什么 table_updated=True", "partial"),
        ]
        for key, text, status in cases:
            with self.subTest(key):
                reply = self.send(dict(intent="ops_query", case_id=key, request_text=text), path="/api/agent/query")
                data, trace = reply["data"], reply["meta"]["trace"]
                self.assertEqual(data["status"], status)
                self.assertEqual(trace["model_usage"]["calls"], 0)
                self.assertEqual([s["name"] for s in trace["steps"]], ["route", "return"] if status == "clarify"
                                 else ["route", "tool", "learning.evidence", "return"])
                if status != "clarify":
                    self.assertEqual(trace["steps"][1]["tool"], "query_learning_evidence")
                if key in ("补训-01", "补训-02"):
                    self.assertFalse(data["table_updated"])
                    self.assertIn("顺序重建", reply["summary"])
                    self.assertEqual(data["sources"], ["experience_pool/runs/2026-11-14.json"])
                    if key == "补训-01":
                        self.assertTrue(data["requires_chronological_rebuild"])
                        self.assertNotIn("1700036", str(reply))
                    else:
                        self.assertEqual(data["rebuild_required_roads"], [self.road, "1700036"])
                        self.assertEqual(data["qualified_samples"], 305)
                if key == "补训-15":
                    self.assertIn("与提问中的 table_updated 值不同", reply["summary"])
                    self.assertTrue(data["reported_value_conflict"])
                    self.assertFalse(data["table_updated"])
                if key == "补训-11":
                    self.assertIsNone(trace["steps"][-1]["batch_id"])
                    self.assertTrue(data["missing"])
        self.assertEqual(len(self.send()["traces"]), len(cases))

    def test_explicit_intent_uses_same_read_only_tool(self):
        from runtime.http_server import HttpRuntimeServer

        server = HttpRuntimeServer(
            host="127.0.0.1", port=0, ingestor=None, config_service=None, query_service=None, ops_planning=False,
        )
        server.start()
        self.addCleanup(server.stop)
        self.server = server
        self.send(expected=403)
        a = self.send(dict(intent="query_learning_evidence", cross_id=self.road, date=self.day), path="/api/agent/query")
        b = self.send(dict(request_text="1700035 2026-11-14 补训结果"), path="/api/agent/query")
        self.assertEqual(a["data"], b["data"])
        self.assertEqual(a["summary"], b["summary"])
        self.assertIn("顺序重建", a["summary"])
        self.assertEqual(a["meta"]["trace"]["steps"][1]["tool"], "query_learning_evidence")
        self.assertNotEqual(a["meta"]["trace"]["query_trace_id"], b["meta"]["trace"]["query_trace_id"])

    def test_dashboard_report_and_scoped_trace(self):
        html = self.send(path="/ops", auth=False)
        for marker in ("总控运行观测", "评测对照", "caseId", "compareRun", "against", "audit_comparable"):
            self.assertIn(marker, html)
        self.assertNotIn("innerHTML", html)
        self.send(auth=False, expected=401)
        self.assertEqual(self.send()["evaluations"]["offline"]["status"], "missing")
        f = self.reports / "latest.json"
        f.write_text("bad")
        self.assertEqual(self.send()["evaluations"]["offline"]["status"], "invalid")
        stats = dict(correct=[2, 3], unsupported_cause=[0, 1], tool_choice=[1, 2], grounded_summary=[1, 2])
        f.write_text(json.dumps(dict(code="ab" * 20, dataset_sha256="cd" * 32, stats=stats,
                                     cases={"private": "do-not-copy"}, regressions=[], real_model_evaluated=False)))
        self.send({"intent": "ops_query", "request_text": "1700035 未授权原文 2026-11-14 补训情况"},
                  path="/api/agent/query")
        data = self.send()
        self.assertNotIn("未授权原文", str(data))
        self.assertNotIn("do-not-copy", str(data))
        self.assertNotIn("experience_pool/", str(data))
        self.assertEqual(data["evaluations"]["offline"]["correct"], [2, 3])
        self.assertEqual(data["traces"][0]["tools"], ["query_learning_evidence"])
        self.assertFalse(data["traces"][0]["degraded"])
        self.assertEqual(data["stats"]["queries"], 1)
        self.assertEqual(self.server._monitor.snapshot("other")["traces"], [])

    def test_all_suites_use_separate_reports_and_keep_private_cases_out(self):
        for prefix, folder, count in (("", "", 60), ("loop_", "loop", 4), ("multi_", "multi", 10)):
            for live in (True, False):
                target = self.reports / folder / ("live" if live else "") / "latest.json"
                target.parent.mkdir(exist_ok=True, parents=True)
                total = 4 if live else count
                stats = dict(correct=[total, total], unsupported_cause=[0, 0],
                             tool_choice=[1, 1], grounded_summary=[1, 1])
                target.write_text(json.dumps(dict(code="abcdef", dataset_sha256="12"*32, stats=stats,
                                                 cases={"private": "do-not-copy"}, regressions=[],
                                                 real_model_evaluated=live)))
                reports = self.send()["evaluations"]
                report = reports[prefix + ("live" if live else "offline")]
                self.assertEqual(report["correct"], [total, total])
                self.assertIs(report["live"], live)
                self.assertNotIn("do-not-copy", str(reports))
        self.assertEqual(len(reports), 6)
        (self.reports / "multi/live/latest.json").write_text("{")
        reports = self.send()["evaluations"]
        self.assertEqual(reports["multi_live"]["status"], "invalid")
        self.assertEqual(reports["multi_offline"]["correct"], [10, 10])

    def test_monitor_keeps_model_fingerprints_and_each_returned_batch(self):
        cases = json.loads((DATASET / "multi/cases.json").read_text())
        case = next(c for c in cases if c["id"] == "多查-四项")
        install_inputs(self.archive, case["available"], json.loads((DATASET / "fixtures.json").read_text()))
        self.server.agent_harness.ops_agent.gateway = make_agent(case["model"]).gateway
        reply = self.send(case["input"], path="/api/agent/query")
        row = self.send()["traces"][0]
        actual = [s for s in reply["meta"]["trace"]["steps"] if s["name"].startswith("model.")]
        models = [s for s in row["steps"] if s["name"].startswith("model.")]
        self.assertEqual([s["prompt_sha256"] for s in models], [s["prompt_sha256"] for s in actual])
        self.assertNotIn("skill", models[0])
        self.assertEqual([s["skill_section"] for s in models[1:]], ["decision", "learning", "wave"])
        self.assertTrue(all(s["skill"] == "aitc-timing-evidence" and s["action"] == "next" for s in models[1:]))
        tools = [s for s in row["steps"] if s["name"] == "tool"]
        self.assertEqual([s["batch_id"] for s in tools], ["B1"] * 4)
        self.assertEqual(tools[1]["decision_trace_id"], "T1")
        self.assertEqual([s["result_status"] for s in tools], ["sent", "located", "partial", "missing_evidence"])
        self.assertEqual(row["steps"][-1]["pending_tools"], [])
        self.assertFalse(row["degraded"])
        for private in (case["input"]["request_text"], reply["summary"], "arguments", "sources"):
            self.assertNotIn(private, str(row))

    def test_monitor_rejects_invalid_fields_and_keeps_legacy_pending_tool(self):
        monitor = OpsMonitor()
        secret = "不应导出的内容"
        trace = dict(query_trace_id="q", elapsed_ms=1, steps=[
            dict(name="model.summary", status="ok", skill_status="unavailable", prompt_sha256=secret,
                 action=secret, response_format=secret, prompt=secret, answer=secret,
                 model="Qwen/"+secret, error=secret, action_error=secret),
            dict(name="model.summary", status="ok", skill=secret, skill_section=secret, tool=secret),
            dict(name="tool", status="ok", tool="query_round_send", arguments={"batch_id": "REQUEST_ONLY"},
                 batch_id=secret, decision_trace_id=secret, prompt_sha256="f" * 64, sources=[secret]),
            dict(name="return", status="ok", result_status="sent", completion="partial"),
        ])
        monitor.record("user", dict(meta=dict(trace=trace, pending_tool="diagnose_round")))
        row = monitor.snapshot("user")["traces"][0]
        self.assertEqual(row["steps"][0], dict(name="model.summary", status="ok", skill_status="unavailable"))
        self.assertEqual(row["steps"][2], dict(name="tool", status="ok", tool="query_round_send"))
        self.assertEqual(row["steps"][-1]["pending_tools"], ["diagnose_round"])
        self.assertNotIn(secret, str(row))

    def test_unfinished_check_not_hidden_by_successful_send_lookup(self):
        monitor = OpsMonitor()
        trace = dict(query_trace_id="q", elapsed_ms=1, steps=[
            dict(name="return", status="ok", result_status="sent", completion="partial",
                 pending_tools=["diagnose_round"], stop_reason="follow_up_incomplete"),
        ])
        monitor.record("user", dict(meta=dict(trace=trace)))
        report = monitor.snapshot("user")
        self.assertEqual(report["stats"]["degraded"], 1)
        row = report["traces"][0]
        self.assertEqual(row["result"], "sent")
        self.assertEqual(row["steps"][-1]["pending_tools"], ["diagnose_round"])

    def test_monitor_retains_known_tokens_after_summary_timeout(self):
        from agents.ops_trace import query_trace, step

        monitor = OpsMonitor()
        with query_trace() as trace:
            with step("model.select", invoked=True, usage={"total_tokens": 14}):
                pass
            with step("tool", tool="query_round_send", result_status="sent"):
                pass
            with self.assertRaises(TimeoutError):
                with step("model.summary", invoked=True, degradation="use_tool_result"):
                    raise TimeoutError
            with step("return", result_status="sent", summary_source="tool"):
                pass
        monitor.record("user", dict(meta=dict(trace=trace)))
        report = monitor.snapshot("user")
        row = report["traces"][0]
        self.assertEqual((report["stats"]["known_tokens"], report["stats"]["missing_tokens"]), (14, 1))
        self.assertEqual((row["calls"], row["tokens"], row["known_tokens"]), (2, None, 14))
        self.assertEqual((row["tools"], row["summary_source"]), (["query_round_send"], "tool"))
        self.assertEqual(monitor.snapshot("other")["stats"]["known_tokens"], 0)

    def test_monitor_window_and_unknown_usage(self):
        monitor = OpsMonitor()
        for i in range(201):
            trace = dict(query_trace_id=str(i), steps=[
                dict(name="model.summary", status="timeout", degradation="use_tool_result"),
                dict(name="return", status="ok", result_status="sent", batch_id="b"),
            ], model_usage=dict(calls=1, total_tokens=None), elapsed_ms=i)
            monitor.record("user", dict(meta=dict(trace=trace, summary_source="tool")))
        report = monitor.snapshot("user")
        self.assertEqual(report["stats"], dict(queries=200, degraded=200, p95_ms=190, known_tokens=0, missing_tokens=200))
        self.assertEqual(report["traces"][0]["summary_source"], "tool")
        self.assertEqual(report["traces"][-1]["query_trace_id"], "1")
