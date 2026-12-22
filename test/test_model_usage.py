"""真实计量边界与本地日志。固定时间场景不依赖运行当天日期。"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from agents.endpoint_breaker import EndpointBreakers
from agents.harness import AgentHarness
from models import ModelRequest, OpenAICompatibleLLMClient, as_model_gateway
from models.errors import ModelRequestError
from models.usage import capture_usage, model_stage
from models.usage_log import ModelUsageLog


def completion(text='{"tool_name":"clarify"}'):
    return dict(
        model="qwen-example", id="PRIVATE_ID",
        choices=[dict(message={"content": text, "reasoning_content": "PRIVATE_THOUGHT"}, finish_reason="stop")],
        usage={"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13,
               "prompt_tokens_details": {"cached_tokens": 4}},
    )


def wire_response(payload, status=200):
    response = BytesIO(json.dumps(payload).encode())
    response.status = status
    return response


def endpoint(name):
    return as_model_gateway(OpenAICompatibleLLMClient(
        base_url=f"http://127.0.0.1:1/{name}/PRIVATE_PATH?key=PRIVATE_KEY", model="configured-model",
        api_key="PRIVATE_KEY", max_retries=0,
    ))


class UsageLogTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = ModelUsageLog(self.root / "meter")
        self.gateway = endpoint("first")
        self.harness = AgentHarness(model_usage=self.store, ops_planning=False)
        self.agent = self.harness.ops_agent
        self.agent.gateway = self.gateway
        self.agent.backup = None
        self.agent.breakers = EndpointBreakers(threshold=1)

    def ask(self):
        return self.harness.handle_query(dict(
            intent="ops_query", request_text="核查这笔记录 PRIVATE_QUESTION",
            cross_id="1900001", date="2026-11-25", time="08:00",
        ))

    def test_response_id_and_actual_status_link_trace_to_ledger(self):
        identifier = "chatcmpl-0123456789abcdef"
        reply = wire_response(dict(completion(), id=identifier), status=201)
        with patch("models.openai_compatible.request.urlopen", return_value=reply):
            trace = self.ask()["meta"]["trace"]
        step = next(s for s in trace["steps"] if s["name"] == "model.select")
        row, = self.store.query({"call_id": step["call_id"]}, details=True)["calls"]
        for event in (row, step):
            self.assertEqual(event["server_response_id"], identifier)
            self.assertEqual(event["http_status"], 201)
            self.assertNotIn("PRIVATE_", str(event))

    def test_missing_or_unsafe_response_id_not_logged_or_fabricated(self):
        for value in (None, 123, ["bad"], "PRIVATE_ID", "chatcmpl-HIDE:PRIVATE_KEY",
                      "chatcmpl-1234567890abcdef?key=PRIVATE_KEY", "chatcmpl-" + "f" * 65):
            with self.subTest(value=value):
                data = completion()
                if value is None:
                    del data["id"]
                else:
                    data["id"] = value
                with patch("models.openai_compatible.request.urlopen", return_value=wire_response(data)):
                    trace = self.ask()["meta"]["trace"]
                step = next(s for s in trace["steps"] if s["name"] == "model.select")
                row, = self.store.query({"call_id": step["call_id"]}, details=True)["calls"]
                self.assertIsNone(step.get("server_response_id"))
                self.assertIsNone(row.get("server_response_id"))
                self.assertEqual((row["status"], row["http_status"]), ("ok", 200))

    def test_bad_response_retains_http_metadata_and_skips_sensitive_body(self):
        identifier = "87c59479-7259-430c-8287-6f2b0fb5f8e2"
        reply = wire_response(dict(completion(), id=identifier, choices=[]))
        with patch("models.openai_compatible.request.urlopen", return_value=reply):
            trace = self.ask()["meta"]["trace"]
        step = next(s for s in trace["steps"] if s["name"] == "model.select")
        row, = self.store.query({"call_id": step["call_id"]}, details=True)["calls"]
        self.assertEqual(row["status"], "invalid_response")
        self.assertEqual((row["http_status"], row["server_response_id"]), (200, identifier))
        self.assertNotIn("PRIVATE_", str(row))

    def test_action_failure_preserves_transport_success_and_reason(self):
        record = {"status": "ok"}
        reply = wire_response(dict(completion(), id="chatcmpl-0123456789abcdef"))
        with capture_usage(self.store, "ops_query"), model_stage("model.summary", record), \
             patch("models.openai_compatible.request.urlopen", return_value=reply):
            self.gateway.provider.client.chat([])
            record.update(status="failed", action_error="multiple_actions", degradation="use_tool_result")
        row, = self.store.query({"call_id": record["call_id"]}, details=True)["calls"]
        self.assertEqual((row["http_status"], row["status"]), (200, "invalid_response"))
        self.assertEqual((row["error"], row["action_error"]), ("invalid_action", "multiple_actions"))
        self.assertEqual(row["degradation"], "use_tool_result")

    def test_retry_has_distinct_transport_metadata(self):
        failure = HTTPError("http://localhost", 503, "busy", {}, BytesIO(b'{"error":"PRIVATE_ERROR"}'))
        identifier = "chatcmpl-0123456789abcdef"
        reply = wire_response(dict(completion(), id=identifier))
        with capture_usage(self.store, "agent.tools"), patch("models.openai_compatible.time.sleep"), \
             patch("models.openai_compatible.request.urlopen", side_effect=[failure, reply]):
            self.gateway.provider.client.chat([], max_retries=1)
        rows = sorted(self.store.query({}, details=True)["calls"], key=lambda r: r["attempt"])
        self.assertEqual([(r["http_status"], r.get("server_response_id")) for r in rows],
                         [(503, None), (200, identifier)])
        self.assertNotEqual(rows[0]["call_id"], rows[1]["call_id"])
        self.assertNotIn("PRIVATE_", str(rows))

    def test_qwen_only_lifts_response_format_without_mutating_request(self):
        fmt = {"type": "json_schema", "json_schema": {"name": "action", "schema": {"type": "object"}}}
        extra = {"response_format": fmt, "custom_key": 42}
        with patch("models.openai_compatible.request.urlopen", return_value=wire_response(completion())) as wire:
            self.gateway.provider.client.chat([], extra_body=extra)
        payload = json.loads(wire.call_args.args[0].data)
        self.assertEqual(payload["response_format"], fmt)
        self.assertEqual(payload["extra_body"], {"custom_key": 42})
        self.assertEqual(extra, {"response_format": fmt, "custom_key": 42})

    def test_primary_timeout_then_open_only_backup_charged_during_cooldown(self):
        self.agent.backup = endpoint("second")
        with patch.object(OpenAICompatibleLLMClient, "_open_json",
                          side_effect=[TimeoutError("PRIVATE_ERROR"), completion(), completion()]) as wire:
            one = self.ask()["meta"]["trace"]
            two = self.ask()["meta"]["trace"]
        self.assertEqual(wire.call_count, 3)
        self.assertEqual((one["model_usage"]["calls"], two["model_usage"]["calls"]), (2, 1))
        self.assertEqual(self.store.query({}, details=False)["total"]["backup_calls"], 2)
        result = self.store.query({"query_trace_id": two["query_trace_id"]}, details=False)["total"]
        self.assertEqual((result["calls"], result["skipped"], result["total_tokens"]), (1, 1, 13))
        self.assertEqual(result["cached_tokens"], 4)
        self.assertEqual(result["missing_usage"], 0)
        rows = self.store.query({"status": "skipped"}, details=True)["calls"]
        self.assertEqual((len(rows), rows[0]["attempt"], rows[0]["error"]), (1, 0, "cooldown"))
        self.assertNotIn("PRIVATE_", "".join(f.read_text() for f in self.store.directory.iterdir()))

    def test_same_endpoint_never_reports_an_unattempted_failover(self):
        self.agent.backup = endpoint("first")
        with patch.object(OpenAICompatibleLLMClient, "_open_json", side_effect=TimeoutError()) as wire:
            self.ask()
            self.ask()
        self.assertEqual(wire.call_count, 1)
        report = self.store.query({}, details=False)["total"]
        self.assertEqual(report["degradations"], {"clarify": 2})
        self.assertEqual((report["calls"], report["skipped"], report["backup_calls"]), (1, 1, 0))

    def test_missing_or_malformed_usage_and_invalid_model_actions(self):
        bad = completion("PRIVATE_INVALID")
        wrong = completion()
        wrong["usage"] = {"total_tokens": True, "completion_tokens": -8}
        malformed = completion()
        malformed["choices"] = []
        with patch.object(OpenAICompatibleLLMClient, "_open_json", side_effect=[bad, wrong, malformed]):
            traces = [self.ask()["meta"]["trace"] for _ in range(3)]
        report = self.store.query({}, details=False)["total"]
        self.assertEqual((report["calls"], report["failed"], report["missing_usage"]), (3, 2, 1))
        self.assertEqual(report["known_total_tokens"], 26)
        self.assertIsNone(report["total_tokens"])
        self.assertEqual([t["model_usage"]["total_tokens"] for t in traces], [13, None, 13])
        self.assertEqual(next(step["model"] for step in traces[-1]["steps"] if step["name"] == "model.select"),
                         "qwen-example")
        self.assertEqual(report["errors"], {"invalid_response": 1, "invalid_action": 1})

    def test_request_construction_failure_never_counts_as_transfer(self):
        with patch("models.openai_compatible.request.urlopen") as wire:
            self.gateway.provider.client.base_url = "bad-url"
            trace = self.ask()["meta"]["trace"]
            self.assertEqual(trace["model_usage"]["network_attempts"], 0)
            self.assertEqual(trace["model_usage"]["calls"], 0)
            with capture_usage(self.store, "ops_query"), self.assertRaises(ModelRequestError):
                self.gateway.provider.client.chat([], extra_body={"bad": object()})
            wire.assert_not_called()
        self.assertFalse(self.store.directory.exists())

    def test_disk_failure_does_not_repeat_request_or_open_breaker(self):
        self.store.directory.write_text("blocked")
        with patch.object(OpenAICompatibleLLMClient, "_open_json", return_value=completion()) as wire:
            with self.assertLogs("models.usage", level="WARNING"):
                trace = self.ask()["meta"]["trace"]
        model = next(s for s in trace["steps"] if s["name"] == "model.select")
        self.assertEqual((wire.call_count, model["status"], model["breaker_after"]), (1, "ok", "closed"))
        self.assertEqual(model["usage_log_status"], "unavailable")
        self.assertEqual(trace["model_usage"]["total_tokens"], 13)

    def test_parallel_harness_calls_keep_distinct_ids(self):
        with patch.object(OpenAICompatibleLLMClient, "_open_json", return_value=completion()):
            with ThreadPoolExecutor(max_workers=4) as pool:
                traces = list(pool.map(lambda _: self.ask()["meta"]["trace"], range(8)))
        pairs = {(t["query_trace_id"], s["call_id"]) for t in traces
                 for s in t["steps"] if s["name"] == "model.select"}
        rows = self.store.query({}, details=True)["calls"]
        self.assertEqual(len(rows), 8)
        self.assertEqual(pairs, {(r["query_trace_id"], r["call_id"]) for r in rows})

    def test_async_cancel_does_not_lose_a_completed_network_attempt(self):
        entered, resume = Event(), Event()

        def delayed(*args, **kwargs):
            entered.set()
            resume.wait(3)
            return completion()

        async def run():
            with capture_usage(self.store, "ops_query"):
                task = asyncio.create_task(self.gateway.invoke(ModelRequest(messages=[{"role": "user", "content": "Q"}])))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                finally:
                    resume.set()

        with patch.object(OpenAICompatibleLLMClient, "_open_json", side_effect=delayed):
            asyncio.run(run())
        self.assertEqual(self.store.query({}, details=False)["total"]["total_tokens"], 13)

    def test_clock_rollback_keeps_written_calls_without_moving_explicit_cutoff(self):
        from datetime import datetime, timedelta
        from models.usage import BEIJING

        now = datetime.now(BEIJING)
        future = (now + timedelta(minutes=2)).isoformat()
        with patch.object(OpenAICompatibleLLMClient, "_open_json", return_value=completion()), \
             patch("models.usage._now", side_effect=[future, future, now.isoformat(), now.isoformat()]):
            self.ask()
            self.ask()
        visible = self.store.query({}, details=True)
        self.assertEqual(visible["count"], 2)
        self.assertTrue(visible["end_adjusted"])
        exact = self.store.query({"end": future}, details=False)
        self.assertEqual(exact["total"]["calls"], 1)
        self.assertFalse(exact["end_adjusted"])

    def test_cross_midnight_persistence_filters_pagination_and_partial_buckets(self):
        times = ["2026-12-08T23:59:59+08:00", "2026-12-09T00:00:00+08:00", "2026-12-09T00:01:00+08:00"]
        with patch.object(OpenAICompatibleLLMClient, "_open_json", return_value=completion()), \
             patch("models.usage._now", side_effect=[t for t in times for _ in range(2)]), \
             patch("models.usage.perf_counter", side_effect=[1, 1.012, 2, 2.016, 3, 3.8]):
            for _ in times:
                self.ask()
        store = ModelUsageLog(self.store.directory)
        window = {"start": "2026-12-08T15:59:59Z", "end": "2026-12-09T00:01"}
        for unit in ["minute", "hour", "day"]:
            report = store.query(dict(window, bucket=unit), details=False)
            self.assertEqual(report["status"], "ok")
            self.assertEqual([b["total_tokens"] for b in report["buckets"]], [13, 13])
            self.assertEqual(report["total"]["latency_ms"], {"mean": 14, "max": 16, "p50": 12, "p95": 16, "p99": 16})
            self.assertEqual(report["buckets"][0]["completed_qps"], 1)
        first = store.query(dict(window, limit="1"), details=True)
        self.assertTrue(first["has_more"])
        second = store.query(dict(window, limit="1", offset="1"), details=True)
        self.assertFalse(second["has_more"])
        self.assertNotEqual(first["calls"][0]["call_id"], second["calls"][0]["call_id"])
        self.assertEqual(store.query(dict(window, model="other"), details=True)["count"], 0)
        self.assertEqual(store.query(dict(window, stage="model.select"), details=True)["count"], 2)

    def test_corruption_and_unknown_dates_are_not_silently_zero(self):
        params = {"start": "2026-12-08", "end": "2026-12-10", "bucket": "day"}
        with patch.object(OpenAICompatibleLLMClient, "_open_json", return_value=completion()), \
             patch("models.usage._now", return_value="2026-12-08T22:03:04+08:00"):
            self.ask()
        path = self.store.directory / "2026-12-08.jsonl"
        row = json.loads(path.read_text())
        with path.open("a") as fh:
            print(json.dumps(row), file=fh)
            print("{broken", file=fh)
            print(json.dumps(dict(row, started_at="PRIVATE_RAW")), file=fh)
            print(json.dumps(dict(row, prompt="PRIVATE_RAW")), file=fh)
        stats = self.store.query(params, details=False)
        self.assertEqual((stats["status"], stats["invalid_rows"], stats["count"]), ("partial", 3, 1))
        self.assertEqual((stats["duplicate_rows"], stats["total"]["total_tokens"]), (1, 13))
        self.assertEqual(stats["missing_days"], ["2026-12-09"])
        self.assertNotIn("PRIVATE_RAW", str(self.store.query({k: params[k] for k in ("start","end")}, details=True)))

    def test_reject_invalid_windows_and_unknown_query_fields(self):
        for params in ({"start": "T"}, {"end": "0001-01-01"}, {"start": "2026-01-01", "end": "2026-01-01"},
                       {"start": "2026-01-01", "end": "2026-01-03", "bucket": "minute"},
                       {"bucket": "week"}, {"path": "other"}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.store.query(params, details=False)
        for params in ({"limit": "0"}, {"limit": "101"}, {"offset": "-1"}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.store.query(params, details=True)
