"""结果发送器。"""

from __future__ import annotations

import json
import socket
from collections.abc import Callable
from typing import Any


class ResultSender:
    """只负责把结果发给客户端并记录发送日志。"""

    def __init__(self, writer: Any | None = None, logger: Any | None = None,
                 *, dispatch_filter: Callable | None = None) -> None:
        self.writer = writer
        self.logger = logger
        self.dispatch_filter = dispatch_filter

    def send_batch(
        self,
        clients: list[socket.socket],
        results: list[dict[str, Any]],
        *,
        batch_id: str | None = None,
    ) -> list[socket.socket]:
        disconnected: list[socket.socket] = []
        sent_frames = 0
        if clients and self.dispatch_filter is not None:
            results = self.dispatch_filter(results, batch_id)
        for client_socket in clients:
            try:
                for result in results:
                    # 与 TCP 接收端一致，使用 \n 作为帧分隔符
                    client_socket.sendall((json.dumps(result) + "\n").encode("utf-8"))
                    sent_frames += 1
                    if self.writer is not None:
                        record = result if batch_id is None else {**result, "AITC_DECISION_BATCH_ID": batch_id}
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

