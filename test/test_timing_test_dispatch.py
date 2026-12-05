import json
import logging
import socket
import tempfile
import threading
import unittest
from contextlib import ExitStack
from unittest.mock import MagicMock, Mock, call
from pathlib import Path

from runtime.capture import create_capture_servers
from tools.timing_test_dispatch import DispatchRoutes, PlatformConnections, forward_lane
from tools.timing_test_feed import deliver, read_batch
from tools.timing_testbench import IntersectionFeed, LiveInput


def routes(run_port=18001, dev_port=18002):
    return {
        "run_tcp_port": run_port, "dev_tcp_port": dev_port,
        "dispatch": {"run": ["101", "102", "103"], "dev": ["201", "202", "203"]},
    }


def plan(road):
    return {"additional": {"tlLogic": {"id": road, "programID": "1", "phase": [{"duration": 35}]}}}


class TestLiveTimingRoutes(unittest.TestCase):
    def test_both_instances_receive_all_inputs_with_original_transport(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            sample = IntersectionFeed(base / "sample", "101", ["a"])
            root = base / "live"
            writer = LiveInput(root, sample)
            flow = {"jtll_ddbh": "other", "ts": 1, "ycsb_xsfx": 1, "extra": "retain"}
            stage = {"CrossId": "999", "time": 2, "curStageLen": 30}
            radar = {"deviceNo": "test-radar", "eventType": 11}
            writer.append("tcp", json.dumps([flow, stage]))
            writer.append("http", json.dumps(radar))
            self.assertEqual(list((base / "sample").glob("capture-*.jsonl")), [])
            for lane in ("run", "dev"):
                tcp, http = [], []
                position = {"file": "", "offset": 0, "count": 0}
                deliver(read_batch(root, position), tcp.append, base / lane, position,
                        logging.getLogger(__name__), http.append)
                self.assertEqual((tcp, http), ([[flow, stage]], [radar]))
                self.assertEqual(read_batch(root, position), [])

    def test_only_the_assigned_version_can_send_a_final_frame(self):
        assignment = DispatchRoutes(routes())
        for lane, roads in (("run", ["101", "102", "103"]), ("dev", ["201", "202", "203"])):
            for road in roads:
                self.assertTrue(assignment.permits(lane, plan(road)))
                self.assertFalse(assignment.permits("dev" if lane == "run" else "run", plan(road)))
            for frame in (None, {}, {"additional": None}, plan("999")):
                self.assertFalse(assignment.permits(lane, frame))
        conf = routes()
        conf["dispatch"]["dev"].append("101")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            DispatchRoutes(conf)

    def test_mixed_input_survives_partial_lines_and_spool_prunes_only_after_both_readers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "live"
            root.mkdir()
            past = root / "capture-2000-01-01.jsonl"
            past.write_text("{}\n")
            future = root / "capture-9999-01-01.jsonl"
            future.write_bytes(b'{"payload":')
            writer = LiveInput(root, IntersectionFeed(Path(tmp) / "sample", "101", ["a"]))
            pos = {"file": "", "offset": 0, "count": 0}
            with self.assertLogs(level="WARNING"):
                writer.append("tcp", json.dumps([{}, None, {"second": 2}]))
            rows = read_batch(root, {**pos, "file": future.name})
            self.assertIsNone(rows[0][2])
            self.assertEqual(rows[1][2], [{}, {"second": 2}])
            self.assertEqual(len(list(root.glob("capture-*.jsonl"))), 2)
            for lane in ("run", "dev"):
                checkpoint = root / "positions" / lane / "cursor.json"
                checkpoint.parent.mkdir(parents=True)
                checkpoint.write_text(json.dumps({**pos, "file": future.name}))
                writer.prune_consumed()
                self.assertEqual(past.exists(), lane == "run")
            self.assertTrue(future.is_file())

    def test_invalid_ports_and_empty_assignments_fail_at_startup(self):
        for port in (0, 65536, "invalid", 18002, True, 18001.5):
            with self.subTest(port=port), self.assertRaises(ValueError):
                DispatchRoutes(routes(run_port=port))
        self.assertEqual(DispatchRoutes(routes(run_port="18001")).ports["run"], 18001)
        config = routes()
        config["dispatch"]["dev"] = []
        with self.assertRaises(ValueError):
            DispatchRoutes(config)

    def test_both_lanes_return_original_frames_on_the_platform_input_connection(self):
        received_input = threading.Event()
        writer = Mock()
        writer.append.side_effect = lambda *_: received_input.set()
        platform = PlatformConnections()
        tcp, http = create_capture_servers(writer, "127.0.0.1", 0, 0, tcp_session=platform.connected)
        intake = threading.Thread(target=tcp.serve_forever, daemon=True)
        intake.start()
        workers = []
        try:
            with ExitStack() as stack:
                sources = {}
                for lane in ("run", "dev"):
                    listener = stack.enter_context(socket.socket())
                    listener.bind(("127.0.0.1", 0))
                    listener.listen()
                    listener.settimeout(3)
                    sources[lane] = listener
                assignment = DispatchRoutes(routes(sources["run"].getsockname()[1], sources["dev"].getsockname()[1]))
                gateway = stack.enter_context(socket.create_connection(tcp.server_address, timeout=3))
                gateway.sendall(b'{"CrossId":"101","curStageLen":35}\n')
                self.assertTrue(received_input.wait(3))
                writer.append.assert_called_once_with("tcp", b'{"CrossId":"101","curStageLen":35}')

                expected = []
                for lane, allowed, other in (("run", "101", "201"), ("dev", "201", "101")):
                    worker = threading.Thread(target=forward_lane, args=(assignment, lane, tcp.stopping, platform),
                                              daemon=True)
                    worker.start()
                    workers.append(worker)
                    conn = stack.enter_context(sources[lane].accept()[0])
                    allowed_line = b" " + json.dumps(plan(allowed)).encode() + b"\r\n"
                    expected.append(allowed_line)
                    for road in ("999", other):
                        conn.sendall(json.dumps(plan(road)).encode() + b"\n")
                    conn.sendall(allowed_line)
                    # 缺少换行的末帧不能与另一份方案拼接。
                    conn.sendall(json.dumps(plan(allowed)).encode())
                    conn.shutdown(socket.SHUT_WR)

                stream = stack.enter_context(gateway.makefile("rb"))
                self.assertCountEqual([stream.readline(), stream.readline()], expected)
                gateway.settimeout(0.15)
                with self.assertRaises(socket.timeout):
                    stream.read(1)
        finally:
            tcp.stopping.set()
            tcp.shutdown()
            tcp.server_close()
            http.server_close()
            intake.join(3)
            for worker in workers:
                worker.join(3)
                self.assertFalse(worker.is_alive())

    def test_backpressure_preserves_connection_and_partial_write_retires_only_that_peer(self):
        platform = PlatformConnections()

        def socket_with_writer():
            client = MagicMock(spec=socket.socket)
            writer = client.dup.return_value.__enter__.return_value
            writer.send.side_effect = len
            return client, writer

        slow, slow_writer = socket_with_writer()
        healthy, healthy_writer = socket_with_writer()
        reconnected, reconnected_writer = socket_with_writer()
        slow_writer.send.side_effect = [BlockingIOError(), len(b"next\n"), 2, BlockingIOError()]
        healthy_writer.send.side_effect = [2, len(b"rst\n"), len(b"next\n"), len(b"partial\n"), len(b"new\n")]
        self.assertEqual(platform.broadcast(b"old\n"), 0)
        with platform.connected(slow), platform.connected(healthy):
            with self.assertLogs("aitc.test.dispatch", level="WARNING"):
                self.assertEqual(platform.broadcast(b"first\n"), 1)
            self.assertEqual(platform.broadcast(b"next\n"), 2)
            with self.assertLogs("aitc.test.dispatch", level="WARNING"):
                self.assertEqual(platform.broadcast(b"partial\n"), 1)
            with platform.connected(reconnected):
                self.assertEqual(platform.broadcast(b"new\n"), 2)
        slow_writer.setblocking.assert_called_once_with(False)
        slow_writer.shutdown.assert_called_once_with(socket.SHUT_RDWR)
        self.assertEqual(slow_writer.send.call_args_list,
                         [call(b"first\n"), call(b"next\n"), call(b"partial\n"), call(b"rtial\n")])
        self.assertEqual(healthy_writer.send.call_args_list,
                         [call(b"first\n"), call(b"rst\n"), call(b"next\n"), call(b"partial\n"), call(b"new\n")])
        reconnected_writer.send.assert_called_once_with(b"new\n")
        self.assertEqual(platform.broadcast(b"later\n"), 0)
