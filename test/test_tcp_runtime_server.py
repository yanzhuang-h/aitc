import json
import socket
import threading
import unittest
from unittest.mock import Mock, patch

from datahub import ResultSender

from runtime import TcpRuntimeServer


class _Ingestor:
    def __init__(self):
        self.payloads = []

    def ingest_tcp(self, payload):
        self.payloads.append(payload)


class _Warehouse:
    def snapshot_with_batch(self):
        return [{"id": "100"}], "batch"


class _Sender:
    def __init__(self):
        self.calls = []

    def send_batch(self, clients, results, *, batch_id=None):
        self.calls.append((clients, results, batch_id))
        return []


class _Socket:
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.closed = False

    def recv(self, _size):
        return self.chunks.pop(0)

    def close(self):
        self.closed = True


class TcpRuntimeServerTest(unittest.TestCase):
    def _build_server(self, ingestor=None, sender=None):
        return TcpRuntimeServer(
            host="127.0.0.1",
            port=65432,
            buffer_size=1024,
            ingestor=ingestor or _Ingestor(),
            result_warehouse=_Warehouse(),
            result_sender=sender or _Sender(),
            send_interval=1,
        )

    def test_handle_client_parses_newline_delimited_json(self):
        ingestor = _Ingestor()
        server = self._build_server(ingestor=ingestor)
        client_socket = _Socket([
            (json.dumps({"id": 1}) + "\n").encode("utf-8"),
            b"",
        ])

        server.handle_client(client_socket, ("127.0.0.1", 1))

        self.assertEqual(ingestor.payloads, [{"id": 1}])
        self.assertTrue(client_socket.closed)

    def test_malformed_frame_reports_position_without_recording_payload(self):
        server = self._build_server()
        server.logger = Mock()
        server.handle_client(_Socket([b'{"plate":"fixture-private",}\n{"id":1}\n', b""]), ("127.0.0.1", 1))
        self.assertEqual(server.ingestor.payloads, [{"id": 1}])
        server.logger.error.assert_called_once()
        fmt, *args = server.logger.error.call_args.args
        message = fmt % tuple(args)
        self.assertNotIn("fixture-private", message)
        self.assertIn("column 28", message)

    def test_handle_client_tolerates_split_multibyte_char(self):
        """多字节字符被 TCP 切分到两段数据时，不应断连且解析结果正确。"""
        ingestor = _Ingestor()
        server = self._build_server(ingestor=ingestor)
        payload = (json.dumps({"路口": "测试"}, ensure_ascii=False) + "\n").encode("utf-8")
        split_at = len('{"'.encode("utf-8")) + 1   # 切在"路"的中间字节
        client_socket = _Socket([payload[:split_at], payload[split_at:]])

        server.handle_client(client_socket, ("127.0.0.1", 1))

        self.assertEqual(ingestor.payloads, [{"路口": "测试"}])
        self.assertTrue(client_socket.closed)

    def test_audit_disk_failure_keeps_live_subscription_and_subsequent_frames(self):
        writer = Mock()
        writer.write_send_result.side_effect = [OSError(28, "disk full"), None, None]
        server = self._build_server(sender=ResultSender(writer=writer))
        frames = [{"additional": {"tlLogic": {"id": "1700125"}}}, {"id": "1700344"}]
        server.result_warehouse.snapshot_with_batch = Mock(side_effect=[
            (frames, "batch-1"), ([frames[1]], "batch-2"),
        ])
        tx, rx = socket.socketpair()
        with tx, rx, rx.makefile("rb") as stream:
            rx.settimeout(1)
            server._clients.append(tx)
            with self.assertLogs("datahub.result_sender", level="WARNING") as logs:
                server.broadcast_once()
                self.assertEqual(server._clients, [tx])
                server.broadcast_once()
            self.assertEqual([json.loads(stream.readline()) for _ in range(3)], frames + frames[1:])
            self.assertEqual(writer.write_send_result.call_count, 3)
            self.assertEqual(len(logs.output), 1)
            for value in ("batch-1", "1700125", "28"):
                self.assertIn(value, logs.output[0])

    def test_real_disconnect_only_removes_broken_client_and_never_logs_failed_send(self):
        writer = Mock()
        server = self._build_server(sender=ResultSender(writer=writer))
        broken, peer = socket.socketpair()
        live, rx = socket.socketpair()
        with broken, peer, live, rx, rx.makefile("rb") as stream:
            peer.close()
            rx.settimeout(1)
            server._clients.extend([broken, live])
            server.broadcast_once()
            self.assertEqual(server._clients, [live])
            self.assertEqual(json.loads(stream.readline()), {"id": "100"})
            writer.write_send_result.assert_called_once_with({"id": "100", "AITC_DECISION_BATCH_ID": "batch"})

    def test_socket_identity_survives_broadcasts_but_not_reconnect(self):
        writer = Mock()
        server = self._build_server(sender=ResultSender(writer=writer))
        # 第一次两个订阅者，第二次重连。阻塞 recv 前能确定订阅已登记。
        clock = Mock(return_value=0)
        class Subscriber(_Socket):
            def __init__(self):
                self.ready, self.closed_by_test = threading.Event(), threading.Event()
                self.sent = []
            def recv(self, size):
                self.ready.set()
                self.closed_by_test.wait(3)
                return b""
            def sendall(self, data):
                self.sent.append(json.loads(data))
                clock.return_value += 1_000_000

        for n in (2, 1):
            clients = [Subscriber() for _ in range(n)]
            threads = [threading.Thread(target=server.handle_client, args=(c, ("127.0.0.1", 100)))
                       for c in clients]
            for t in threads:
                t.start()
            try:
                for c in clients:
                    self.assertTrue(c.ready.wait(1))
                with patch("datahub.result_sender.time.time_ns", clock):
                    for _ in range(n):
                        server.broadcast_once()
                for c in clients:
                    self.assertEqual(c.sent, [{"id": "100"}] * n)
            finally:
                for c in clients:
                    c.closed_by_test.set()
                for t in threads:
                    t.join(2)
            self.assertFalse(server._connection_ids)
        rows = [call.args[0] for call in writer.write_send_result.call_args_list]
        self.assertEqual(len(rows), 5)
        ids = [r["AITC_CONNECTION_ID"] for r in rows]
        self.assertEqual(len(set(ids)), 3)
        self.assertEqual(ids[:2], ids[2:4])
        self.assertEqual(rows[0]["AITC_BROADCAST_ID"], rows[1]["AITC_BROADCAST_ID"])
        self.assertEqual(len({r["AITC_BROADCAST_ID"] for r in rows}), 3)
        self.assertEqual([r["AITC_SOCKET_SENT_AT_MS"] for r in rows], [1, 2, 3, 4, 5])

    def test_broadcast_once_uses_result_sender(self):
        sender = _Sender()
        server = self._build_server(sender=sender)
        client_socket = _Socket([])
        server._clients.append(client_socket)

        server.broadcast_once()

        self.assertEqual(sender.calls, [([client_socket], [{"id": "100"}], "batch")])


if __name__ == "__main__":
    unittest.main()
