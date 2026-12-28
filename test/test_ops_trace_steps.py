"""追踪协议专项。使用小夹具和模拟模型，不另跑默认矩阵。"""
from datetime import datetime
import json
from importlib.machinery import EXTENSION_SUFFIXES
from types import SimpleNamespace
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agents.ops_projection import _request, _step
from agents.ops_trace import query_trace, step
from models import ModelGateway
from models.providers import MockProvider
from models.schemas import ModelResponse
from tools import eval_ops_planning as planning
from tools.eval_ops_agent import fixture_ref


class TraceStepTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, LANGFUSE_PUBLIC_KEY="", LANGSMITH_TRACING="false",
                                    LANGCHAIN_TRACING_V2="false", AITC_OPS_FALLBACK_MODEL=""))

    def test_projection_discovery_keeps_missing_versions_and_rejects_shadowing(self):
        with self.subTest(guard="missing"), patch.object(planning, "find_spec", return_value=None):
            row = {}
            planning._record_turn({}, (), row, 1, None, True)
            self.assertNotIn("turn", row)
        with self.subTest(guard="outside"), patch.object(
            planning, "find_spec", return_value=SimpleNamespace(origin=__file__)
        ), patch.object(planning, "import_module") as loader:
            with self.assertRaisesRegex(ImportError, "其他版本"):
                planning._projection()
            loader.assert_not_called()

        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        directory = root / "agents"
        directory.mkdir()
        source = directory / "ops_projection.py"
        binary = directory / ("ops_projection" + EXTENSION_SUFFIXES[0])
        self.enterContext(patch.object(planning, "ROOT", root))
        # 这里仅测文件选择，不加载伪扩展。下方原双轮用例实际加载本轮部署形态。
        for label, path in (("source", source), ("extension", binary)):
            path.touch()
            module = SimpleNamespace(__file__=str(path), turn_record=lambda: None)
            with (self.subTest(guard=label),
                  patch.object(planning, "find_spec", return_value=SimpleNamespace(origin=str(path))),
                  patch.object(planning, "import_module", return_value=module)):
                self.assertIs(planning._projection(), module)
            if label == "source":
                source.unlink()
        source.touch()
        with self.subTest(guard="duplicate"), patch.object(
            planning, "find_spec", return_value=SimpleNamespace(origin=str(binary))
        ):
            with self.assertRaisesRegex(ImportError, "同名遮蔽"):
                planning._projection()

    def test_direct_step_is_identifiable_without_toolnode_or_model(self):
        with query_trace() as trace:
            with step("tool", tool="query_round_send", source="registry", execution="local") as tool:
                with step("archive_lookup"):
                    pass
                tool.update(status="failed", result_status="parse_failed")
            with step("return"):
                pass
        request = _request(trace)
        tool, archive, final = request["steps"]
        self.assertEqual(len({x["step_id"] for x in request["steps"]}), 3)
        self.assertIsNone(tool["parent_step_id"])
        self.assertIsNone(final["parent_step_id"])
        self.assertEqual(archive["parent_step_id"], tool["step_id"])
        self.assertEqual(tool["result"], "parse_failed")
        self.assertEqual(tool["failure_type"], "parse_failed")
        self.assertIsNone(tool["tool_call_id"])
        self.assertEqual(tool["id_status"]["tool_call_id"], "not_generated")
        self.assertEqual(tool["id_status"]["decision_trace_id"], "not_applicable")
        self.assertEqual(request["usage"]["total_tokens"], 0)
        for item in [request, *request["steps"]]:
            self.assertLessEqual(datetime.fromisoformat(item["started_at"]), datetime.fromisoformat(item["completed_at"]))

    def test_nested_query_and_failed_tool_restore_parent(self):
        with query_trace() as outer:
            with step("route") as route:
                with query_trace() as nested, step("route") as other:
                    self.assertIsNone(other["parent_step_id"])
                with self.assertRaises(OSError), step("tool", tool="query_round_send"):
                    raise OSError("sensitive-data")
        self.assertNotEqual(outer["query_trace_id"], nested["query_trace_id"])
        request = _request(outer)
        last = request["steps"][-1]
        self.assertEqual(last["parent_step_id"], route["step_id"])
        self.assertEqual(last["result_state"], "not_generated")
        self.assertNotIn("result", last)
        self.assertEqual(last["failure_type"], "OSError")
        self.assertNotIn("sensitive-data", str(request))

    def test_old_rows_have_no_retroactive_ids_and_projection_is_stable(self):
        for status in ("read_failed", "parse_failed", "missing", "file_missing", "no_match"):
            item = dict(name="tool", tool="diagnose_round", status="ok", result_status=status,
                        arguments={"cross_id": "1700035", "batch_id": "private", "key": "private"},
                        batch_id="private", decision_trace_id="private", sources=["/private/2026-11-25_send.txt#L2"])
            row = _step(item)
            self.assertEqual(row["id_status"]["decision_trace_id"], "redacted")
            self.assertEqual(row["id_status"]["tool_call_id"], "not_collected")
            self.assertNotIn("private", str(row))
            self.assertIsNone(row["step_id"])
            self.assertIsNone(row["parent_step_id"])
            self.assertEqual(row["result"], status)
            self.assertEqual(_step(row), row)
        unknown = _step(dict(stage="tool", status="ok", result_status="private"))
        self.assertEqual(unknown["result_state"], "redacted")
        self.assertNotIn("private", str(unknown))
        self.assertEqual(_step(unknown), unknown)

    def test_model_receipt_and_call_id_remain_distinct(self):
        item = dict(name="model.select", status="ok", invoked=True, network_attempted=True,
                    step_id="1" * 32, call_id="2" * 32, server_response_id="chatcmpl-" + "3" * 24,
                    goals=["query_latest_send", "private"], reference="cutoff",
                    prompt="private", proposed_arguments={"cross_id": "private"},
                    raw="private", usage={"total_tokens": 12, "private": 1})
        projected = _step(item)
        self.assertEqual(len({projected[k] for k in ("step_id", "call_id", "server_response_id")}), 3)
        self.assertNotIn("private", str(projected))
        self.assertEqual(_step(projected), projected)
        row = _step(dict(item, server_response_id="private"))
        self.assertIsNone(row["server_response_id"])
        self.assertEqual(row["id_status"]["server_response_id"], "redacted")

    def test_review_is_billed_only_for_the_child_and_keeps_evidence_links(self):
        from types import SimpleNamespace
        from agents.ops_metrics import summarize
        from agents.ops_monitor import OpsMonitor
        from models.usage import capture_usage, model_attempt, response_fields
        from models.usage_log import ModelUsageLog

        ledger = ModelUsageLog(Path(self.enterContext(TemporaryDirectory())))
        mock = SimpleNamespace(model="stub-review", api_style="qwen", base_url="http://localhost/private")
        with capture_usage(ledger, "ops_query"), query_trace() as trace:
            with step("tool", tool="query_latest_plan", tool_call_id="1"*32, result_status="published") as tool:
                ref = trace["query_trace_id"] + "/" + tool["tool_call_id"]
            with step("specialist", role="SingleIntersectionAgent", review_status="completed", verdict="conflict",
                      tool="query_latest_plan", evidence_ref=ref, scope_ref="2"*64, raw="private"):
                with step("model.review", invoked=True, network_attempted=False, prompt="private"):
                    with model_attempt(mock, 1) as event:
                        response_fields(event, {"usage": {"total_tokens": 13}})
            with step("return", result_status="published"):
                pass
        request = _request(trace)
        _, parent, child, _ = request["steps"]
        self.assertEqual(_request(request), request)
        self.assertEqual((parent["evidence_ref"], parent["scope_ref"], parent["verdict"]), (ref, "2"*64, "conflict"))
        self.assertNotIn("usage", parent)
        self.assertEqual(child["parent_step_id"], parent["step_id"])
        self.assertEqual((request["usage"]["calls"], request["usage"]["total_tokens"]), (1, 13))
        receipt, = ledger.query({"stage": "model.review"}, details=True)["calls"]
        self.assertEqual(receipt["call_id"], child["call_id"])
        case = dict(id="review-001", turns=[dict(requests=[request])], usage=dict(model_calls=1, tokens=13))
        tokens = summarize(dict(cases=[case], total=1))["tokens"]
        self.assertEqual((tokens["calls"], tokens["total_tokens"], tokens["reconciliation"]["matched"]), (1, 13, 1))
        monitor = OpsMonitor()
        monitor.record("user", dict(meta=dict(trace=trace)))
        row, = monitor.snapshot("user")["traces"]
        self.assertEqual(row["steps"][1]["evidence_ref"], ref)
        self.assertEqual(row["steps"][2]["usage"]["total_tokens"], 13)
        self.assertEqual((row["calls"], row["tokens"]), (1, 13))
        self.assertNotIn("private", str((row, request, receipt)))

    def test_late_review_usage_is_recorded_once_without_mutating_the_trace(self):
        from contextvars import copy_context
        from types import SimpleNamespace
        from models.usage import capture_usage, model_attempt, response_fields
        from models.usage_log import ModelUsageLog

        ledger = ModelUsageLog(Path(self.enterContext(TemporaryDirectory())))
        mock = SimpleNamespace(model="stub-review", api_style="qwen", base_url="http://localhost/private")
        with capture_usage(ledger, "ops_query"), query_trace() as trace:
            with step("model.review", invoked=True, status="timeout", degradation="use_tool_result"):
                worker = copy_context()
                receipt = model_attempt(mock, 1)
                row = worker.run(receipt.__enter__)
        snapshot = json.dumps(trace)
        response_fields(row, {"usage": {"total_tokens": 15}})
        worker.run(receipt.__exit__, None, None, None)
        self.assertEqual(json.dumps(trace), snapshot)
        self.assertIsNone(trace["model_usage"]["total_tokens"])
        saved, = ledger.query({"stage": "model.review"}, details=True)["calls"]
        self.assertEqual(saved["query_trace_id"], trace["query_trace_id"])
        self.assertEqual(saved["usage"]["total_tokens"], 15)

    def test_review_projection_filters_untrusted_fields_and_ignores_expected_skips(self):
        from agents.ops_monitor import OpsMonitor

        monitor = OpsMonitor()
        for reason in ("disabled", "not_applicable", "budget", "scope", "unavailable", "expired", "timeout", "invalid"):
            with query_trace() as trace:
                with step("specialist", status="skipped", review_status=reason, verdict="consistent",
                          tool="private", role="private", evidence_ref="private", scope_ref="private"):
                    pass
                with step("return", result_status="published"):
                    pass
            monitor.record("user", dict(meta=dict(trace=trace)))
            row = monitor.snapshot("user")["traces"][0]
            self.assertEqual(row["degraded"], reason not in ("disabled", "not_applicable"))
            self.assertEqual((row["calls"], row["tokens"]), (0, 0))
            self.assertEqual(row["steps"][0]["review_status"], reason)
            self.assertNotIn("verdict", row["steps"][0])
            self.assertNotIn("private", str((row, _request(trace))))
        invalid = _step(dict(name="specialist", status="ok", review_status="private", verdict="private"))
        self.assertNotIn("private", str(invalid))

    def test_new_plan_and_confirmation_retain_bound_scope_and_request_ids(self):
        projection = planning._projection()
        self.assertIs(projection._request, _request)
        if "AITC_RELEASE_TEST_SHA" in os.environ:
            self.assertTrue(projection.__file__.endswith(tuple(EXTENSION_SUFFIXES)))
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, AITC_DIAGNOSTIC_LOG_DIR=str(root),
                                    NO_PROXY="127.0.0.1", no_proxy="127.0.0.1"))
        planning.prepare(root)
        snapshot = fixture_ref(root)
        server = planning.serve(root, None, True)
        goal = "query_latest_send"
        server.agent_harness.ops_agent.gateway = ModelGateway(MockProvider([
            ModelResponse(content=json.dumps(dict(goals=[goal], reference="new")))
        ]))
        server.start()
        self.addCleanup(server.stop)
        args = dict(cross_id="1900001", date="2026-11-25", time="08:05")
        rule = dict(id="trace-1", question="1900001 截至 2026-11-25 08:05 最近发了什么？",
                    tools=[goal], args=[args], must=["21, 42"], exclude=[])
        turn = planning.evaluate(server.address, rule, True, snapshot_ref=snapshot)["turn"]
        plan, confirm = turn["requests"]
        self.assertEqual((plan["kind"], confirm["kind"]), ("plan", "confirm"))
        self.assertEqual([plan["turn_id"], confirm["turn_id"]], [1, 2])
        self.assertTrue(plan["plan_ref"])
        self.assertEqual(plan["plan_ref"], confirm["plan_ref"])
        self.assertNotEqual(plan["query_trace_id"], confirm["query_trace_id"])
        self.assertFalse(any(s["stage"] == "tool" for s in plan["steps"]))
        proposal = next(s for s in plan["steps"] if s["stage"] == "proposal")
        approval = next(s for s in confirm["steps"] if s["stage"] == "approval")
        actual = next(s for s in confirm["steps"] if s["stage"] == "tool")
        self.assertEqual(proposal["bound_steps"], approval["bound_steps"])
        self.assertEqual(proposal["bound_steps"][0]["arguments"], args)
        self.assertEqual(actual["arguments"], args)
        self.assertEqual(actual["snapshot_ref"], snapshot)
        self.assertEqual(_request(confirm), confirm)
        self.assertEqual(actual["id_status"]["tool_call_id"], "recorded")
        self.assertEqual(actual["result_facts"]["greens"], [21, 42])
        self.assertEqual(actual["result_facts"]["program"], turn["answer"]["program"])
        self.assertTrue(turn["assertions"]["plan_match"])
        self.assertFalse(turn["assertions"]["before_confirmation"])
