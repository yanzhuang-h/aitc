"""结果发送器。"""

from __future__ import annotations

import json
import logging
import socket
from collections.abc import Callable, Mapping
from typing import Any


class ResultSender:
    """只负责把结果发给客户端并记录发送日志。"""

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
    ) -> list[socket.socket]:
        disconnected: list[socket.socket] = []
        sent_frames = 0
        logger = self.logger or logging.getLogger(__name__)
        audit_failures = 0
        for client_socket in clients:
            for result in results:
                try:
                    selected = self.select_frame(result, batch_id) if self.select_frame else result
                    if selected is None:
                        continue
                    data = (json.dumps(selected) + "\n").encode("utf-8")
                    if self.frame_allowed is not None and not self.frame_allowed(selected, batch_id):
                        continue
                except OSError as error:
                    logger.error("发送前复核失败，跳过本帧 batch_id=%s error=%s", batch_id, error)
                    continue
                # socket.error 是 OSError 的别名。只有写连接失败才移除订阅者。
                try:
                    client_socket.sendall(data)
                except OSError as error:
                    disconnected.append(client_socket)
                    logger.warning("客户端发送失败，已标记移除 batch_id=%s error=%s", batch_id, error)
                    break
                sent_frames += 1
                if self.writer is not None:
                    record = selected if batch_id is None else {**selected, "AITC_DECISION_BATCH_ID": batch_id}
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
                "TCP 写入已完成，发送日志写入失败 batch_id=%s missing_records=%s first_cross_id=%s error=%s",
                batch_id, audit_failures, first_road, first_error,
            )
        if self.logger is not None:
            self.logger.info(
                "send_batch clients=%s results=%s sent_frames=%s disconnected=%s completion=socket_sendall",
                len(clients), len(results), sent_frames, len(disconnected),
            )
        return disconnected

