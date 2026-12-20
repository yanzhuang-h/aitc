"""离线对照经验日更取整时机。只读指定副本，打印汇总，不连接运行服务或发布。"""

import argparse
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import re

from lib.data_ANS.experience_precision import compare_precision
from lib.data_ANS.experience_release import _canonical_hash


def _read(path):
    return json.loads(path.read_bytes())


def _releases(root, start, through):
    last_hash = None
    for offset in range((through - start).days + 1):
        day = (start + timedelta(days=offset)).isoformat()
        report = _read(root / "experience_pool" / "runs" / f"{day}.json")
        release = report.get("release") or {}
        identifier = release.get("release_id", "")
        if (
            report["source_date"] != day or release.get("activated") is not True
            or release["source_metadata"]["source_date"] != day
            or not re.fullmatch(r"experience_\d{8}T\d{6}Z_[a-f0-9]{12}", identifier)
        ):
            raise ValueError(f"{day} 无可核对的已激活日更记录")
        previous = _read(root / "experience_versions" / f"{identifier}_previous.json")
        current = _read(root / "experience_versions" / f"{identifier}.json")
        if (
            _canonical_hash(previous) != release["previous_sha256"]
            or _canonical_hash(current) != release["active_sha256"]
            or (last_hash is not None and last_hash != release["previous_sha256"])
        ):
            raise ValueError(f"{day} 版本校验失败或发布链不连续")
        last_hash = release["active_sha256"]
        timestamp = datetime.fromisoformat(release["created_at_utc"])
        if timestamp.tzinfo is None:
            raise ValueError(f"{day} 发布时刻缺少时区")
        yield day, timestamp, previous, current


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="含 experience_pool 和 experience_versions 的副本")
    parser.add_argument("--start", type=date.fromisoformat, required=True, help="日更数据起日")
    parser.add_argument("--through", type=date.fromisoformat, required=True, help="日更数据末日（含）")
    parser.add_argument("--evaluate-through", type=date.fromisoformat, required=True, help="留出数据末日（含）")
    parser.add_argument("--road", action="append", help="仅对照指定路口，可重复")
    args = parser.parse_args()
    try:
        pool = _read(args.root / "experience_pool" / "online_experience_samples.json")
        report = compare_precision(
            pool, _releases(args.root, args.start, args.through), args.evaluate_through, args.road
        )
    except (OSError, KeyError, ValueError) as exc:
        parser.error(str(exc))
    report.update(source_start=args.start.isoformat(), source_end=args.through.isoformat())
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
