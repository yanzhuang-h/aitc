"""运行输出的本地文件仓库。"""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import threading
import time
from typing import Any

from app.paths import LOGS_DIR
from infra.send_evidence import socket_timestamp
from zoneinfo import ZoneInfo


class FileRuntimeOutputStore:
    """保持旧日志目录格式的本地文件输出实现。"""

    def __init__(self, root: str | Path = LOGS_DIR, *, exp_minute_log_enabled: bool = True) -> None:
        # 占位默认：生产路径由装配层注入 settings.runtime_output_dir（AITC_RUNTIME_OUTPUT_DIR）
        self.exp_minute_log_enabled = exp_minute_log_enabled
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def write(self, category: str, data: dict[str, Any] | str, *, timestamp_line: bool = False) -> Path:
        text = self._serialize(data)
        # 即使写日志跨了午夜，新 send 仍归到实际 socket 写入日。
        stamp = socket_timestamp(data) if category == "send" and isinstance(data, dict) else None
        path = self._path_for(category, stamp)
        if category == "send" and not timestamp_line:
            self._append_send(path, (text + "\n").encode("utf-8"))
            return path
        with self._lock, path.open("a", encoding="utf-8") as file:
            if timestamp_line:
                file.write(datetime.now().strftime("%Y-%m-%d %H:%M:%S") + "\n")
            file.write(text + "\n")
            file.flush()
        return path

    def _append_send(self, path: Path, line: bytes) -> None:
        # 单条发送记录短写时只撤回本次追加的残片，避免下一帧拼进坏行。
        import fcntl

        with self._lock, path.open("ab", buffering=0) as file:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            start = file.seek(0, os.SEEK_END)
            written = os.write(file.fileno(), line)
            if written != len(line):
                file.truncate(start)
                raise OSError(f"发送日志短写 {written}/{len(line)}")

    def write_experience(self, exp_list: dict[str, Any], intersection_id: str) -> Path | None:
        if not self.exp_minute_log_enabled:
            return None
        directory = self.root / "EXP" / str(intersection_id)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"EXP_{datetime.now().strftime('%Y-%m-%d-%H-%M')}.json"
        with self._lock, path.open("w", encoding="utf-8") as file:
            json.dump({"EXP": exp_list}, file, ensure_ascii=False, indent=4)
        return path

    def _path_for(self, category: str, stamp=None) -> Path:
        directory = self.root / category
        directory.mkdir(parents=True, exist_ok=True)
        day = datetime.fromtimestamp(stamp, ZoneInfo("Asia/Shanghai")) if stamp is not None else datetime.now()
        return directory / f"{day:%Y-%m-%d}_{category}.txt"

    @staticmethod
    def _serialize(data: dict[str, Any] | str) -> str:
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except json.JSONDecodeError:
                return data
        record = dict(data)
        record["AITC_SYS_TS"] = int(time.time())
        return json.dumps(record, ensure_ascii=False)
