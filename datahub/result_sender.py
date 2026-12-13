"""结果发送器。"""

from __future__ import annotations

import json
import logging
import socket
import time
from uuid import uuid4
from collections.abc import Callable, Mapping
from typing import Any


class ResultSender:
    """只负责把结果发给客户端并记录发送日志。"""

    supports_connection_ids = True

    def __init__(self, writer: Any | None = None, logger: Any | None = None,
                 *, frame_allowed: Callable[[dict, str | None], bool] | None = None,
                 select_frame: Callable[[dict, str | None], dict | None] | None = None) -> None:
        self.writer = writer
        self.logger = logger
        self.frame_allowed = frame_allowed
        self.select_frame = select_frame

    def send_batch(
        self,
        clients: list[socket.socket],
        results: list[dict[str, Any]],
        *,
        batch_id: str | None = None,
        connection_ids: Mapping[socket.socket, str] | None = None,
    ) -> list[socket.socket]:
        disconnected: list[socket.socket] = []
        broadcast_id = uuid4().hex
        sent_frames = excluded = replaced = 0
        logger = self.logger or logging.getLogger(__name__)
        audit_failures = 0
        for client_socket in clients:
            connection = connection_ids.get(client_socket) if connection_ids else None
            for result in results:
                try:
                    selected = self.select_frame(result, batch_id) if self.select_frame else result
                    if selected is None:
                        excluded += 1
                        continue
                    data = (json.dumps(selected) + "\n").encode("utf-8")
                    if self.frame_allowed is not None and not self.frame_allowed(selected, batch_id):
                        excluded += 1
                        continue
                except OSError as error:
                    excluded += 1
                    logger.error("发送前复核失败，跳过本帧 batch_id=%s error=%s", batch_id, error)
                    continue
                # socket.error 是 OSError 的别名。只有写连接失败才移除订阅者。
                try:
                    client_socket.sendall(data)
                except OSError as error:
                    disconnected.append(client_socket)
                    # sendall 抛错时无法判断对端已收多少字节，不能计入成功发送日志。
                    additional = selected.get("additional")
                    logic = additional.get("tlLogic") if isinstance(additional, Mapping) else None
                    road = logic.get("id") if isinstance(logic, Mapping) else selected.get("cross_id")
                    logger.warning("客户端发送失败，已标记移除 batch_id=%s broadcast_id=%s connection_id=%s "
                                   "cross_id=%s status=unknown_partial_write error=%s",
                                   batch_id, broadcast_id, connection, road, error)
                    break
                sent_frames += 1
                replaced += int(selected is not result)
                if self.writer is not None:
                    record = selected if batch_id is None else {**selected, "AITC_DECISION_BATCH_ID": batch_id}
                    # 只写本地副本。发送后读取的活动经验版本不代表当时计算使用的版本。
                    if connection:
                        record = {**record, "AITC_CONNECTION_ID": connection, "AITC_BROADCAST_ID": broadcast_id,
                                  "AITC_SOCKET_SENT_AT_MS": time.time_ns() // 1_000_000}
                    if selected is not result:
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

