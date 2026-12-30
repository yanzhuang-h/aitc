"""TCP 数据接收与结果广播服务。"""

from __future__ import annotations

import json
import socket
import threading
import time
from typing import Any
from uuid import uuid4

from infra.logging import LoggingMixin


class TcpRuntimeServer(LoggingMixin):
    """管理 TCP 客户端连接、运行数据接入和结果广播。

    同一连接既上报数据、又接收结果：连接一建立就加入 ``_clients`` 名单，
    广播线程按名单全量推送最新结果快照。
    """

    def __init__(
        self,
        *,
        host: str,
        port: int,
        buffer_size: int,
        ingestor: Any,
        result_warehouse: Any,
        result_sender: Any,
        send_interval: float,
        logger: Any | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.buffer_size = buffer_size
        self.ingestor = ingestor
        self.result_warehouse = result_warehouse
        self.result_sender = result_sender
        self.send_interval = send_interval
        self.logger = logger
        self._clients: list[socket.socket] = []
        self._connection_ids: dict[socket.socket, str] = {}
        self._clients_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._server_socket: socket.socket | None = None

    def serve_forever(self) -> None:
        """阻塞监听 TCP 连接，直到调用 stop。"""
        stop_event = self._stop_event
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server_socket:
            server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # 重启后端口可立即复用
            server_socket.bind((self.host, self.port))
            server_socket.listen()
            server_socket.settimeout(1.0)  # 让 accept 每秒醒来一次，以便检查停止事件
            if stop_event.is_set():
                return
            self._server_socket = server_socket
            self._info("Main server started on %s:%s", self.host, self.port)

            while not stop_event.is_set():
                try:
                    client_socket, address = server_socket.accept()
                except socket.timeout:
                    continue
                except OSError:
                    if not stop_event.is_set():
                        self._error("TCP server accept failed", exc_info=True)
                    break

                self._info("New connection from %s", address)
                # ponytail: 每连接一个线程、无上限；当前客户端为少量局域网信控平台，
                # 若接入海量终端，需改为线程池 + accept 限流。
                threading.Thread(
                    target=self.handle_client,
                    args=(client_socket, address, stop_event),
                    daemon=True,
                ).start()
        if self._server_socket is server_socket:
            self._server_socket = None

    def start_broadcast_thread(self) -> threading.Thread:
        """启动独立的结果广播线程。"""
        # 应用先启动广播再监听。新一轮使用新事件，避免唤醒上轮仍在退出的线程。
        if self._stop_event.is_set():
            self._stop_event = threading.Event()
        thread = threading.Thread(target=self.broadcast_forever, args=(self._stop_event,), daemon=True)
        thread.start()
        return thread

    def broadcast_forever(self, stop_event=None) -> None:
        stop_event = stop_event or self._stop_event
        while not stop_event.is_set():
            self.broadcast_once()
            stop_event.wait(self.send_interval)

    def broadcast_once(self) -> None:
        """发送当前结果快照，并移除已断开的客户端。"""
        with self._clients_lock:
            clients = list(self._clients)   # 加锁快照名单，发送期间名单变化不影响本轮
            connection_ids = dict(self._connection_ids)
        options = {}
        if (clients and getattr(self.result_sender, "supports_dispatch_snapshot", False) is True
                and hasattr(type(self.result_warehouse), "broadcast_snapshot")):
            dispatch = self.result_warehouse.broadcast_snapshot()
            options["dispatch"] = dispatch
            results, batch_id = dispatch.results, dispatch.batch_id
        else:
            results, batch_id = self.result_warehouse.snapshot_with_batch()
        if not results:
            return

        # ponytail: 逐个阻塞发送，单个慢客户端会拖住整轮广播；
        # 当前客户端为少量局域网信控平台，暂不设发送超时。
        # 旧发送器不支持连接元数据。不能在 TypeError 后重试，否则可能重复写入。
        if getattr(self.result_sender, "supports_connection_ids", False) is True:
            options["connection_ids"] = connection_ids
        disconnected = self.result_sender.send_batch(clients, results, batch_id=batch_id, **options)
        for client_socket in disconnected:
            self._remove_client(client_socket)
            client_socket.close()
        # 发送器汇总实际sendall帧数，避免零客户端时误报“结果已发送”。

    def handle_client(self, client_socket: socket.socket, address: Any, stop_event=None) -> None:
        stop_event = stop_event or self._stop_event
        self._info("Connection from %s established.", address)
        with self._clients_lock:
            if stop_event.is_set():
                client_socket.close()
                return
            # 一建立就加入名单：这条连接既是数据源，也是结果订阅者
            self._clients.append(client_socket)
            # 连接级匿名标识，重连换号。地址和端口都不能充当接收方身份。
            self._connection_ids[client_socket] = uuid4().hex

        # 先按字节收齐再分帧：避免多字节字符被 TCP 切分导致整条连接断开
        buffer = b""
        try:
            while not stop_event.is_set():
                chunk = client_socket.recv(self.buffer_size)
                if not chunk:
                    break
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    self._ingest_line(line.decode("utf-8", errors="replace"))
        except Exception:
            self._error("Error in handle_client", exc_info=True)
        finally:
            self._remove_client(client_socket)
            client_socket.close()
            self._info("Connection from %s closed.", address)

    def stop(self) -> None:
        """停止监听并关闭所有已连接的客户端。"""
        self._stop_event.set()
        # 关闭监听 socket：打断阻塞中的 accept
        listener = self._server_socket
        if listener is not None:
            listener.close()
        with self._clients_lock:
            clients = list(self._clients)
            self._clients.clear()
            self._connection_ids.clear()
        for client_socket in clients:
            client_socket.close()

    def _ingest_line(self, line: str) -> None:
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as error:
            self._error("JSON Decode Error: line %d column %d", error.lineno, error.colno)
            return

        if isinstance(payload, (dict, list)):
            # 单条数据异常只丢弃该条，不能关闭整条 TCP 连接（否则平台重连期间整段数据丢失）。
            try:
                self.ingestor.ingest_tcp(payload)
            except Exception:
                self._error("Failed to ingest payload; connection kept", exc_info=True)
        else:
            self._warning("Unsupported data format.")

    def _remove_client(self, client_socket: socket.socket) -> None:
        with self._clients_lock:
            self._connection_ids.pop(client_socket, None)
            if client_socket in self._clients:
                self._clients.remove(client_socket)
