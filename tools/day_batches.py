"""从已通过 daily_package.verify 的日包按真实批次分段，不加载宿主配置。"""
from bisect import bisect_right
from dataclasses import dataclass
import json
from pathlib import Path
import re

from tools.daily_logs import CONFIG, PREFIX, _clock
from tools.daily_sources import _plain, _stamp


# 常规日志固定按 event、schema_version、trace_id（如有）、batch_id 输出。
# 每个路口可能附带很大的输入快照，只读头部。旧字段顺序回退到逐条 JSON 读取。
_HEADER = re.compile(rb'\{\s*"event"\s*:\s*"aitc\.(decision(?:_batch)?)"\s*,\s*'
                     rb'(?:"schema_version"\s*:\s*\d+\s*,\s*)?(?:"trace_id"\s*:\s*"[\w.-]+"\s*,\s*)?'
                     rb'"batch_id"\s*:\s*"([\w.-]+)"')
_KEYS = ("boot_id", "config_id", "experience_id", "commit")
_MAX_LINE = 16 * 1024 * 1024


@dataclass(slots=True)
class _Batch:
    boot: str
    first: float
    at: float | None = None
    refs: tuple | None = None
    inputs: int = 0
    decided: bool = False
    conflict: bool = False


def _record(line):
    if b'"aitc.decision' not in line:
        if b"aitc.config_batch batch_id=" not in line:
            return None
        binding = CONFIG.search(line)
        if not binding:
            raise ValueError
        batch, config, experience = (value.decode("ascii") for value in binding.groups())
        return batch, "config", (config, experience)
    offset = line.index(b"{")
    match = _HEADER.match(line, offset)
    if match:
        return match[2].decode("ascii"), match[1].decode("ascii"), None
    row = json.loads(line[offset:])
    if isinstance(row, dict) and row.get("event") in ("aitc.decision", "aitc.decision_batch"):
        return row["batch_id"], row["event"][5:], None


def _scan(path, boot, day, batches, selected):
    before = _stamp(path)
    invalid = 0
    with path.open("rb") as stream:
        while line := stream.readline(_MAX_LINE):
            if len(line) == _MAX_LINE and not line.endswith(b"\n"):
                while line and not line.endswith(b"\n"):
                    line = stream.readline(_MAX_LINE)
                invalid += 1
                continue
            try:
                record = _record(line)
                if not record:
                    continue
                identity, kind, refs = record
                if selected is not None and selected != identity:
                    continue
                prefix = PREFIX.match(line)
                if not _plain(identity) or not prefix or prefix[1].decode() != day:
                    raise ValueError
                batch = batches.get(identity)
                if batch is None:
                    batch = batches[identity] = _Batch(boot, _clock(prefix[0].decode()))
                if batch.boot != boot:
                    batch.conflict = True
                if kind == "config":
                    if batch.at is not None:
                        batch.conflict = True
                    else:
                        batch.at, batch.refs = _clock(prefix[0].decode()), refs
                elif kind == "decision_batch":
                    batch.inputs += 1
                else:
                    batch.decided = True
            except (ValueError, TypeError, KeyError, RecursionError):
                invalid += 1
    if before != _stamp(path):
        raise ValueError("分段期间运行日志发生变化")
    return invalid


def select_batches(root: Path, manifest: dict, start: float, end: float,
                   batch_id: str | None = None) -> tuple[list[dict], list[str]]:
    """按锁内聚合前的配置绑定时刻筛选 [start, end)，同刻按原日志顺序。"""
    root = Path(root).absolute()
    day, files, points = manifest["day"], manifest["files"], manifest["timeline"]
    midnight = _clock(day + "T00:00:00")
    if not midnight <= start < end <= midnight + 86400:
        raise ValueError("批次筛选范围须在日包当日内")
    if batch_id is not None and not _plain(batch_id):
        raise ValueError("批次 ID 异常")
    times = [point["at_ns"] for point in points]
    batches, logs, gaps = {}, {}, []
    for boot in manifest["boot_ids"]:
        if not _plain(boot):
            raise ValueError("启动段 ID 异常")
        paths = logs[boot] = []
        for part in ("", "part2/"):
            name = f"server_logs/{boot}/{part}server.log.{day}"
            if name not in files:
                continue
            paths.append(name)
            if count := _scan(root / name, boot, day, batches, batch_id):
                gaps.append(f"{name} 有 {count} 条批次记录超限、损坏或日期不符")
        if not paths:
            gaps.append(f"{boot} 缺少当日运行日志")

    groups = []
    last = None
    for identity, batch in batches.items():
        stamp = batch.at if batch.at is not None else batch.first
        if not start <= stamp < end:
            continue
        issue = None
        index = bisect_right(times, round(stamp * 1_000_000) * 1000) - 1
        point = points[index] if index >= 0 else {}
        key = tuple(point.get(k) for k in _KEYS)
        boot, config, experience, commit = key
        if batch.conflict or batch.inputs > 1:
            issue = "批次重复或跨启动段冲突"
        elif not batch.refs or not batch.decided or not batch.inputs:
            issue = "缺少同批配置绑定、输入或决策"
        elif (boot != batch.boot or batch.refs != (config, experience) or not commit
              or f"config_versions/{config}/manifest.json" not in files
              or f"experience_history/{experience}/manifest.json" not in files):
            issue = "启动段、配置或经验与生效时间线不符或引用缺失"
        elif groups and stamp < groups[-1]["decision_times"][-1]:
            issue = "批次起点逆序，无法按原顺序回放"
        if issue:
            gaps.append(f"{identity} {issue}")
            last = None
            continue
        if key != last:
            groups.append(dict(zip(_KEYS, key), decision_times=[], batch_ids=[], server_files=logs[boot]))
            last = key
        groups[-1]["decision_times"].append(stamp)
        groups[-1]["batch_ids"].append(identity)
    if not groups and not gaps:
        gaps.append("所选时段或批号未找到历史批次")
    return groups, gaps
