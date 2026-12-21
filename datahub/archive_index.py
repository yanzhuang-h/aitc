"""只读证据位置索引。原文缺失、变化或无法完整解析时，索引不能充当查询结果。"""

from contextlib import closing
from hashlib import sha256
from importlib import import_module
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory


MAX_HITS = 10_000
MAX_BYTES = 16 * 1024 * 1024


def _target(source: Path, directory: Path) -> Path:
    key = sha256(os.fsencode(source.resolve())).hexdigest()
    return directory / f"{source.name}.{key[:20]}.sqlite3"


def _version(target: Path, stat: os.stat_result) -> str:
    return json.dumps(
        [1, target.name, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]
    )


def build_positions(source: Path, index_dir: Path, populate) -> int:
    sqlite3 = import_module("sqlite3")

    target = _target(source, index_dir)
    index_dir.mkdir(parents=True, exist_ok=True)
    with source.open("rb") as stream, TemporaryDirectory(dir=index_dir) as tmp:
        version = _version(target, os.fstat(stream.fileno()))
        staging = Path(tmp) / "archive.db"
        with closing(sqlite3.connect(staging)) as db, db:
            db.execute("CREATE TABLE source(version TEXT NOT NULL)")
            count = populate(db, stream)
            db.execute("INSERT INTO source VALUES (?)", (version,))
        if version != _version(target, source.stat()):
            raise ValueError("建索引期间原文件发生变化，请归档后重试")
        os.replace(staging, target)
        return count


def lookup_positions(source, directory, sql, args, *, kind=None, max_hits=MAX_HITS, max_bytes=MAX_BYTES):
    """只接受由数据层定义的 SQL。空列表是已核实零条，None 需要回读原文。"""
    if not directory:
        return None
    # 部分精简 Python 未编译 SQLite。查询仍可逐行读取，不影响总控启动。
    try:
        sqlite3 = import_module("sqlite3")
    except ImportError:
        return None
    try:
        target = _target(source, Path(directory))
        with source.open("rb") as stream:
            version = _version(target, os.fstat(stream.fileno()))
            uri = target.absolute().as_uri() + "?mode=ro&immutable=1"
            with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
                if db.execute("SELECT version FROM source").fetchone() != (version,):
                    return None
                if kind and db.execute("SELECT kind FROM archive_kind").fetchone() != (kind,):
                    return None
                if kind in ("shadow", "trace") and db.execute("PRAGMA user_version").fetchone() != (EVIDENCE_VERSION,):
                    return None
                rows = db.execute(sql, (*args, max_hits + 1)).fetchall()
            if len(rows) > max_hits:
                return None
            # 先完整读取，再交给原解析器。中途失效后从头扫描，避免已产出的行重复计数。
            lines = []
            remaining = max_bytes
            for number, pos in rows:
                stream.seek(pos)
                line = stream.readline(remaining + 1)
                if not line or len(line) > remaining:
                    return None
                lines.append((number, line))
                remaining -= len(line)
            if version == _version(target, source.stat()):
                return lines
    except (OSError, sqlite3.Error, OverflowError):
        pass
    return None


# 旧索引未记录候选批次和 flow_control。旧库不能把新查询误报为零匹配。
EVIDENCE_VERSION = 2
CONTROL_MARKER = b"flow_control {"
EVIDENCE_KINDS = ("send", "shadow", "trace")
DECISION_MARKER = b'"aitc.decision"'


def _evidence_positions(stream, kind):
    offset = 0
    for number, line in enumerate(stream, 1):
        pos = offset
        offset += len(line)
        control = kind == "trace" and DECISION_MARKER not in line
        if (control and CONTROL_MARKER not in line) or not line.strip():
            continue
        try:
            # server.log 带日志前缀；发送和候选为逐行 JSON。
            row = json.loads(line[line.find(b"{"):] if kind == "trace" else line)
            if control:
                road = row["cross_id"]
            elif kind == "trace":
                road = row["intersection_id"]
                if row["event"] != "aitc.decision":
                    raise ValueError()
            elif kind == "shadow":
                road = row["road_id"]
            else:
                frame = row["additional"]["tlLogic"]
                road = frame["id"]
                if not isinstance(frame["phase"], list):
                    raise ValueError()
            if not re.fullmatch(r"[0-9]{1,16}", str(road)):
                raise ValueError()
        except (KeyError, ValueError, TypeError):
            # 现场拷贝可能截断最后一行。无归属行必须让原解析器检查，不能漏报材料缺口。
            yield number, pos, None, None, None, control
            continue
        batch = row.get("batch_id") if kind in ("shadow", "trace") else None
        if batch is not None and (not isinstance(batch, str) or not re.fullmatch(r"[\w-]{1,128}", batch)):
            yield number, pos, None, None, None, control
            continue
        # 只用可精确判断的 Unix 秒前筛决策。字符串时钟由现有解析器判定。
        at = row.get("input_timestamp") if kind == "trace" else None
        if type(at) not in (int, float) or not 0 < at < 10**11:
            at = None
        yield number, pos, str(road), batch, at, control


def build_evidence_index(source: Path, index_dir: Path, kind: str) -> int:
    if kind not in EVIDENCE_KINDS:
        raise ValueError("不支持的取证类型")

    def populate(db, stream):
        db.execute(
            "CREATE TABLE evidence(line_no INTEGER PRIMARY KEY, pos INTEGER NOT NULL, "
            "road TEXT, batch TEXT, decision_time REAL, control INTEGER NOT NULL)"
        )
        count = db.executemany(
            "INSERT INTO evidence VALUES (?,?,?,?,?,?)", _evidence_positions(stream, kind)
        ).rowcount
        db.execute("CREATE INDEX road ON evidence(road,batch)")
        db.execute(f"PRAGMA user_version = {EVIDENCE_VERSION}")
        db.execute("CREATE TABLE archive_kind(kind TEXT NOT NULL)")
        db.execute("INSERT INTO archive_kind VALUES (?)", (kind,))
        return count

    return build_positions(source, index_dir, populate)


def evidence_lines(source, kind, road, *, batch=None, window=None, linked=(), with_control=False):
    """按原始物理行顺序回读，不合并同批广播、同秒灯态或重复接收。"""
    if kind not in EVIDENCE_KINDS or (batch is not None and kind == "send"):
        raise ValueError("不支持的取证类型")
    if with_control and (kind != "trace" or not batch):
        raise ValueError("阶段调整依据必须与决策按同一批次查询")
    clause, args = "road = ?", (road,)
    if batch is not None:
        clause, args = "road = ? AND batch = ?", (road, batch)
    elif kind == "trace" and window is not None:
        # 保留同一时段及同批的全部记录，含早于发送时刻的决策和重复出现的批次。
        anchors = tuple(k for k in linked if isinstance(k, str))
        if len(anchors) > 500:
            return None
        # datetime.fromtimestamp 会舍入至微秒，浮点时钟可能在边界外不足一微秒。
        # SQL 只做预筛，最终区间仍由诊断工具按原有北京时间语义核实。
        window = (window[0] - 1e-6, window[1])
        clock = "(decision_time IS NULL OR (decision_time >= ? AND decision_time < ?))"
        related = f"SELECT batch FROM evidence WHERE control = 0 AND road = ? AND {clock}"
        clause = f"road = ? AND ({clock} OR batch IN ({related})"
        args = (road, *window, road, *window)
        if anchors:
            clause += " OR batch IN (" + ",".join("?" for _ in anchors) + ")"
            args += anchors
        clause += ")"
    clause = f"({clause} OR road IS NULL)"
    if kind == "trace" and not with_control:
        clause += " AND control = 0"
    return lookup_positions(
        source, os.getenv("AITC_ARCHIVE_INDEX_DIR"),
        f"SELECT line_no, pos FROM evidence WHERE {clause} ORDER BY line_no LIMIT ?",
        args, kind=kind,
    )


def index_status(source, kind):
    """仅供本地目录核查。文件完整性与索引版本分别展示，绝不据此推断现场在线。"""
    result = {"source": source.name, "kind": kind}
    try:
        stat = source.stat()
        if not source.is_file():
            return dict(result, state="not_file")
    except FileNotFoundError:
        return dict(result, state="source_missing")
    except OSError:
        return dict(result, state="source_unavailable")
    result.update(bytes=stat.st_size, modified_ns=stat.st_mtime_ns)
    if kind not in (*EVIDENCE_KINDS, "flow"):
        return dict(result, state="file_only")
    directory = os.getenv("AITC_ARCHIVE_INDEX_DIR")
    if kind == "flow":
        directory = directory or os.getenv("AITC_FLOW_INDEX_DIR")
    if not directory:
        return dict(result, state="disabled")
    try:
        sqlite3 = import_module("sqlite3")
    except ImportError:
        return dict(result, state="sqlite_unavailable")
    try:
        target = _target(source, Path(directory))
        if not target.is_file():
            return dict(result, state="unindexed")
        with closing(sqlite3.connect(target.absolute().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            if db.execute("SELECT version FROM source").fetchone() != (_version(target, stat),):
                return dict(result, state="stale")
            if kind == "flow":
                count, = db.execute("SELECT COUNT(*) FROM flow").fetchone()
                return dict(result, state="indexed", positions=count)
            if db.execute("SELECT kind FROM archive_kind").fetchone() != (kind,):
                return dict(result, state="wrong_kind")
            if kind in ("shadow", "trace") and db.execute("PRAGMA user_version").fetchone() != (EVIDENCE_VERSION,):
                return dict(result, state="stale")
            count, gaps = db.execute("SELECT COUNT(*), COUNT(*)-COUNT(road) FROM evidence").fetchone()
            return dict(result, state="indexed", positions=count, unassigned=gaps)
    except (OSError, sqlite3.Error):
        return dict(result, state="index_unavailable")
