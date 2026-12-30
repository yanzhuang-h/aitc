"""预测历史样本与每日预测结果的本地文件仓库。"""

from __future__ import annotations

import ast
from datetime import datetime
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Iterable

from app.paths import LOGS_DIR
from .prediction_windows import generate_target_windows, get_ten_minute_window, is_workday


def daily_samples(repository, category, keys):
    """逐日处理同型日，返回目标时段和样本。自定义仓库仍可只实现 read_history。"""
    keys = list(keys)
    workday = is_workday(datetime.strptime(keys[0], "%Y-%m-%d-%H:%M"))
    count = 10 if workday else 3
    if type(repository) is not FilePredictionRepository:
        for key in keys:
            windows = generate_target_windows(key, count, workday)
            for sample in repository.read_history(category, windows):
                yield key, sample
        return

    # 入参来自同一预测日的 114 个整十分钟窗口。按近到远读，保留文件内顺序及重复行。
    targets = {key[-5:]: key for key in keys}
    for day, _ in generate_target_windows(keys[0], count, workday):
        for stamp, sample in repository.iter_history_day(category, day):
            start, _ = get_ten_minute_window(stamp)
            key = targets.get(start.strftime("%H:%M"))
            if key is not None and start.date() == day.date():
                yield key, sample


class FilePredictionRepository:
    """兼容既有文件格式的预测数据仓库实现。"""

    def __init__(self, root: str | Path = LOGS_DIR, *, output_root=None) -> None:
        # 占位默认：生产路径由装配层注入 settings.prediction_data_dir（AITC_PREDICTION_DATA_DIR）
        self.root = Path(root)
        self.output_root = self.root if output_root is None else Path(output_root)

    def read_history(self, category: str, windows: Iterable[tuple[datetime, datetime]]) -> list[dict[str, Any]]:
        """按时间窗口读取实时写出的历史预测样本。"""
        return [row for start, end in windows for stamp, row in self.iter_history_day(category, start)
                if start <= stamp < end]

    def iter_history_day(self, category, day):
        """同日优先类别目录，不与旧目录重复累计。"""
        for path in self._history_paths(category, day):
            if not path.exists():
                continue
            with path.open("r", encoding="utf-8") as file:
                for line in file:
                    record = self._parse_line(line)
                    if record is None:
                        continue
                    try:
                        stamp = datetime.strptime(record["time"], "%Y-%m-%d-%H:%M")
                    except (KeyError, TypeError, ValueError):
                        continue
                    yield stamp, record
            break

    def daily_path(self, category, day):
        return self.output_root / f"{category}_predictions" / f"{category}_predictions_{day:%Y-%m-%d}.json"

    def save_daily_predictions(self, category: str, prediction_date: datetime, predictions: dict[str, Any]) -> Path:
        """同目录完成写入后一次替换，失败不截断当日有效结果。"""
        path = self.daily_path(category, prediction_date)
        path.parent.mkdir(parents=True, exist_ok=True)
        # 与普通 open 相同的 umask。私有目录内写完，保留旧文件已有的访问模式。
        with TemporaryDirectory(dir=path.parent, prefix=".predict-write-") as directory:
            staged = Path(directory) / path.name
            with staged.open("x", encoding="utf-8") as file:
                json.dump(predictions, file, ensure_ascii=False, indent=2)
            publish_prediction(staged, path)
        return path

    def get_current_prediction(self, category: str, current_time: datetime) -> dict[str, Any] | None:
        """读取当前十分钟窗口对应的每日预测结果。"""
        path = self.daily_path(category, current_time)
        if not path.exists():
            return None
        try:
            with path.open("r", encoding="utf-8") as file:
                predictions = json.load(file)
        except (OSError, json.JSONDecodeError):
            return None
        key = current_time.replace(minute=(current_time.minute // 10) * 10, second=0, microsecond=0).strftime("%Y-%m-%d-%H:%M")
        return predictions.get(key)

    def _history_paths(self, category: str, window_start: datetime) -> tuple[Path, Path]:
        filename = f"{window_start:%Y-%m-%d}_{category}.txt"
        return self.root / category / filename, self.root / filename

    @staticmethod
    def _parse_line(line: str) -> dict[str, Any] | None:
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            try:
                value = ast.literal_eval(line)
            except (SyntaxError, ValueError):
                return None
        return value if isinstance(value, dict) else None


def publish_prediction(staged, path):
    try:
        mode = path.stat().st_mode & 0o777
    except FileNotFoundError:
        pass
    else:
        staged.chmod(mode)
    os.replace(staged, path)


def run_daily_worker():
    """调度器的私有子进程入口。只接收父进程传递的本次名单和临时输出根。"""
    import sys

    root, output, category, now, roads = json.load(sys.stdin)
    if category == "flow":
        from Flow_predict import daily_prediction_job as job
    elif category == "queue":
        from Queue_predict import daily_queue_prediction as job
    else:
        raise ValueError("未知预测类型")
    job(FilePredictionRepository(root, output_root=output), datetime.fromisoformat(now), intersection_ids=roads)
