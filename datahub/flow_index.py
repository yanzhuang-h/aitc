"""FLOW 事件时间、接收标识及原文行号索引。"""

import json
import os
from pathlib import Path
from typing import BinaryIO

# 历史索引和诊断仍按原路径导入，调用方全部迁移后再收口。
from contracts.observation import FLOW_ID
from .archive_index import MAX_BYTES, MAX_HITS, build_positions, lookup_positions


def _positions(stream: BinaryIO):
    offset = 0
    for number, line in enumerate(stream, 1):
        if line.strip():
            try:
                row = json.loads(line)
                stamp = int(row["ts"])
                if not -(2**63) <= stamp < 2**63:
                    raise ValueError()
            except (KeyError, TypeError, ValueError, OverflowError):
                # 不能跳过坏行建出表面完整的索引，否则历史缺证会被误报为零条。
                raise ValueError(f"第 {number} 行无法解析 FLOW 或 ts") from None
            identifier = row.get("AITC_FLOW_ID")
            if not isinstance(identifier, str) or not FLOW_ID.fullmatch(identifier):
                identifier = None
            yield number, offset, stamp, identifier
        offset += len(line)


def _populate(db, stream):
    db.execute(
        "CREATE TABLE flow(line_no INTEGER PRIMARY KEY, pos INTEGER NOT NULL, "
        "event_ms INTEGER NOT NULL, observation_id TEXT)"
    )
    count = db.executemany("INSERT INTO flow VALUES (?,?,?,?)", _positions(stream)).rowcount
    db.execute("CREATE INDEX event ON flow(event_ms)")
    db.execute("CREATE INDEX obs ON flow(observation_id) WHERE observation_id IS NOT NULL")
    return count


def build_index(source: Path, index_dir: Path) -> int:
    return build_positions(source, index_dir, _populate)


def indexed_lines(
    source: Path, lookup: tuple[int, int] | int | str
) -> list[tuple[int, bytes]] | None:
    """按 [起始毫秒, 结束毫秒)、物理行号或接收标识查原文。None 表示必须全扫。"""
    if isinstance(lookup, tuple):
        where, args = "event_ms >= ? AND event_ms < ?", lookup
    elif isinstance(lookup, int):
        where, args = "line_no = ?", (lookup,)
    else:
        where, args = "observation_id = ?", (lookup,)
    return lookup_positions(
        source,
        os.getenv("AITC_ARCHIVE_INDEX_DIR") or os.getenv("AITC_FLOW_INDEX_DIR"),
        f"SELECT line_no, pos FROM flow WHERE {where} ORDER BY line_no LIMIT ?",
        args,
        max_hits=MAX_HITS,
        max_bytes=MAX_BYTES,
    )
