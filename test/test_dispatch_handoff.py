"""逐口逐连接的广播换批反例。内存写出不代表平台收到。"""
import json
import logging
import unittest
from unittest.mock import Mock, patch

from datahub.result_sender import ResultSender
from datahub.result_warehouse import ResultWarehouse
from runtime.tcp_server import TcpRuntimeServer


def frame(road, seconds):
    return {"additional": {"tlLogic": {"id": road, "programID": "1", "phase": [{"duration": seconds}]}}}


def plan(row):
    return row["additional"]["tlLogic"]


class Connection:
    closed = False

    def __init__(self):
        self.writes = []

    def sendall(self, data):
        row = plan(json.loads(data))
        self.writes.append((row["id"], row["phase"][0]["duration"]))

    def close(self):
        self.closed = True


class BroadcastTests(unittest.TestCase):
    def setUp(self):
        self.store = ResultWarehouse()
        self.a, self.b = Connection(), Connection()
        self.writer = Mock()
        self.log = logging.getLogger("test.broadcast")
        self.sender = ResultSender(self.writer, self.log, select_frame=self.select, frame_allowed=self.allowed)
        self.server = TcpRuntimeServer(host="", port=0, buffer_size=1, ingestor=None, result_warehouse=self.store,
                                       result_sender=self.sender, send_interval=1)
        self.server._clients = [self.a, self.b]
        self.server._connection_ids = {self.a: "one", self.b: "two"}
        self.publish("A", 30)
        self.before = lambda road, batch: None

    def publish(self, batch, seconds, *, permits=True):
        self.store.replace([frame("1300001", 24), frame("1700125", seconds), frame("1700035", seconds)],
                           batch_id=batch, flow_permissions={
                               r: {"mode": "observed_flow", "checked_greens": [seconds], "valid_until": None}
                               for r in ("1700125", "1700035")} if permits else {})

    def select(self, row, batch):
        self.before(plan(row)["id"], batch)
        return row if self.allowed(row, batch) else None

    def allowed(self, row, batch):
        road = plan(row)["id"]
        if road == "1300001":
            return True
        permit = self.store.flow_permission(road, batch)
        return bool(permit and permit["checked_greens"] == [plan(row)["phase"][0]["duration"]])

    def test_switch_before_first_or_second_connection(self):
        for first in (True, False):
            with self.subTest(guard="first" if first else "second"):
                self.publish("A", 30)
                self.a.writes.clear()
                self.b.writes.clear()
                self.writer.reset_mock()

                def rotate(road, batch):
                    if road == "1700125" and (first or len(self.a.writes) == 3):
                        self.before = lambda *_: None
                        self.publish("B", 52)

                self.before = rotate
                self.server.broadcast_once()
                expected = [("1300001", 24), ("1700125", 52), ("1700035", 52)]
                self.assertEqual(self.b.writes, expected)
                self.assertEqual(self.a.writes, expected if first else [
                    ("1300001", 24), ("1700125", 30), ("1700035", 30)])
                records = [c.args[0] for c in self.writer.write_send_result.call_args_list]
                self.assertEqual(len(records), 6)
                self.assertEqual(len({r["AITC_BROADCAST_ID"] for r in records}), 1)
                for row in records:
                    value = plan(row)["phase"][0]["duration"]
                    self.assertEqual(row["AITC_DECISION_BATCH_ID"], "B" if value == 52 else "A")
                    self.assertNotIn("AITC_TIMING_SOURCE", row)

    def test_same_batch_revocation_does_not_retry(self):
        self.before = lambda *_: self.store.withdraw_platform({"1700125", "1700035"})
        self.server.broadcast_once()
        self.assertEqual(self.a.writes, [("1300001", 24)])
        self.assertEqual(self.b.writes, self.a.writes)
        self.assertEqual(self.writer.write_send_result.call_count, 2)

    def test_second_switch_exhausts_one_shared_refresh(self):
        calls = []

        def rotate(road, batch):
            if road == "1700125":
                calls.append(batch)
                self.publish({"A": "B", "B": "C"}[batch], 41)

        self.before = rotate
        with self.assertLogs(self.log, level="INFO") as events:
            self.server.broadcast_once()
        self.assertEqual(calls, ["A", "B"])
        self.assertEqual(self.a.writes, [("1300001", 24)])
        self.assertEqual(self.b.writes, self.a.writes)
        self.assertEqual(sum("reason=refresh_limit" in e for e in events.output), 4)
        self.before = lambda *_: None
        self.server.broadcast_once()
        self.assertEqual(self.b.writes[-2:], [("1700125", 41), ("1700035", 41)])

    def test_ambiguous_missing_revoked_and_expired_fail_closed(self):
        def rotate(road, batch):
            if road != "1700125":
                return
            self.before = lambda *_: None
            if mode == "withdrawn":
                self.store.withdraw_platform({"1700125", "1700035"})
            self.publish("A" if mode == "ambiguous_generation" else "B", 60,
                         permits=mode != "replacement_unavailable")
            if mode == "expired":
                for r in ("1700125", "1700035"):
                    self.store.flow_permission(r, "B")["valid_until"] = 1

        self.sender.frame_allowed = lambda row, batch: batch != "B"
        for mode in ("withdrawn", "ambiguous_generation", "replacement_unavailable", "expired"):
            with self.subTest(guard=mode):
                self.publish("A", 31)
                self.before = rotate
                self.a.writes.clear()
                self.b.writes.clear()
                with self.assertLogs(self.log, level="INFO") as events:
                    self.server.broadcast_once()
                self.assertEqual(self.a.writes, [("1300001", 24)])
                self.assertEqual(self.b.writes, self.a.writes)
                self.assertTrue(any("reason=" + mode in e for e in events.output))

    def test_new_period_rejected_and_after_final_check_rotation(self):
        checks = []

        def at_write(row, batch):
            road = plan(row)["id"]
            checks.append((batch, road))
            if road == "1700125" and batch == "A":
                self.publish("B", 45)
            return road != "1700035"

        self.sender.frame_allowed = at_write
        with self.assertLogs(self.log, level="INFO") as events:
            self.server.broadcast_once()
        self.assertEqual(self.a.writes, [("1300001", 24), ("1700125", 45)])
        self.assertEqual(self.b.writes, self.a.writes)
        self.assertEqual(checks.count(("B", "1700125")), 2)
        self.assertEqual(checks.count(("B", "1700035")), 2)
        lines = [e for e in events.output if "reason=batch_replaced" in e]
        self.assertEqual(len(lines), 2)
        for label in ("boot_id=", "batch_id=A", "broadcast_id=", "current_batch_id=B",
                      "connection_id=one", "cross_id=1700125", "at_ms=", "status=socket_sent"):
            self.assertIn(label, lines[0])

    def test_slow_write_does_not_lock_or_splice_partial_frame(self):
        import threading
        attempts = []
        initial = self.a.sendall

        def slow(data):
            attempts.append(data)
            if len(attempts) == 1:
                initial(data)
                return
            commit = threading.Thread(target=self.publish, args=("B", 55), daemon=True)
            commit.start()
            commit.join(2)
            self.assertFalse(commit.is_alive())
            raise BrokenPipeError("partial")

        self.a.sendall = slow
        with self.assertLogs(self.log, level="INFO") as events:
            self.server.broadcast_once()
        self.assertEqual(len(attempts), 2)
        self.assertTrue(self.a.closed)
        self.assertEqual(self.server._clients, [self.b])
        self.assertEqual(self.b.writes, [("1300001", 24), ("1700125", 55), ("1700035", 55)])
        self.assertEqual(self.writer.write_send_result.call_count, 4)
        self.assertTrue(any("unknown_partial_write" in line for line in events.output))

    def test_fresh_duplicate_or_unknown_batch_never_uses_old_approval(self):
        for kind in ("duplicate", "unknown"):
            with self.subTest(guard=kind):
                def change(road, batch):
                    if road == "1700125":
                        self.before = lambda *_: None
                        self.store.replace([frame(road, 44)] * (2 if kind == "duplicate" else 1),
                                           batch_id="B" if kind == "duplicate" else None,
                                           flow_permissions={road: {"mode": "observed_flow", "checked_greens": [44]}})

                self.publish("A", 30)
                self.before = change
                self.a.writes.clear()
                self.b.writes.clear()
                self.server.broadcast_once()
                self.assertEqual(self.a.writes, [("1300001", 24)])
                self.assertEqual(self.b.writes, self.a.writes)

    def test_deadline_crossed_after_guard_requires_live_selected_frame(self):
        # 序列化后复核仍通过，等到仓内最后一次检查恰好到期。另一口已选有效同批基准。
        for r in ("1700125", "1700035"):
            permit = self.store.flow_permission(r, "A")
            permit.update(mode="phase_service", valid_until=11, baseline_valid_until=20, baseline_greens=[43])
        self.sender.select_frame = lambda row, batch: (
            frame("1700035", 43) if plan(row)["id"] == "1700035" else row
        )
        with patch("datahub.result_warehouse.time") as clock:
            clock.time.return_value = 10

            def final(row, batch):
                if plan(row)["id"] == "1700125":
                    clock.time.return_value = 11
                return True

            self.sender.frame_allowed = final
            with self.assertLogs(self.log, level="INFO") as events:
                self.server.broadcast_once()
            self.assertEqual(self.a.writes, [("1300001", 24), ("1700035", 43)])
            self.assertEqual(self.b.writes, self.a.writes)
            self.assertEqual(sum("reason=expired" in e for e in events.output), 2)
            self.assertEqual(self.writer.write_send_result.call_args.args[0]["AITC_TIMING_SOURCE"],
                             "phase_service_expired_baseline")
            self.sender.frame_allowed = lambda *_: True
            clock.time.return_value = 20
            self.server.broadcast_once()
            self.assertEqual(self.a.writes[2:], [("1300001", 24)])
            self.assertEqual(self.b.writes, self.a.writes)
