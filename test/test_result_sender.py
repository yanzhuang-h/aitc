"""结果发送器测试：验证帧分隔与断连处理。"""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch
from datetime import datetime

from datahub.result_sender import ResultSender
from phase_check import PeriodDispatchGuard


class _FakeSocket:
    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.closed = False

    def sendall(self, data: bytes) -> None:
        if self.closed:
            raise OSError("socket closed")
        self.sent.append(data)


class _BrokenSocket(_FakeSocket):
    def sendall(self, data: bytes) -> None:
        raise BrokenPipeError("broken")


class _Writer:
    def __init__(self) -> None:
        self.records: list[dict] = []

    def write_send_result(self, result: dict) -> None:
        self.records.append(result)


class ResultSenderTest(unittest.TestCase):
    def test_send_batch_uses_newline_frame(self) -> None:
        sock = _FakeSocket()
        writer = _Writer()
        sender = ResultSender(writer=writer)
        results = [{"cross_id": "1300068", "action": [1, 2]}, {"cross_id": "1300069", "action": [3, 4]}]

        disconnected = sender.send_batch([sock], results)

        self.assertEqual(disconnected, [])
        joined = b"".join(sock.sent)
        self.assertTrue(joined.endswith(b"\n"))
        lines = [line for line in joined.split(b"\n") if line]
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[0]), results[0])
        self.assertEqual(json.loads(lines[1]), results[1])
        # 每条结果都记录了发送日志
        self.assertEqual(writer.records, results)

    def test_slow_broadcast_rechecks_each_client_and_holds_expired_frame(self):
        hour = datetime.fromisoformat("2026-11-27T07:00:00+08:00").timestamp()
        clock = [hour - 1]
        class SlowSocket(_FakeSocket):
            def sendall(self, data):
                super().sendall(data)
                clock[0] = hour

        config = {"1700035": {"1": {"phase": ["LR", "U"], "min_pass_time": [20, 35],
                  "max_pass_time": [100, 100], "controller_periods": {"workday": [
                      {"start": "07:00", "end": "09:00", "min_phase_times": [45, 35]}]}}}}
        frame = {"additional": {"tlLogic": {"id": "1700035", "programID": 1,
                 "phase": [{"duration": 20}, {"duration": 42}]}}}
        first, second = SlowSocket(), _FakeSocket()
        writer = _Writer()
        sender = ResultSender(writer=writer, frame_allowed=PeriodDispatchGuard().allows)
        with patch("phase_check._load_road_info_config", return_value=config), \
                patch("phase_check.get_intersection_result_config", return_value={}), \
                patch("phase_check.time.time", side_effect=lambda: clock[0]):
            sender.send_batch([first, second], [frame], batch_id="original")
            self.assertEqual((len(first.sent), len(second.sent), len(writer.records)), (1, 0, 1))
            clock[0] = hour + 7200
            sender.send_batch([second], [frame], batch_id="original")
            sender.send_batch([second], [frame], batch_id="fresh")
            self.assertEqual([r["AITC_DECISION_BATCH_ID"] for r in writer.records], ["original", "fresh"])

    def test_send_batch_marks_disconnected_client(self) -> None:
        sock = _BrokenSocket()
        sender = ResultSender(writer=_Writer())
        with self.assertLogs("datahub.result_sender", level="WARNING") as logs:
            disconnected = sender.send_batch([sock], [{"cross_id": "1300068"}])
        self.assertIn("cross_id=1300068 status=unknown_partial_write", logs.output[0])
        self.assertEqual(disconnected, [sock])

    def test_audit_failure_handles_missing_logic_once_per_batch(self):
        sock = _FakeSocket()
        writer = _Writer()
        frames = [{"cross_id": "A", "additional": {"tlLogic": None}}, {"additional": None}]
        with patch.object(writer, "write_send_result", side_effect=OSError(28, "full")):
            with self.assertLogs("datahub.result_sender", level="ERROR") as logs:
                self.assertEqual(ResultSender(writer).send_batch([sock], frames), [])
        self.assertEqual(len(logs.output), 1)
        self.assertIn("missing_records=2 first_cross_id=A", logs.output[0])
        self.assertEqual([json.loads(line) for line in sock.sent], frames)

    def test_guard_io_error_skips_only_unverified_frame(self):
        sock = _FakeSocket()
        writer = _Writer()
        frames = [{"cross_id": "A"}, {"cross_id": "B"}]
        with patch("phase_check.PeriodDispatchGuard.allows", side_effect=[OSError("read"), True]) as guard:
            sender = ResultSender(writer=writer, frame_allowed=guard)
            with self.assertLogs("datahub.result_sender", level="ERROR"):
                self.assertEqual(sender.send_batch([sock], frames), [])
        self.assertEqual([json.loads(line) for line in sock.sent], [frames[1]])
        self.assertEqual(writer.records, [frames[1]])

    def test_send_batch_without_writer(self) -> None:
        sock = _FakeSocket()
        sender = ResultSender(writer=None)
        disconnected = sender.send_batch([sock], [{"cross_id": "1300068"}])
        self.assertEqual(disconnected, [])
        self.assertTrue(b"\n" in b"".join(sock.sent))


if __name__ == "__main__":
    unittest.main()
