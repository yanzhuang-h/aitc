"""按路口监测 TCP 心跳。阶段回传单独计时，供排查部分掉线。"""
import logging
import threading
import time

from .classifier import DataKind, DataSource


class ControllerHeartbeatMonitor:
    def __init__(self, timeouts, logger=None):
        self.timeouts = dict(timeouts)
        self.logger = logger or logging.getLogger("aitc.controller_heartbeat")
        self._lock = threading.Lock()
        self._started = time.monotonic()
        self._heartbeats = {}
        self._feedback = {}
        self._reported = {}

    def record(self, event):
        road = event.intersection_id
        if road not in self.timeouts or event.source != DataSource.TCP or event.quality_issues:
            return
        with self._lock:
            if event.kind == DataKind.HEARTBEAT:
                self._heartbeats[road] = (time.monotonic(), event.received_at)
            elif event.kind in (DataKind.EXTEND, DataKind.STAGE):
                self._feedback[road] = event.received_at

    def snapshot(self):
        with self._lock:
            now = time.monotonic()
            result = {}
            for road, timeout in self.timeouts.items():
                last_tick, received_at = self._heartbeats.get(road, (self._started, None))
                if now - last_tick >= timeout:
                    status = "overdue"
                else:
                    status = "waiting" if received_at is None else "receiving"
                result[road] = {
                    "status": status, "timeout_seconds": timeout,
                    "last_heartbeat_received_at": received_at,
                    "last_stage_feedback_received_at": self._feedback.get(road),
                }
            return result

    def poll(self):
        for road, record in self.snapshot().items():
            status = record["status"]
            previous = self._reported.get(road, "waiting")
            if previous != status:
                log = self.logger.warning if status == "overdue" else self.logger.info
                log("controller_heartbeat road=%s status=%s previous=%s last_received_at=%s last_stage_at=%s",
                    road, status, previous, record["last_heartbeat_received_at"],
                    record["last_stage_feedback_received_at"])
                self._reported[road] = status

    def run(self, stop_event):
        # 仅对约定了心跳时限的路口启用。所有路口共用一次轮询。
        if not self.timeouts:
            return
        with self._lock:
            self._started = time.monotonic()
        interval = min(5.0, min(self.timeouts.values()) / 2)
        while not stop_event.is_set():
            self.poll()
            stop_event.wait(interval)
