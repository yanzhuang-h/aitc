"""按测试实例的路口名单，将通过原有校验的最终报文发给配置的 HTTP 地址。"""
from __future__ import annotations

import http.client
import json
import logging
import socket
from urllib.parse import urlsplit


LOG = logging.getLogger("aitc.test.dispatch")
LANES = ("run", "dev")


class DispatchRoutes:
    def __init__(self, config):
        self.url = urlsplit(config["dispatch"]["url"])
        if self.url.scheme not in ("http", "https") or not self.url.hostname or self.url.fragment:
            raise ValueError("invalid timing plan URL")
        if self.url.port == 0:
            raise ValueError("invalid timing plan port")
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

    def post(self, body):
        url = self.url
        client = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        conn = client(url.hostname, url.port, timeout=4)
        try:
            path = url.path or "/"
            if url.query:
                path += "?" + url.query
            conn.request("POST", path, body=body, headers={"Content-Type": "application/json"})
            response = conn.getresponse()
            receipt = response.read(65536)
            try:
                obj = json.loads(receipt)
            except (ValueError, UnicodeError):
                obj = None
            fields = obj if isinstance(obj, dict) else {}
            code = fields.get("error_no", fields.get("code"))
            if not 200 <= response.status < 300 or fields.get("success") is False:
                outcome = "rejected"
            elif "error_no" in fields:
                outcome = "accepted" if str(code) == "0" else "rejected"
            elif "code" in fields:
                outcome = "accepted" if str(code) in ("0", "200") else "rejected"
            elif fields.get("success") is True:
                outcome = "accepted"
            else:
                outcome = "http_only"
            request = str(fields.get("request_id", ""))[:80]
            detail = fields.get("error_msg", fields.get("msg", fields.get("message", "")))
            reason = " ".join(str(detail).split())[:160] if outcome == "rejected" else ""
            return outcome, response.status, code, request, reason
        finally:
            conn.close()


def forward_lane(routes, lane, stop):
    """跟随生产广播周期订阅，每一帧都经过对应实例的时段校验。"""
    while not stop.is_set():
        try:
            with socket.create_connection(("127.0.0.1", routes.ports[lane]), timeout=3) as sock:
                sock.settimeout(None)
                with sock.makefile("rb") as stream:
                    for line in stream:
                        if stop.is_set():
                            return
                        try:
                            frame = json.loads(line)
                        except (ValueError, UnicodeError):
                            continue
                        if not routes.permits(lane, frame):
                            continue
                        road = frame["additional"]["tlLogic"]["id"]
                        try:
                            outcome, status, code, request, reason = routes.post(line.rstrip(b"\r\n"))
                        except (OSError, http.client.HTTPException) as exc:
                            # 超时可能发生在对方已接收之后。等待下一轮有效广播，避免补发旧配时。
                            LOG.warning("plan_delivery lane=%s road=%s result=unknown error=%s",
                                        lane, road, type(exc).__name__)
                        else:
                            LOG.info("plan_delivery lane=%s road=%s result=%s http=%s code=%s request=%s detail=%s",
                                     lane, road, outcome, status, code, request, reason)
        except OSError as exc:
            LOG.warning("plan subscription lane=%s error=%s", lane, type(exc).__name__)
        stop.wait(2)
