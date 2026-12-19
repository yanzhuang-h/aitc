"""日更与补录的归档输入。只组装观测，不改实时决策的输入截止点。"""

import hashlib
import json
import os

from lib.data_ANS.cycle_quality import WINDOW_SECONDS, centered_observation_bounds
from lib.data_ANS.raw_data_cleaning import _time_seconds
from lib.data_ANS.raw_feedback_normalizer import QUEUE_LOOKBACK_SECONDS


def _signature(stat):
    return {"bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns, "inode": stat.st_ino}


def source_day_signature(paths):
    """来源日已停写。记录三类文件的身份和修改时间，QUEUE 从未提供时可缺省。"""
    result = {}
    for kind in ("flow", "extend", "queue"):
        try:
            stat = paths[kind].stat()
        except FileNotFoundError:
            if kind != "queue":
                return None
            result[kind] = None
        except OSError:
            return None
        else:
            result[kind] = {**_signature(stat), "device": stat.st_dev, "ctime_ns": stat.st_ctime_ns}
    return result


def changed_archives(previous, paths):
    """已结算日也要检查次日补档。没有快照的旧报告只在发现次日文件时重查。"""
    changed = []
    for kind, path in paths.items():
        item = previous.get(kind, {})
        try:
            current = _signature(path.stat())
        except FileNotFoundError:
            if item.get("status") == "scanned":
                changed.append(kind)
        except OSError:
            changed.append(kind)
        else:
            if item.get("status") != "scanned" or any(item.get(k) != v for k, v in current.items()):
                changed.append(kind)
    return changed


def _snapshot_lines(path, before, audit):
    # 日更时次日仍在写。只读首次取证的前缀，有并发写入才复核前缀内容。
    with path.open("rb") as stream:
        if not os.path.samestat(before, os.fstat(stream.fileno())):
            raise OSError(f"次日记录打开前被替换: {path}")
        remaining = before.st_size
        digest = hashlib.sha256()
        while remaining:
            line = stream.readline(remaining)
            if not line:
                raise OSError(f"次日记录读取时被截断: {path}")
            remaining -= len(line)
            digest.update(line)
            if line.endswith(b"\n"):
                yield line
            elif remaining:
                raise OSError(f"次日记录读取时被截断: {path}")
            else:
                # 文件可能正追加。冻结到最后一个换行，末行补齐后凭文件签名自动复查。
                audit["deferred_tail_bytes"] = len(line)
        after = path.stat()
        if not os.path.samestat(before, after) or after.st_size < before.st_size:
            raise OSError(f"次日记录读取时被替换或截断: {path}")
        if after.st_size != before.st_size or after.st_ctime_ns != before.st_ctime_ns:
            stream.seek(0)
            check = hashlib.sha256()
            remaining = before.st_size
            while remaining:
                chunk = stream.read(min(remaining, 1024 * 1024))
                if not chunk:
                    raise OSError(f"次日记录复核时被截断: {path}")
                remaining -= len(chunk)
                check.update(chunk)
            if digest.digest() != check.digest() or not os.path.samestat(before, path.stat()):
                raise OSError(f"次日记录读取时被改写: {path}")


def _event(row, key):
    raw = int(row[key])
    event = _time_seconds(raw)
    if key == "ts" and raw == event:
        # 统一 FLOW 判重键单位为毫秒，不能将同一秒内不同毫秒的过车合并。
        row[key] = event * 1000
    return event


def _records(primary, extra, key, bounds, day_end, audit):
    """分时段挑选记录；两份输入共用原清洗器的车道判重、灯态冲突规则。"""
    start, end = bounds
    if primary is not None:
        with primary.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                    event = _event(row, key)
                except (KeyError, ValueError, TypeError, OverflowError):
                    # 主文件的异常仍交给原清洗器统计。
                    yield line
                    continue
                if start <= event <= end:
                    yield row
    if extra is None:
        return
    path, before = extra
    try:
        for line in _snapshot_lines(path, before, audit):
            try:
                row = json.loads(line)
                event = _event(row, key)
                if not start <= event <= end:
                    continue
                logged = _time_seconds(row["AITC_SYS_TS"])
                if not day_end < logged <= day_end + 86400:
                    audit["invalid"] += 1
                    continue
            except (KeyError, ValueError, TypeError, OverflowError):
                audit["invalid"] += 1
                continue
            audit["matched"] += 1
            if event > day_end:
                audit["stage_context"] += 1
            audit["first_log_time"] = min(audit.get("first_log_time", logged), logged)
            audit["last_log_time"] = max(audit.get("last_log_time", logged), logged)
            yield row
        audit["status"] = "scanned"
    except OSError as error:
        audit.update(status="unreadable", error=str(error))
        raise


def daily_inputs(paths, start, end, report, previous):
    """三类文件先固定读取范围，次日灯态仅供末窗原有的周期扩窗使用。"""
    earliest, _ = centered_observation_bounds(start, start + WINDOW_SECONDS - 1)
    _, latest = centered_observation_bounds(end - WINDOW_SECONDS + 1, end)
    inputs = {}
    for kind, key, bounds in (
        ("flow", "ts", (start, end)),
        ("extend", "time", (earliest, latest)),
        ("queue", "start_time", (start - QUEUE_LOOKBACK_SECONDS, end)),
    ):
        path = paths["next_logs"][kind]
        primary = paths[kind] if kind != "queue" or paths[kind].is_file() else None
        extra = None
        try:
            before = path.stat()
        except FileNotFoundError:
            if previous.get(kind, {}).get("status") == "scanned":
                report[kind] = {"status": "unreadable", "error": "此前已读的次日文件现已缺失"}
                raise
            report[kind] = {"status": "missing"}
        except OSError as error:
            report[kind] = {"status": "unreadable", "error": str(error)}
            raise
        else:
            extra = (path, before)
            report[kind] = {**_signature(before), "status": "pending", "matched": 0, "invalid": 0}
            if kind == "extend":
                report[kind]["stage_context"] = 0
        if primary is not None or extra:
            inputs[kind] = _records(primary, extra, key, bounds, end, report[kind])
    return inputs
