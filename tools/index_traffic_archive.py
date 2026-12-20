"""在指定日期范围离线构建交通取证索引，仅读取宿主选定的原始文件。"""

import argparse
from datetime import date, timedelta
import json
import os
from pathlib import Path

from datahub.archive import archives, daily_files
from datahub.archive_index import EVIDENCE_KINDS, build_evidence_index, index_status
from datahub.flow_index import build_index

KINDS = ("flow", *EVIDENCE_KINDS)


def main(argv=None, *, flow_only=False):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, required=True, help="首日 YYYY-MM-DD")
    parser.add_argument("--end", type=date.fromisoformat, help="末日（含），省略则只建首日")
    if not flow_only:
        parser.add_argument("--kinds", nargs="+", choices=KINDS)
        parser.add_argument("--status", action="store_true", help="只查看归档目录、索引状态与待核行数")
    args = parser.parse_args(argv)
    end = args.end or args.start
    if end < args.start:
        parser.error("末日不能早于首日")
    directory = os.getenv("AITC_ARCHIVE_INDEX_DIR")
    if flow_only:
        directory = directory or os.getenv("AITC_FLOW_INDEX_DIR")
    inspect = not flow_only and args.status
    if not directory and not inspect:
        parser.error("请指定 AITC_ARCHIVE_INDEX_DIR 或为旧 FLOW 命令指定 AITC_FLOW_INDEX_DIR")
    if not inspect:
        try:
            import sqlite3
        except ImportError:
            parser.error("当前 Python 缺少 SQLite 支持，仍可直接查询原文")
        root = Path(directory)
    kinds = ("flow",) if flow_only else args.kinds or KINDS
    flow = archives("flow") if "flow" in kinds else {}
    done = set()
    failed = False
    for offset in range((end - args.start).days + 1):
        day = (args.start + timedelta(days=offset)).isoformat()
        files = daily_files(day)
        if day in flow:
            files["flow"] = flow[day]
        if inspect:
            selected = args.kinds or files.keys()
            print(json.dumps(dict(date=day, files=[index_status(files[k], k) for k in selected])))
            continue
        for kind in kinds:
            source = files[kind]
            if not source.is_file():
                print(f"{day} 缺少 {kind.upper()} 归档")
                failed = True
                continue
            if source in done:  # 同一个 server.log 可能横跨多天
                continue
            done.add(source)
            try:
                if kind == "flow":
                    count = build_index(source, root)
                else:
                    count = build_evidence_index(source, root, kind)
            except (OSError, ValueError, sqlite3.Error) as error:
                print(f"{day} {kind} 索引失败，{error}")
                failed = True
            else:
                print(f"{day} 已索引 {count} 条 {kind.upper()}，来源 {source.name}")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
