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
        self.ports = {lane: int(config[f"{lane}_tcp_port"]) for lane in LANES}
        if any(not 1 <= port <= 65535 for port in self.ports.values()):
            raise ValueError("invalid lane TCP port")
        if len(set(self.ports.values())) != len(LANES):
            raise ValueError("each lane needs its own TCP port")
        self.owners = {}
        for lane in LANES:
            roads = config["dispatch"][lane]
            if not isinstance(roads, list) or not roads:
                raise ValueError(f"expected a list of road IDs for {lane}")
            for road in roads:
                if not isinstance(road, str) or not road.isascii() or not road.isdigit():
                    raise ValueError(f"invalid road ID for {lane}")
                if road in self.owners:
                    raise ValueError(f"duplicate dispatch assignment for road {road}")
                self.owners[road] = lane

    def permits(self, lane, frame):
        if not isinstance(frame, dict):
            return False
        additional = frame.get("additional")
        plan = additional.get("tlLogic") if isinstance(additional, dict) else None
        return isinstance(plan, dict) and self.owners.get(str(plan.get("id"))) == lane


class PlatformConnections:
    """平台在同一条 TCP 连接上发送车流、接收两版的配时。"""

    def __init__(self):
        self._clients = set()
        self._lock = threading.Lock()

    @contextmanager
    def connected(self, client):
        with self._lock:
            self._clients.add(client)
        try:
            yield
        finally:
            with self._lock:
                self._clients.discard(client)

    def broadcast(self, line):
        # 两版可能同时出方案。整行写完再放锁，保持每条连接上的 JSON 帧完整。
        sent = 0
        with self._lock:
            for client in tuple(self._clients):
                try:
                    client.sendall(line)
                except OSError as exc:
                    # 写入失败可能已经发了半帧，平台需重新连接才能接收下一条。
                    self._clients.discard(client)
                    with suppress(OSError):
                        client.shutdown(socket.SHUT_RDWR)
                    LOG.warning("plan_tcp_write_failed error=%s", type(exc).__name__)
                else:
                    sent += 1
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
                                 lane, road, "socket_sendall" if sent else "unsent", sent)
        except OSError as exc:
            LOG.warning("plan subscription lane=%s error=%s", lane, type(exc).__name__)
        stop.wait(2)
