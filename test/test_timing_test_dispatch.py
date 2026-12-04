import json
import logging
import socket
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tools.timing_test_dispatch import DispatchRoutes, forward_lane
from tools.timing_test_feed import deliver, read_batch
from tools.timing_testbench import IntersectionFeed, LiveInput


def routes(url="http://127.0.0.1/plans", port=18001):
    return {
        "run_tcp_port": port, "dev_tcp_port": 18002 if port != 18002 else 18003,
        "dispatch": {"url": url, "run": ["101", "102", "103"], "dev": ["201", "202", "203"]},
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

    def test_tcp_to_http_preserves_the_selected_frame_and_detects_business_rejection(self):
        received = []
        posted = threading.Event()
        stop = threading.Event()

        class Sink(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                body = b'{"error_no":400,"request_id":"local"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                posted.set()

            def log_message(self, *_args):
                pass

        http = ThreadingHTTPServer(("127.0.0.1", 0), Sink)
        web = threading.Thread(target=http.serve_forever, daemon=True)
        web.start()
        try:
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen(1)
                listener.settimeout(3)
                url = f"http://127.0.0.1:{http.server_port}/v1/timing-plans"
                assignment = DispatchRoutes(routes(url, listener.getsockname()[1]))
                with self.assertLogs("aitc.test.dispatch", level="INFO") as logs:
                    worker = threading.Thread(target=forward_lane, args=(assignment, "run", stop), daemon=True)
                    worker.start()
                    with listener.accept()[0] as conn:
                        for road in ("999", "201", "101"):
                            conn.sendall(json.dumps(plan(road)).encode() + b"\n")
                        self.assertTrue(posted.wait(3))
                        stop.set()
                    worker.join(3)
                self.assertFalse(worker.is_alive())
                self.assertEqual(received, [("/v1/timing-plans", plan("101"))])
                self.assertTrue(any("result=rejected" in line and "http=200" in line for line in logs.output))
        finally:
            stop.set()
            http.shutdown()
            http.server_close()
            web.join(3)
