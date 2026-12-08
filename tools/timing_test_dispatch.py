"""按测试实例的路口名单，将通过原有校验的配时报文回送到平台的 TCP 连接。"""
from __future__ import annotations

from contextlib import contextmanager, suppress
import json
import logging
import socket
import threading


LOG = logging.getLogger("aitc.test.dispatch")
LANES = ("run", "dev")


class DispatchRoutes:
    def __init__(self, config):
        self.ports = {}
        for lane in LANES:
            port = config[f"{lane}_tcp_port"]
            if isinstance(port, str):
                port = int(port)
            if type(port) is not int or not 1 <= port <= 65535:
                raise ValueError("invalid lane TCP port")
            self.ports[lane] = port
        if len(set(self.ports.values())) != len(LANES):
            raise ValueError("each lane needs its own TCP port")
        self.owners = {}
        for lane in LANES:
            roads = config["dispatch"][lane]
            if not isinstance(roads, list):
                raise ValueError(f"expected a list of road IDs for {lane}")
            for road in roads:
                if not isinstance(road, str) or not road.isascii() or not road.isdigit():
                    raise ValueError(f"invalid road ID for {lane}")
                if road in self.owners:
                    raise ValueError(f"duplicate dispatch assignment for road {road}")
                self.owners[road] = lane
        if not self.owners:
            raise ValueError("assign at least one road for test dispatch")

    def permits(self, lane, frame):
        if not isinstance(frame, dict):
            return False
        additional = frame.get("additional")
        plan = additional.get("tlLogic") if isinstance(additional, dict) else None
        return isinstance(plan, dict) and self.owners.get(str(plan.get("id"))) == lane


def _write_frame(client, line):
    remaining = memoryview(line)
    while remaining:
        try:
            written = client.send(remaining)
        except BlockingIOError:
            if len(remaining) == len(line):
                return False
            raise ConnectionError("backpressure after a partial frame") from None
        if written == 0:
            raise ConnectionError("closed TCP connection")
        remaining = remaining[written:]
    return True


class PlatformConnections:
    """在测试机的回环入口上，按生产方式向已连接的平台回送配时。"""

    def __init__(self):
        self._clients = set()
        self._lock = threading.Lock()

    @contextmanager
    def connected(self, client):
        # 同一 TCP 连接，读端保留轮询超时，写端使用非阻塞写入。
        with client.dup() as writer:
            writer.setblocking(False)
            with self._lock:
                self._clients.add(writer)
            try:
                yield
            finally:
                with self._lock:
                    self._clients.discard(writer)

    def broadcast(self, line):
        # 两版串行写完整帧。非阻塞 send 避免一个未读的连接拖住其他连接。
        sent = 0
        with self._lock:
            for client in tuple(self._clients):
                try:
                    if _write_frame(client, line):
                        sent += 1
                    else:
                        # 本帧尚未写入，保留连接以接收下一轮实时方案。
                        LOG.warning("plan_tcp_write_skipped reason=backpressure")
                except OSError as exc:
                    # 剩下半帧或连接失效后必须重连，避免下一份 JSON 拼到残帧上。
                    LOG.warning("plan_tcp_write_failed error=%s", exc)
                    self._clients.discard(client)
                    with suppress(OSError):
                        client.shutdown(socket.SHUT_RDWR)
        return sent


def forward_lane(routes, lane, stop, platform):
    """在实例的原有广播周期内，把完整、获准的报文回送给已连接的平台。"""
    while not stop.is_set():
        try:
            with socket.create_connection(("127.0.0.1", routes.ports[lane]), timeout=3) as sock:
                sock.settimeout(None)
                with sock.makefile("rb") as stream:
                    for line in stream:
                        if stop.is_set():
                            return
                        if not line.endswith(b"\n"):
                            break
                        try:
                            frame = json.loads(line)
                        except (ValueError, UnicodeError):
                            continue
                        if not routes.permits(lane, frame):
                            continue
                        road = frame["additional"]["tlLogic"]["id"]
                        sent = platform.broadcast(line)
                        LOG.info("plan_delivery lane=%s road=%s transport=tcp result=%s clients=%d",
                                 lane, road, "socket_write" if sent else "unsent", sent)
        except OSError as exc:
            LOG.warning("plan subscription lane=%s error=%s", lane, type(exc).__name__)
        stop.wait(2)
