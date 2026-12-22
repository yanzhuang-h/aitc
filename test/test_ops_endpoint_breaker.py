"""总控模型网关的断路、半开并发和降级测试，全程使用单调假时钟。"""

from concurrent.futures import ThreadPoolExecutor
import json
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import unittest
from unittest.mock import Mock, patch

from agents.endpoint_breaker import CircuitOpen, EndpointBreakers, endpoint_id
from agents.ops_agent import OpsAgent, SEND
from models.errors import ModelResponseError, ModelTimeoutError, ModelUnavailableError
from models.gateway import ModelGateway
from tools.eval_ops_agent import ScriptedProvider


class BreakerTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.pool = EndpointBreakers(2, 8, lambda: self.now)
        self.gateway = Mock(base_url="https://key:secret@Model:443/v1/?token=private")

    def invoke(self, event=None):
        return self.pool.invoke(self.gateway, None, event if event is not None else {})

    def trip(self):
        self.gateway.invoke_sync.side_effect = ModelUnavailableError("unavailable", 503)
        for _ in range(self.pool.threshold):
            with self.assertRaises(ModelUnavailableError):
                self.invoke()

    def test_fault_threshold_and_success_reset(self):
        self.gateway.invoke_sync.side_effect = [
            TimeoutError(),
            None,
            ConnectionError(),
            ModelTimeoutError("timeout"),
        ]
        for outcome, expected in [
            (TimeoutError, 1),
            (None, 0),
            (ConnectionError, 1),
            (ModelTimeoutError, 2),
        ]:
            ev = {}
            if outcome:
                with self.assertRaises(outcome):
                    self.invoke(ev)
            else:
                self.invoke(ev)
            self.assertEqual(ev["failures"], expected)
        for _ in range(3):
            ev = {}
            with self.assertRaises(CircuitOpen):
                self.invoke(ev)
            self.assertFalse(ev["network_attempted"])
        self.assertEqual(self.gateway.invoke_sync.call_count, 4)

    def test_atomic_probe_and_failed_probe_restarts_cooldown(self):
        self.trip()
        self.now = 8
        workers = 8
        race = Barrier(workers)
        entered, release, rest_finished = Event(), Event(), Barrier(workers)

        def blocked(request):
            entered.set()
            self.assertTrue(release.wait(5))
            raise ConnectionError()

        self.gateway.invoke_sync.side_effect = blocked

        def call(_):
            ev = {}
            race.wait(5)
            try:
                self.invoke(ev)
            except CircuitOpen:
                rest_finished.wait(5)
            except ConnectionError:
                pass
            return ev

        with ThreadPoolExecutor(workers) as executor:
            pending = [executor.submit(call, i) for i in range(workers)]
            try:
                self.assertTrue(entered.wait(5))
                rest_finished.wait(5)
            finally:
                release.set()
            events = [f.result() for f in pending]
        self.assertEqual(sum(e["network_attempted"] for e in events), 1)
        self.assertEqual(sum(e["probe"] for e in events), 1)
        self.now = 15
        with self.assertRaises(CircuitOpen):
            self.invoke()
        self.now = 16
        self.gateway.invoke_sync.side_effect = None
        ev = {}
        self.invoke(ev)
        self.assertEqual(
            [ev[k] for k in ("breaker_before", "breaker_admitted", "breaker_after")],
            ["open", "half_open", "closed"],
        )
        self.assertFalse(self.invoke_after_probe()["probe"])

    def invoke_after_probe(self):
        ev = {}
        self.invoke(ev)
        return ev

    def test_late_success_and_failure_cannot_change_new_generation(self):
        for late_result in ("success", "error"):
            with self.subTest(late_result=late_result):
                pool = EndpointBreakers(1, 2, lambda: self.now)
                entered, release = Event(), Event()

                def request(kind):
                    if kind == "slow":
                        entered.set()
                        release.wait(5)
                        if late_result == "error":
                            raise TimeoutError()
                    if kind == "trip":
                        raise TimeoutError()

                self.gateway.invoke_sync.side_effect = request
                ev = {}
                with ThreadPoolExecutor(1) as executor:
                    future = executor.submit(pool.invoke, self.gateway, "slow", ev)
                    self.assertTrue(entered.wait(5))
                    try:
                        with self.assertRaises(TimeoutError):
                            pool.invoke(self.gateway, "trip", {})
                        if late_result == "error":
                            self.now += 2
                            pool.invoke(self.gateway, "probe", {})
                    finally:
                        release.set()
                    if late_result == "error":
                        with self.assertRaises(TimeoutError):
                            future.result()
                    else:
                        future.result()
                self.assertTrue(ev["stale_completion"])
                self.assertEqual(ev["breaker_after"], "closed" if late_result == "error" else "open")

    def test_only_availability_errors_count(self):
        for error in (
            ModelUnavailableError("auth", 401),
            ModelUnavailableError("invalid", 400),
            ModelUnavailableError("quota", 429),
            ModelResponseError("malformed"),
            ValueError("args"),
        ):
            self.gateway.invoke_sync.side_effect = error
            ev = {}
            with self.assertRaises(type(error)):
                self.invoke(ev)
            self.assertEqual(ev["failures"], 0)
            self.assertFalse(ev["endpoint_fault"])
        self.trip()
        self.now = 8
        self.gateway.invoke_sync.side_effect = ModelResponseError("invalid")
        with self.assertRaises(ModelResponseError):
            self.invoke()
        self.gateway.invoke_sync.side_effect = None
        self.assertTrue(self.invoke_after_probe()["probe"])

    def test_endpoint_identity_ignores_credentials_and_model_names(self):
        same = Mock(base_url="https://model/v1")
        other = Mock(base_url="https://model/v2")
        self.assertEqual(endpoint_id(self.gateway), endpoint_id(same))
        self.assertNotEqual(endpoint_id(self.gateway), endpoint_id(other))
        self.trip()
        with self.assertRaises(CircuitOpen):
            self.pool.invoke(same, None, {})
        same.invoke_sync.assert_not_called()
        ev = {}
        self.pool.invoke(other, None, ev)
        self.assertTrue(ev["network_attempted"])
        self.assertNotIn("secret", json.dumps(ev))

    def test_process_shared_default_across_agents_and_direct_lookup(self):
        def gateway(script, model, endpoint):
            p = ScriptedProvider(script, model)
            p.base_url = endpoint
            return ModelGateway(p)

        primary = gateway(["timeout", "timeout"], "p", "http://primary/v1")
        backup = gateway([SEND, "summary"], "b", "http://backup/v1")
        args = dict(cross_id="1700035", date="2026-11-25", time="08:00", request_text="核查记录")
        with (
            TemporaryDirectory() as tmp,
            patch.dict("os.environ", {"AITC_DIAGNOSTIC_LOG_DIR": tmp}),
            patch("agents.endpoint_breaker._shared", self.pool),
        ):
            for _ in range(2):
                self.assertEqual(OpsAgent(primary, planning=False).run(args)["data"]["status"], "clarify")
            result = OpsAgent(primary, backup, planning=False).run(args)
            stages = result["meta"]["trace"]["steps"]
            attempts = [s for s in stages if s["name"] == "model.select"]
            self.assertEqual([s["network_attempted"] for s in attempts], [False, True])
            self.assertEqual(attempts[0]["status"], "skipped")
            self.assertEqual(attempts[0]["degradation"], "try_backup")
            self.assertEqual(result["data"]["status"], "file_missing")
            # 把备用也置于冷却。
            backup.provider.script = iter(["timeout", "timeout"])
            for _ in range(2):
                OpsAgent(backup, planning=False).run(args)
            result = OpsAgent(primary, backup, planning=False).run(args)
            self.assertEqual(result["data"]["status"], "clarify")
            self.assertFalse(any(s.get("network_attempted") for s in result["meta"]["trace"]["steps"]))
            direct = OpsAgent(primary, backup, planning=False).run(args, SEND)
            direct_steps = direct["meta"]["trace"]["steps"]
            self.assertEqual(
                [s["name"] for s in direct_steps], ["route", "tool", "archive_lookup", "return"]
            )
            self.assertEqual(direct_steps[2]["kind"], "send")
            self.assertFalse(any(s.get("network_attempted") for s in direct_steps))

    def test_summary_open_or_timeout_preserves_single_tool_result(self):
        for during_tool in (True, False):
            with self.subTest(during_tool=during_tool):
                pool = EndpointBreakers(1, 5, lambda: self.now)
                p = ScriptedProvider([SEND, "timeout"], "fixture")
                p.base_url = "http://example.invalid/v1"
                gw = ModelGateway(p)
                backup = Mock(base_url="http://backup.invalid", model="backup")
                agent = OpsAgent(gw, backup, breakers=pool, planning=False)

                def tool(**args):
                    if during_tool:
                        with self.assertRaises(TimeoutError):
                            pool.invoke(
                                Mock(base_url=p.base_url, invoke_sync=Mock(side_effect=TimeoutError())),
                                None,
                                {},
                            )
                    return {
                        "status": "ok",
                        "summary": "原始发送证据",
                        "data": {"status": "sent", "sent": [{"batch_id": "B"}]},
                    }

                callback = Mock(side_effect=tool)
                agent.registry.register(SEND, "查发送", {}, callback)
                response = agent.run(
                    dict(cross_id="1700035", date="2026-11-25", time="08:00", request_text="核查记录")
                )
                callback.assert_called_once()
                backup.invoke_sync.assert_not_called()
                self.assertEqual(response["summary"], "原始发送证据")
                self.assertEqual(response["data"]["sent"], [{"batch_id": "B"}])
                summary = next(
                    s for s in response["meta"]["trace"]["steps"] if s["name"] == "model.summary"
                )
                usage = response["meta"]["trace"]["model_usage"]
                expected = 1 if during_tool else 2
                self.assertEqual((usage["calls"], usage["network_attempts"]), (expected, expected))
                self.assertEqual(usage["skipped"], int(during_tool))
                self.assertEqual(usage["missing_usage"], expected)
                self.assertIsNone(usage["total_tokens"])
                self.assertEqual(summary["network_attempted"], not during_tool)
                self.assertEqual(summary["degradation"], "use_tool_result")
                self.assertEqual(response["meta"]["summary_source"], "tool")

    def test_same_endpoint_backup_can_handle_format_error_without_repeating_transport_failures(self):
        args = dict(cross_id="1700035", date="2026-11-25", time="08:00", request_text="核查记录")
        with TemporaryDirectory() as tmp, patch.dict("os.environ", {"AITC_DIAGNOSTIC_LOG_DIR": tmp}):
            for first, expected_attempts in (("timeout", 1), ("invalid", 2)):
                with self.subTest(first=first):
                    primary = ScriptedProvider([first], "primary-model")
                    backup = ScriptedProvider([SEND, "summary"], "backup-model")
                    primary.base_url = backup.base_url = "http://same.invalid/v1"
                    pool = EndpointBreakers(3, 20, lambda: self.now)
                    result = OpsAgent(ModelGateway(primary), ModelGateway(backup), breakers=pool, planning=False).run(
                        args
                    )
                    calls = [e for e in result["meta"]["trace"]["steps"] if e["name"] == "model.select"]
                    self.assertEqual(len(calls), expected_attempts)
                    self.assertEqual(
                        calls[0]["degradation"], "clarify" if first == "timeout" else "try_backup"
                    )
                    self.assertEqual(calls[0]["failures"], int(first == "timeout"))
