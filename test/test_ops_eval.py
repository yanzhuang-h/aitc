"""总控查询冻结集、MCP 工具与 Langfuse SDK 本地导出验证。"""

import asyncio
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from tools.eval_ops_agent import DATASET, ROOT, code_provenance, install_inputs, make_agent, run


class OpsEvaluationTest(unittest.TestCase):
    def test_exported_code_never_uses_a_parent_checkout(self):
        with tempfile.TemporaryDirectory() as directory, patch("tools.eval_ops_agent.subprocess.check_output") as git:
            for stamp, expected in (("a" * 40, "a" * 40), ("not-exported", "unknown")):
                with patch("tools.eval_ops_agent.ARCHIVE_COMMIT", stamp):
                    self.assertEqual(code_provenance(Path(directory)), (expected, None))
            git.assert_not_called()

    def test_loop_checks_are_separate_from_the_frozen_suite(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            report = run(out, loop=True)
            self.assertEqual(report["stats"]["correct"], [4, 4])
            self.assertEqual(report["stats"]["unsupported_cause"], [0, 2])
            self.assertEqual(report["cases"]["入口-单查"]["model_calls"], 0)
            self.assertTrue((out / "loop/latest.json").exists())
            self.assertFalse((out / "latest.json").exists())

    def test_frozen_cases_and_diff(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            report = run(out)
            self.assertGreaterEqual(len(report["cases"]), 50)
            self.assertEqual(report["stats"]["correct"], [len(report["cases"])] * 2)
            self.assertEqual(report["stats"]["unsupported_cause"][0], 0)
            for result in report["cases"].values():
                usage = result["trace"]["model_usage"]
                self.assertEqual(result["tokens"], usage["total_tokens"])
                self.assertEqual(result["model_calls"], usage["calls"])
                if not result["model_calls"]:
                    self.assertEqual(usage["total_tokens"], 0)
                else:
                    self.assertIsNone(usage["total_tokens"])
            existing = json.loads((out / "latest.json").read_text())
            existing["cases"]["现场-01"]["passed"] = False
            (out / "latest.json").write_text(json.dumps(existing))
            self.assertIn("现场-01", run(out)["improvements"])

    def test_reported_model_and_supplied_token_usage(self):
        from models import ModelGateway
        from models.schemas import ModelResponse
        from models.providers import MockProvider
        from agents.ops_agent import OpsAgent

        def reply(content):
            return ModelResponse(
                content=json.dumps(content),
                raw={"model": "fixture-served", "usage": {"total_tokens": 7}},
            )

        provider = MockProvider([reply({"tool_name": "query_round_send"}), reply({"order": [1, 0]})])
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {"AITC_DIAGNOSTIC_LOG_DIR": tmp}),
        ):
            install_inputs(Path(tmp), ["s"], json.loads((DATASET / "fixtures.json").read_text()))
            response = OpsAgent(ModelGateway(provider), planning=False).run(
                dict(cross_id="1900001", date="2026-11-25", time="08:00", request_text="核查记录")
            )
        self.assertEqual(response["meta"]["summary_source"], "model_selected_evidence")
        generations = [s for s in response["meta"]["trace"]["steps"] if s["name"].startswith("model.")]
        self.assertEqual([s["model"] for s in generations], ["fixture-served"] * 2)
        self.assertEqual(sum(s["usage"]["total_tokens"] for s in generations), 14)
        totals = response["meta"]["trace"]["model_usage"]
        self.assertEqual(totals["total_tokens"], 14)
        self.assertIsNone(totals["completion_tokens"])

    def test_token_usage_is_partial_or_complete_without_breaking_evidence(self):
        from models import ModelGateway
        from models.schemas import ModelResponse
        from models.providers import MockProvider
        from agents.ops_agent import OpsAgent

        def run_with(first, second):
            agent = OpsAgent(ModelGateway(MockProvider([
                ModelResponse(content=json.dumps({"tool_name": "query_round_send"}), raw={"usage": first}),
                ModelResponse(content=json.dumps({"use_summary": True}), raw={"usage": second}),
            ])), planning=False)
            result = agent.run(dict(cross_id="1900001", date="2026-11-25", time="08:00", request_text="核查记录"))
            self.assertEqual(result["data"]["status"], "sent")
            return result["meta"]["trace"]["model_usage"]

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"AITC_DIAGNOSTIC_LOG_DIR": tmp}):
            install_inputs(Path(tmp), ["s"], json.loads((DATASET / "fixtures.json").read_text()))
            usage = run_with({"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10},
                             {"prompt_tokens": 4, "completion_tokens": 0, "total_tokens": 4})
            self.assertEqual((usage["calls"], usage["network_attempts"], usage["missing_usage"]), (2, 0, 0))
            self.assertEqual((usage["prompt_tokens"], usage["completion_tokens"], usage["total_tokens"]), (12, 2, 14))
            for invalid in (None, "broken", {"total_tokens": -2}, {"total_tokens": True}):
                with self.subTest(invalid=invalid):
                    usage = run_with(invalid, {"total_tokens": 0})
                    self.assertIsNone(usage["total_tokens"])
                    self.assertIsNone(usage["prompt_tokens"])
                    self.assertEqual(usage["known_total_tokens"], 0)
                    self.assertEqual(usage["missing_usage"], 1)

    def test_stdio_diagnostics_only_discovers_and_queries_send(self):
        from mcp import Client, StdioServerParameters

        async def check(tmp):
            env = {**os.environ, "AITC_DIAGNOSTIC_LOG_DIR": tmp}
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "agents.mcp_server", "--diagnostics-only"],
                cwd=str(ROOT),
                env=env,
            )
            async with Client(params) as client:
                listed = await client.list_tools()
                self.assertEqual({x.name for x in listed.tools}, {"query_round_green_wave", "diagnose_round", "query_round_send", "query_latest_report", "query_latest_plan", "query_latest_send", "query_flow_passages", "query_flow_membership", "query_learning_evidence"})
                learn = next(t for t in listed.tools if t.name == "query_learning_evidence")
                self.assertEqual(learn.input_schema["required"], ["date"])
                result = await client.call_tool(learn.name, {"cross_id": "1700035", "date": "2026-11-14"})
                self.assertIn("missing", str(result.content))
                flow = next(t for t in listed.tools if t.name == "query_flow_passages")
                self.assertEqual(flow.input_schema["properties"]["all_roads"]["type"], "boolean")
                args = {"date": "2026-11-25", "time": "08:00"}
                ask = await client.call_tool(flow.name, args)
                self.assertIn("clarify", str(ask.content))
                full = await client.call_tool(flow.name, dict(args, all_roads=True))
                self.assertIn("全部路口", str(full.content))
                for name in ("query_round_send", "diagnose_round", "query_round_green_wave"):
                    reply = await client.call_tool(
                        name, {"cross_id": "1700035", "date": "2026-11-25", "time": "08:00"}
                    )
                    self.assertFalse(reply.is_error)
                    self.assertIn("08:00:14", str(reply.content))
                    if name == "query_round_green_wave":
                        self.assertIn("green_wave", str(reply.content))
                        self.assertIn("missing_evidence", str(reply.content))

        with tempfile.TemporaryDirectory() as tmp:
            install_inputs(Path(tmp), ["hist-s"], json.loads((DATASET / "history.json").read_text()))
            asyncio.run(check(tmp))

    def test_export_exit_cannot_replace_evidence_or_business_error(self):
        from contextlib import contextmanager
        from agents.ops_trace import query_trace, step

        class Exporter:
            @contextmanager
            def start_as_current_observation(self, **kwargs):
                yield self
                raise OSError("private exporter detail")

            def update(self, **kwargs):
                pass

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {
                "AITC_DIAGNOSTIC_LOG_DIR": tmp,
                "LANGFUSE_PUBLIC_KEY": "test",
                "LANGFUSE_SECRET_KEY": "test",
            }),
            patch("langfuse.get_client", return_value=Exporter()),
        ):
            install_inputs(Path(tmp), ["s"], json.loads((DATASET / "fixtures.json").read_text()))
            result = make_agent("summary_timeout").run(
                dict(cross_id="1900001", date="2026-11-25", time="08:00", request_text="核查这笔记录")
            )
            with self.assertRaisesRegex(ValueError, "original"):
                with query_trace(), step("tool"):
                    raise ValueError("original")

        self.assertEqual(result["data"]["status"], "sent")
        trace = result["meta"]["trace"]
        self.assertEqual(trace["export_status"], "unavailable")
        self.assertEqual(sum(s["name"] == "tool" for s in trace["steps"]), 1)
        self.assertNotIn("private exporter detail", json.dumps(result))

    def test_langfuse_sdk_exports_summary_timeout_and_send_only_trace(self):
        from langfuse import Langfuse
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
        from opentelemetry.sdk.trace import TracerProvider

        spans = []

        class Collector(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                if self.path.endswith("/v1/traces"):
                    packet = ExportTraceServiceRequest.FromString(body)
                    for resource in packet.resource_spans:
                        for scope in resource.scope_spans:
                            spans.extend(scope.spans)
                self.send_response(200)
                self.send_header("Content-Type", "application/x-protobuf")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        with (
            ThreadingHTTPServer(("127.0.0.1", 0), Collector) as srv,
            tempfile.TemporaryDirectory() as tmp,
        ):
            thread = Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            client = Langfuse(
                public_key="pk-lf-local-ops-test",
                secret_key="sk-lf-local-ops-test",
                base_url="http://127.0.0.1:%d" % srv.server_port,
                tracer_provider=TracerProvider(),
            )
            try:
                install_inputs(Path(tmp), ["s"], json.loads((DATASET / "fixtures.json").read_text()))
                env = {
                    "AITC_DIAGNOSTIC_LOG_DIR": tmp,
                    "LANGFUSE_PUBLIC_KEY": "test",
                    "LANGFUSE_SECRET_KEY": "test",
                }
                with patch.dict(os.environ, env), patch("langfuse.get_client", return_value=client):
                    args = dict(cross_id="1900001", date="2026-11-25", time="08:00")
                    from models import ModelGateway
                    from models.schemas import ModelResponse
                    from models.providers import MockProvider

                    agent = make_agent("off")
                    agent.gateway = ModelGateway(MockProvider())
                    selection = ModelResponse(content='{"tool_name":"query_round_send"}', raw={
                        "model": "served-qwen", "usage": {
                            "prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10,
                        },
                    })
                    with patch.object(agent.gateway, "invoke_sync", side_effect=[selection, TimeoutError("fixture")]):
                        first = agent.run(
                            dict(args, request_text="帮我核查这笔记录")
                        )
                    direct = make_agent("off").run(args, "query_round_send")
                client.flush()

                def by_id(result):
                    trace_id = result["meta"]["trace"]["query_trace_id"]
                    return [span for span in spans if span.trace_id.hex() == trace_id]

                self.assertTrue(
                    {"aitc.ops.query", "model.select", "tool", "model.summary", "return"}
                    <= {s.name for s in by_id(first)}
                )
                self.assertEqual(
                    {s.name for s in by_id(direct)},
                    {"aitc.ops.query", "route", "tool", "archive_lookup", "return"},
                )
                lookups = [s for s in by_id(direct) if s.name == "archive_lookup"]
                self.assertEqual(len(lookups), 1)
                self.assertIn("send", str(lookups[0].attributes))
                summary = next(s for s in by_id(first) if s.name == "model.summary")
                self.assertIn("timeout", str(summary.attributes))
                select = next(s for s in by_id(first) if s.name == "model.select")
                usage_key = "langfuse.observation.usage_details"
                exported = {a.key: a.value.string_value for a in select.attributes}
                self.assertEqual(json.loads(exported[usage_key]), {"input": 8, "output": 2, "total": 10})
                root = next(s for s in by_id(first) if s.name == "aitc.ops.query")
                self.assertIn("known_total_tokens", str(root.attributes))
                self.assertNotIn(usage_key, {a.key for a in root.attributes})
                self.assertNotIn(usage_key, {a.key for a in summary.attributes})
                final = next(s for s in by_id(first) if s.name == "return")
                self.assertIn("summary_source", str(final.attributes))
                self.assertIn("tool", str(final.attributes))
                self.assertNotIn("additional", str(spans))
            finally:
                client.shutdown()
                srv.shutdown()
                thread.join()
