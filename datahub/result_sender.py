"""结果发送器。"""

from __future__ import annotations

import json
import socket
from collections.abc import Callable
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
        for client_socket in clients:
            try:
                for result in results:
                    selected = self.select_frame(result, batch_id) if self.select_frame else result
                    if selected is None:
                        continue
                    data = (json.dumps(selected) + "\n").encode("utf-8")
                    if self.frame_allowed is not None and not self.frame_allowed(selected, batch_id):
                        continue
                    client_socket.sendall(data)
                    sent_frames += 1
                    if self.writer is not None:
                        record = selected if batch_id is None else {**selected, "AITC_DECISION_BATCH_ID": batch_id}
                        if selected is not result:
                            record = {**record, "AITC_TIMING_SOURCE": "phase_service_expired_baseline"}
                        self.writer.write_send_result(record)
            except (socket.error, BrokenPipeError):
                disconnected.append(client_socket)
                if self.logger is not None:
                    self.logger.warning("客户端断开连接，已标记移除")
        if self.logger is not None:
            self.logger.info(
                "send_batch clients=%s results=%s sent_frames=%s disconnected=%s completion=socket_sendall",
                len(clients), len(results), sent_frames, len(disconnected),
            )
        return disconnected

