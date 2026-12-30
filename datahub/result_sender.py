"""结果发送器。"""

from __future__ import annotations

import json
import logging
import socket
import time
from uuid import uuid4
from collections.abc import Callable, Mapping
from typing import Any

from app.run_history import boot_id
from .result_warehouse import frame_road


class ResultSender:
    """只负责把结果发给客户端并记录发送日志。"""

    supports_connection_ids = True

    def __init__(self, writer: Any | None = None, logger: Any | None = None,
                 *, frame_allowed: Callable[[dict, str | None], bool] | None = None,
                 select_frame: Callable[[dict, str | None], dict | None] | None = None) -> None:
        self.writer = writer
        self.logger = logger
        self.frame_allowed = frame_allowed
        self.dispatch_current: Callable[[str, float], bool] | None = None
        self.select_frame = select_frame

    @property
    def supports_dispatch_snapshot(self):
        return self.select_frame is not None and self.frame_allowed is not None

    def _prepare(self, row, batch):
        selected = self.select_frame(row, batch) if self.select_frame else row
        if selected is None:
            return None, "selection_rejected"
        data = (json.dumps(selected) + "\n").encode("utf-8")
        if self.frame_allowed is not None and not self.frame_allowed(selected, batch):
            return None, "final_check_rejected"
        return (data, selected, batch, selected is not row), None

    def _review(self, dispatch, road):
        # 同一口只尝试原帧及一次后继帧。每次均重新选帧、序列化、复核，检查后才写连接。
        reason, current, source = dispatch.review(road, refresh=True)
        for _ in range(2):
            if source is None:
                break
            started_at = time.time()
            prepared, failure = self._prepare(source.frames[road], source.batch_id)
            state, current, live = source.review(
                road, refresh=source is dispatch, rejected=failure is not None,
                selected=prepared[1] if prepared else None,
            )
            if live is source:
                if failure:
                    return None, failure, current
                if frame_road(prepared[1]) != road:
                    return None, "frame_mismatch", current
                if self.dispatch_current is not None and not self.dispatch_current(road, started_at):
                    return None, "grant_or_slot_changed", current
                return prepared, reason, current
            reason, source = state, live
        return None, reason, current

    def send_batch(
        self,
        clients: list[socket.socket],
        results: list[dict[str, Any]],
        *,
        batch_id: str | None = None,
        connection_ids: Mapping[socket.socket, str] | None = None,
        dispatch=None,
    ) -> list[socket.socket]:
        disconnected: list[socket.socket] = []
        broadcast_id = uuid4().hex
        sent_frames = excluded = replaced = 0
        logger = self.logger or logging.getLogger(__name__)
        audit_failures = 0
        boot = boot_id()

        def trace(reason, current, status):
            logger.info("dispatch_review boot_id=%s batch_id=%s broadcast_id=%s current_batch_id=%s "
                        "connection_id=%s cross_id=%s at_ms=%s reason=%s status=%s",
                        boot, batch_id, broadcast_id, current, connection, road,
                        time.time_ns() // 1_000_000, reason, status)

        if dispatch is not None and (not self.supports_dispatch_snapshot
                                     or dispatch.results is not results or dispatch.batch_id != batch_id):
            raise ValueError("inconsistent dispatch snapshot")
        for client_socket in clients:
            connection = connection_ids.get(client_socket) if connection_ids else None
            seen = set()
            for result in results:
                road = frame_road(result)
                managed = dispatch is not None and road in dispatch.controlled
                reason, current = "current", batch_id
                try:
                    if managed:
                        if road in seen:
                            excluded += 1
                            continue
                        seen.add(road)
                        prepared, reason, current = self._review(dispatch, road)
                    else:
                        prepared, _ = self._prepare(result, batch_id)
                    if prepared is None:
                        excluded += 1
                        if managed:
                            trace(reason, current, "excluded")
                        continue
                    data, selected, sent_batch, fallback = prepared
                except OSError as error:
                    excluded += 1
                    if managed:
                        trace("check_io_error", None, "excluded")
                    logger.error("发送前复核失败，跳过本帧 batch_id=%s error=%s", batch_id, error)
                    continue
                # socket.error 是 OSError 的别名。只有写连接失败才移除订阅者。
                try:
                    client_socket.sendall(data)
                except OSError as error:
                    disconnected.append(client_socket)
                    # sendall 抛错时无法判断对端已收多少字节，不能计入成功发送日志。
                    if managed:
                        trace(reason, current, "unknown_partial_write")
                    logger.warning("客户端发送失败，已标记移除 batch_id=%s broadcast_id=%s connection_id=%s "
                                   "cross_id=%s status=unknown_partial_write error=%s",
                                   sent_batch, broadcast_id, connection, road or selected.get("cross_id"), error)
                    break
                sent_frames += 1
                replaced += int(fallback)
                if self.writer is not None:
                    record = selected if sent_batch is None else {**selected, "AITC_DECISION_BATCH_ID": sent_batch}
                    # 只写本地副本。发送后读取的活动经验版本不代表当时计算使用的版本。
                    if connection:
                        record = {**record, "AITC_CONNECTION_ID": connection, "AITC_BROADCAST_ID": broadcast_id,
                                  "AITC_SOCKET_SENT_AT_MS": time.time_ns() // 1_000_000}
                    if fallback:
                        record = {**record, "AITC_TIMING_SOURCE": "phase_service_expired_baseline"}
                    try:
                        self.writer.write_send_result(record)
                    except OSError as error:
                        if not audit_failures:
                            additional = selected.get("additional")
                            logic = additional.get("tlLogic") if isinstance(additional, Mapping) else None
                            first_road = logic.get("id") if isinstance(logic, Mapping) else selected.get("cross_id")
                            first_error = error
                        audit_failures += 1
                if reason == "batch_replaced":
                    trace(reason, current, "socket_sent")
        if audit_failures:
            logger.error(
                "TCP 写入已完成，发送日志写入失败 batch_id=%s broadcast_id=%s missing_records=%s first_cross_id=%s error=%s",
                batch_id, broadcast_id, audit_failures, first_road, first_error,
            )
        if self.logger is not None:
            self.logger.info(
                "send_batch clients=%s results=%s sent_frames=%s disconnected=%s completion=socket_sendall "
                "batch_id=%s broadcast_id=%s excluded=%s replaced=%s audit_failures=%s",
                len(clients), len(results), sent_frames, len(disconnected), batch_id, broadcast_id,
                excluded, replaced, audit_failures,
            )
        return disconnected

