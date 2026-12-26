"""按日离线索引。SQLite 只保存时钟、顺序和源位置，不保存报文或历史 SEND。"""
from __future__ import annotations

from collections import Counter
from contextlib import ExitStack, closing
from datetime import date, datetime, time, timedelta
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from typing import Iterator
from zoneinfo import ZoneInfo

from infra.send_evidence import sent_timestamp


_ZONE = ZoneInfo("Asia/Shanghai")
# 同时刻跨文件没有全局接收序号。保持文件内原顺序，报告跨文件的稳定排序约定。
_INPUTS = ("flow", "extend", "queue", "stage", "online", "overflowWarning", "heartbeat", "radar", "boyan")
_MAX_LINE = 16 * 1024 * 1024
_INSERT = "INSERT INTO events VALUES(?,?,?,?,?,?)"


@dataclass(frozen=True)
class ReplayRecord:
    received_at: float
    source: str
    payload: dict
    timestamp_basis: str


def timestamp(value):
    iso_timestamp = isinstance(value, str) and not value.replace('.', '', 1).isdigit()
    if iso_timestamp:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            raise ValueError('ISO received_at requires a timezone')
        result = parsed.timestamp()
    else:
        if isinstance(value, bool):
            raise ValueError('invalid timestamp')
        result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ValueError('invalid timestamp')
    return result / 1000 if not iso_timestamp and result >= 100_000_000_000 else result


class _MissingClock(ValueError):
    pass


def parse_row(line: str | bytes, source: str, *, limit=None) -> list[ReplayRecord]:
    """复用原镜像契约。数组中一条异常时整行失败，不改传感器时间和编号。"""
    row = json.loads(line)
    pending = []
    for item in row if isinstance(row, list) else [row]:
        if limit is not None and len(pending) >= limit:
            break
        if not isinstance(item, dict):
            raise ValueError("record must be an object")
        wrapped = isinstance(item.get("payload"), dict) and "received_at" in item
        payload = item["payload"] if wrapped else item
        if source not in ("tcp", "http") or (wrapped and item.get("source", source) != source):
            raise ValueError("source differs from selected input channel")
        if wrapped:
            stamp, basis = timestamp(item["received_at"]), "received_at"
        elif "AITC_SYS_TS" in payload:
            stamp, basis = timestamp(payload["AITC_SYS_TS"]), "AITC_SYS_TS"
        else:
            key = next((k for k in ("ts", "start_time", "createTime", "time") if k in payload), None)
            if key is None:
                raise _MissingClock("record has no replay timestamp")
            stamp, basis = timestamp(payload[key]), f"inferred:{key}"
        pending.append(ReplayRecord(stamp, source, payload, basis))
    return pending


def _safe(path: Path) -> Path:
    if path.resolve() != path or path.is_symlink():
        raise ValueError("索引或输入路径含链接或越界")
    return path


def _signature(stat):
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def _folder(root, day, manifest):
    if manifest is not None:
        if manifest.get("day") != day.isoformat() or not isinstance(manifest.get("files"), dict):
            raise ValueError("日包日期或文件清单不匹配")
        return root
    names = (day.isoformat(), f"{day.month}.{day.day}", day.strftime("%m.%d"))
    if re.fullmatch(r"\d{4}-\d\d-\d\d|\d{1,2}\.\d{1,2}", root.name) and root.name not in names:
        raise ValueError("归档目录日期不符")
    for name in names:
        folder = _safe(root / name)
        if folder.is_dir():
            root = folder
            break
    # 仅使用明确目录或其 logs_data，绝不搜索邻日、宿主项目或环境目录。
    history = _safe(root / "logs_data")
    if history.is_dir() and not any(root.glob(f"{day}_*.txt")):
        return history
    return root


def _source_file(root, day, kind, manifest):
    name = f"flow_time_allocator_{day}.jsonl" if kind == "shadow" else f"{day}_{kind}.txt"
    if manifest is not None:
        if name not in manifest["files"]:
            return None
        return _safe(root / name)
    found = [p for p in (root / name, root / kind / name) if _safe(p).is_file()]
    if len(found) > 1:
        raise ValueError(f"{name} 同时存在平铺和分类文件，需指定唯一来源")
    return found[0] if found else None


def _evidence(line, kind):
    row = json.loads(line)
    if not isinstance(row, dict):
        raise ValueError
    if kind == "send":
        raw = sent_timestamp(row)
        basis = "AITC_SOCKET_SENT_AT_MS" if "AITC_SOCKET_SENT_AT_MS" in row else "AITC_SYS_TS"
    else:
        raw = row.get("observed_at")
        basis = "observed_at"
    if raw is None:
        raise _MissingClock
    return timestamp(raw), basis


def _scan(db, path, relative, kind, file_id, begin, end, seq, expected):
    ingest = kind in _INPUTS
    channel = "http" if kind in ("radar", "boyan") else "tcp"
    if not path.is_file():
        raise ValueError(f"日包文件缺失 {relative}")
    signature = _signature(path.stat())
    digest = hashlib.sha256()
    pending, invalid_examples = [], []
    first = last = earliest = latest = None
    bases = Counter()
    pos = loaded = valid = invalid = missing = outside = blank = backwards = oversized = lines = 0
    with path.open("rb", buffering=1024 * 1024) as source:
        if _signature(os.fstat(source.fileno())) != signature:
            raise ValueError(f"打开时来源改变 {relative}")
        while line := source.readline(_MAX_LINE + 1):
            lines += 1
            offset = pos
            pos += len(line)
            digest.update(line)
            if len(line) > _MAX_LINE:
                oversized += 1
                while not line.endswith(b"\n") and (line := source.readline(_MAX_LINE)):
                    pos += len(line)
                    digest.update(line)
                invalid += 1
                if len(invalid_examples) < 20:
                    invalid_examples.append(lines)
                continue
            if line.isspace():
                blank += 1
                continue
            try:
                if ingest:
                    items = parse_row(line, channel)
                    clocks = ((x.received_at, x.timestamp_basis) for x in items)
                else:
                    clocks = [_evidence(line, kind)]
            except (ValueError, TypeError, OverflowError, RecursionError) as error:
                invalid += 1
                missing += isinstance(error, _MissingClock)
                if len(invalid_examples) < 20:
                    invalid_examples.append(lines)
                continue
            accepted = False
            for index, (stamp, basis) in enumerate(clocks):
                if not begin <= stamp < end:
                    outside += 1
                    continue
                accepted = True
                if last is not None and stamp < last:
                    backwards += 1
                if first is None:
                    first = earliest = latest = stamp
                earliest = min(earliest, stamp)
                latest = max(latest, stamp)
                last = stamp
                bases[basis] += 1
                loaded += 1
                if ingest:
                    pending.append((stamp, seq, file_id, offset, len(line), index))
                    seq += 1
                    if len(pending) >= 4096:
                        db.executemany(_INSERT, pending)
                        pending.clear()
            valid += accepted
    if pending:
        db.executemany(_INSERT, pending)
    if _signature(_safe(path).stat()) != signature or pos != signature[2]:
        raise ValueError(f"建索引期间来源改变 {relative}")
    sha = digest.hexdigest()
    if expected is not None and (expected.get("sha256") != sha or expected.get("size") != pos):
        raise ValueError(f"日包文件校验失败 {relative}")
    if ingest:
        db.execute("INSERT INTO sources VALUES(?,?,?,?)", (file_id, str(path), channel, json.dumps(signature)))
    return dict(kind=kind, path=relative, source=channel if ingest else "evidence",
                sha256=sha, size=pos, lines=lines, valid_lines=valid, blank_lines=blank,
                loaded_records=loaded, invalid_lines=invalid, invalid_line_numbers_first_20=invalid_examples,
                missing_timestamps=missing, inferred_records=sum(v for k, v in bases.items() if k.startswith("inferred:")),
                timestamp_bases=dict(bases), backwards=backwards, outside_day=outside,
                oversized_lines=oversized, truncated=bool(oversized), limit_per_file=None,
                first_received_at=first, last_received_at=last, min_received_at=earliest, max_received_at=latest)


def build_index(root: Path, day: str, dest: Path, manifest: dict | None = None) -> dict:
    """在原件之外建立新索引；只接受已核验日包的登记文件或明确指定的旧目录。"""
    selected = date.fromisoformat(day)
    if selected.isoformat() != day:
        raise ValueError("日期须为 YYYY-MM-DD")
    root, dest = _safe(Path(root).absolute()), _safe(Path(dest).absolute())
    if not root.is_dir() or dest.is_relative_to(root) or dest.exists():
        raise ValueError("需要独立的新索引文件和只读归档目录")
    folder = _folder(root, selected, manifest)
    begin = datetime.combine(selected, time(), _ZONE).timestamp()
    end = datetime.combine(selected + timedelta(days=1), time(), _ZONE).timestamp()
    dest.parent.mkdir(parents=True, exist_ok=True)
    report = dict(day=day, loaded_records=0, sources=[], send=None, shadow=None, missing=[],
                  truncated=False, same_time_order=list(_INPUTS), cross_file_order_verified=False)
    fd, temporary = tempfile.mkstemp(dir=dest.parent)
    os.close(fd)
    try:
        with closing(sqlite3.connect(temporary)) as db:
            db.executescript("""
                PRAGMA journal_mode=OFF;
                PRAGMA synchronous=OFF;
                PRAGMA cache_size=-8192;
                CREATE TABLE sources(id INTEGER PRIMARY KEY, path TEXT, channel TEXT, signature TEXT);
                CREATE TABLE events(stamp REAL, seq INTEGER, file_id INTEGER, pos INTEGER,
                    length INTEGER, item INTEGER, PRIMARY KEY(stamp,seq)) WITHOUT ROWID;
            """)
            for file_id, kind in enumerate((*_INPUTS, "send", "shadow")):
                path = _source_file(folder, day, kind, manifest)
                if path is None:
                    report["missing"].append(kind)
                    continue
                relative = str(path.relative_to(root))
                expected = manifest["files"][relative] if manifest is not None else None
                if manifest is not None and not isinstance(expected, dict):
                    raise ValueError(f"文件清单无效 {relative}")
                info = _scan(db, path, relative, kind, file_id, begin, end, report["loaded_records"], expected)
                report["truncated"] |= info["truncated"]
                if kind in _INPUTS:
                    report["sources"].append(info)
                    report["loaded_records"] += info["loaded_records"]
                else:
                    report[kind] = info
            db.commit()
        os.link(temporary, dest)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return report


def iter_records(dest: Path, start: float, end: float) -> Iterator[ReplayRecord]:
    """流式读取闭区间 [start, end]，再次核对文件身份，绝不回退到其他源。"""
    if not math.isfinite(start) or not math.isfinite(end) or start > end:
        raise ValueError("无效回放区间")
    uri = _safe(Path(dest).absolute()).as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db, ExitStack() as stack:
        streams = {}
        for key, name, channel, signature in db.execute("SELECT * FROM sources"):
            path = _safe(Path(name))
            stream = stack.enter_context(path.open("rb", buffering=128 * 1024))
            if _signature(os.fstat(stream.fileno())) != tuple(json.loads(signature)):
                raise ValueError("索引对应的原始输入已变化")
            streams[key] = (stream, channel, signature)
        previous = None
        rows = db.execute("""SELECT stamp, file_id, pos, length, item FROM events
                             WHERE stamp BETWEEN ? AND ? ORDER BY stamp, seq""", (start, end))
        for stamp, key, pos, length, item in rows:
            if previous != (key, pos):
                stream, channel, _ = streams[key]
                if not 0 < length <= _MAX_LINE:
                    raise ValueError("异常索引长度")
                stream.seek(pos)
                records = parse_row(stream.read(length), channel)
                previous = (key, pos)
            record = records[item]
            if record.received_at != stamp:
                raise ValueError("源时钟与索引不符")
            yield record
        for stream, _, signature in streams.values():
            if _signature(_safe(Path(stream.name)).stat()) != tuple(json.loads(signature)):
                raise ValueError("回放期间原始输入已变化")
