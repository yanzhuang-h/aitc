"""生产经验补训默认处理在线学习范围内最近七个完整日的 FLOW 和 EXTEND。

在版本目录执行：
  python tools/backfill_experience.py
  python tools/backfill_experience.py --apply
  python tools/backfill_experience.py --auto --apply
  python tools/backfill_experience.py --start 2026-11-09 --end 2026-11-15 --roads tongzhou --apply

--auto 按实际文件发现今天以前的来源日。断档、缺件或待重建时报告问题并继续检查后续日期。
只补实际发现的区间。若历史止于昨天以前，单独提示最晚通过检查的来源日。
默认只预览。--apply 沿用自动日更的首尾检查，缺件、未收齐或读取失败时跳过该日。
已有次日文件时，补取事件时间落在来源日的迟到记录，共用日更去重规则。
--force 仅复查日记录。已入池后才补齐的样本须从保留基表按日期顺序重建。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path


def _dates(start: dt.date, end: dt.date):
    current = start
    while current <= end:
        yield current
        current += dt.timedelta(days=1)


def _date_range(parser, args):
    if args.start is not None or args.end is not None:
        if args.start is None or args.end is None or args.days is not None:
            parser.error("--start与--end须同时指定，不能与--days混用")
        start, end = args.start, args.end
    else:
        days = 7 if args.days is None else args.days
        if days < 1:
            parser.error("--days必须大于0")
        end = dt.date.today() - dt.timedelta(days=1)
        start = end - dt.timedelta(days=days - 1)
    if start > end:
        parser.error("起始日期不能晚于结束日期")
    return start, end


def _discover_dates(runtime, today):
    """只取实际存在的来源日。取并集才能报告单侧到档，不能给断档补造任务。"""
    paths = runtime._run_paths(today)
    days = set()
    for kind in ("flow", "extend"):
        directory = paths[kind].parent
        found = set()
        if directory.exists():
            for path in directory.iterdir():
                if not path.name.endswith(f"_{kind}.txt"):
                    continue
                try:
                    day = dt.date.fromisoformat(path.name[:10])
                except ValueError:
                    continue
                if day < today and path.name == f"{day}_{kind}.txt" and path.is_file():
                    found.add(day)
        span = f"{min(found)} ~ {max(found)}" if found else "无历史文件"
        print(f"{kind.upper()} 目录: {directory}（{span}，共{len(found)}天）")
        days.update(found)
    return sorted(days)


def _report_gaps(days):
    missing = 0
    delta = dt.timedelta(days=1)
    for left, right in zip(days, days[1:]):
        count = (right - left).days - 1
        if count:
            print(f"历史断档: {left + delta} ~ {right - delta}，共{count}天缺少 FLOW 和 EXTEND，跳过。")
            missing += count
    return missing


def _road_ids(value, root):
    from lib.intersection_strategy import PLATFORM_PHASE_ROAD_IDS
    from lib.instance_roads import TONGZHOU

    selection = value.strip().lower()
    if selection in {"online", "tongzhou"}:
        return sorted(PLATFORM_PHASE_ROAD_IDS if selection == "online" else TONGZHOU)
    if selection == "all":
        # 保留旧命令的范围；all从未表示19/49全部路口。
        overrides = root / "lib" / "plan_id_overrides.json"
        return sorted(json.loads(overrides.read_text(encoding="utf-8-sig")))
    return sorted({item.strip() for item in value.split(",") if item.strip()})


def _report_blockers(report, *, auto):
    status = str(report.get("status", ""))
    if report.get("queue_error_roads"):
        print(f"  排队记录异常，暂缓路口: {','.join(report['queue_error_roads'])}")
    missing_crosses = report.get("missing_crosses", [])
    rebuild_roads = report.get("rebuild_required_roads", [])
    unverified = report.get("unverified_history_roads", [])
    if unverified:
        print(f"  旧日记录无配置指纹，新出现的样本未写入，需核对历史配置: {','.join(unverified)}")
    if auto and report.get("historical_config_unverified"):
        print("  原始日志缺失，无法核实历史采样配置，请恢复来源文件后复核。")
    if rebuild_roads:
        print(f"  需要顺序重建的路口: {','.join(rebuild_roads)}")
        print("  请从受影响日期之前的基表和样本池副本按日期顺序重建，--force 不会补入这些样本。")
    if missing_crosses:
        print(f"  跳过缺配置路口: {','.join(missing_crosses)}")
    if auto and (unverified or report.get("historical_config_unverified")):
        return True
    return status.startswith("skipped") or bool(missing_crosses or rebuild_roads or report.get("queue_error_roads"))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="按日期区间补跑在线经验池（默认最近7个完整日）")
    parser.add_argument("--root", default=".", help="版本目录，配置相对路径以此为基准")
    parser.add_argument("--auto", action="store_true", help="按 FLOW 和 EXTEND 日志自动查找今天以前的所有来源日")
    parser.add_argument("--start", type=dt.date.fromisoformat, help="起始日期 YYYY-MM-DD")
    parser.add_argument("--end", type=dt.date.fromisoformat, help="结束日期 YYYY-MM-DD")
    parser.add_argument("--days", type=int, help="最近完整天数，默认7，不含当天")
    parser.add_argument("--roads", default="online",
                        help="online=全部已登记的在线经验路口，tongzhou=通州平台路口，或逗号分隔ID；all保留旧登记范围")
    parser.add_argument("--min-samples", type=int, default=30, help="最小样本数，正式补训保持默认30")
    parser.add_argument("--force", action="store_true", help="锁内复查日记录，已入池样本仍去重")
    parser.add_argument("--apply", action="store_true", help="实际执行（默认只预览）")
    args = parser.parse_args(argv)
    if args.auto:
        if any(value is not None for value in (args.start, args.end, args.days)):
            parser.error("--auto 不能与 --days、--start 或 --end 混用")
    else:
        start, end = _date_range(parser, args)
        days = _dates(start, end)
    if args.min_samples < 1:
        parser.error("--min-samples必须大于0")

    root = Path(args.root).resolve()
    os.chdir(root)
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from app.config import ExperienceReleaseSettings, _load_dotenv

    _load_dotenv(root / ".env")
    roads = _road_ids(args.roads, root)
    if not roads:
        parser.error("路口范围不能为空")
    os.environ["AITC_EXPERIENCE_POOL_ROADS"] = ",".join(roads)
    os.environ["AITC_EXPERIENCE_TABLE_UPDATE_ROADS"] = ",".join(roads)
    os.environ["AITC_EXPERIENCE_POOL_MIN_SAMPLES"] = str(args.min_samples)

    from lib.data_ANS import experience_runtime as runtime
    from lib.data_ANS.experience_reader import runtime_experience_path
    from lib.intersection_strategy import PLATFORM_PHASE_ROAD_IDS
    from lib.instance_roads import TONGZHOU

    table = runtime.published_experience_path()
    read_table = runtime_experience_path()
    selected = set(roads)
    other_platform_roads = PLATFORM_PHASE_ROAD_IDS - TONGZHOU
    print(f"路口: {','.join(roads)}")
    print(f"范围: 共{len(roads)}个，通州{len(selected & TONGZHOU)}个，"
          f"其他平台路口{len(selected & other_platform_roads)}个，"
          f"其他路口{len(selected - TONGZHOU - other_platform_roads)}个")
    skipped = False
    if args.auto:
        started = time.monotonic()
        today = dt.date.today()
        try:
            days = _discover_dates(runtime, today)
        except OSError as exc:
            print(f"读取历史日志目录失败: {exc}")
            return 1
        if not days:
            print("未找到今天以前的 FLOW 或 EXTEND 历史文件，无法补训。")
            return 1
        start, end = days[0], days[-1]
        print(f"历史来源日: 最早 {start}，最晚 {end}，共{len(days)}天，不含今天及未来日期。")
        skipped = bool(_report_gaps(days))
        available = 0
        latest_available = None
    print(f"日期: {start} ~ {end}，最小样本: {args.min_samples}")
    print(f"发布运行表: {table}")
    print(f"版本清单: {ExperienceReleaseSettings().active_manifest_path}")
    if read_table != table:
        print(f"注意：分配器实际读取另一份表: {read_table}")

    source_issue_labels = {"missing": "缺文件", "incomplete": "未收齐", "unreadable": "无法读取"}
    for index, day in enumerate(days, 1):
        paths = runtime._run_paths(day)
        previous = runtime._existing_terminal_manifest(paths, target_road_ids=roads)
        reuse = previous and not args.force and previous["status"] != "skipped_missing_source_data"
        # 自动扫描即使能复用旧记录，也要报告当前缺件或截断的来源日。
        pending = runtime._source_pair_status(paths, day) if args.auto or not reuse else None
        input_check = "复用已有日记录" if reuse else "通过首尾检查"
        if reuse and previous.get("historical_config_unverified"):
            input_check = "仅能复用历史结果，原始日志缺失，未核验当时配置"
        if pending:
            details = "、".join(
                f"{'/'.join(pending[key]).upper()} {label}"
                for key, label in source_issue_labels.items() if key in pending
            )
            input_check = f"待收齐（{details}）"
        progress = f"[{index}/{len(days)}] " if args.auto else ""
        print(f"{progress}[{day}] 自动补跑预检={input_check} "
              f"记录={previous.get('status') if previous else '待检查'}", flush=args.auto)
        if pending:
            if args.apply or args.auto:
                skipped = True
                print("  本日未处理，补齐 FLOW 和 EXTEND 后再执行。")
            continue
        if args.auto:
            available += 1
            latest_available = day
        if not args.apply:
            if args.auto and previous:
                skipped |= _report_blockers(previous, auto=True)
            continue
        day_started = time.monotonic()
        report = runtime.run_experience_pool_day(day, recheck=args.force)
        status = str(report.get("status", ""))
        outcome = runtime._run_execution_summary(report)
        if args.auto:
            outcome_status = outcome.get("status", status)
            label = runtime._CATCHUP_PROGRESS_LABELS.get(outcome_status, outcome_status)
            print(f"  {label}，本日耗时 {time.monotonic() - day_started:.1f} 秒", flush=True)
        if status == "waiting_stable_learning_configuration":
            skipped = True
            print("  扫描期间采样配置有变化，未写入经验，请使用稳定配置重试。")
            continue
        if status == "waiting_complete_source_pair":
            skipped = True
            if "queue" in report.get("missing", []):
                print("  来源日曾用到的 QUEUE 文件缺失，请恢复后重试。")
            elif "queue" in report.get("incomplete", []):
                print("  来源日 QUEUE 文件比上次读取时更短，请核对完整性后重试。")
            elif "queue" in report.get("unreadable", []):
                print("  QUEUE 记录有异常，请核对后重试。")
            elif report.get("next_day_input"):
                for kind, item in report["next_day_input"].items():
                    if item["status"] == "unreadable":
                        print(f"  次日 {kind.upper()} {item['error']}，本日暂缓，核对后重试。")
            else:
                print("  锁内复查发现日志未收齐，本日未处理。")
            continue
        skipped |= _report_blockers(report, auto=args.auto)
        if report.get("source_day_changed") and not report.get("report_reused"):
            print(f"  来源日补档，已复核: {','.join(report['source_day_changed']).upper()}")
        if report.get("learning_input_changed") and not report.get("report_reused"):
            print(f"  采样配置变更，已复核: {','.join(report['learning_input_changed'])}")
        missing_lanes = [road for road, item in report.get("learning_coverage", {}).items()
                         if road in selected and item["status"] == "missing_lane_mapping"]
        if missing_lanes:
            print(f"  检测器已登记但对应车道均缺映射，无法采样: {','.join(missing_lanes)}")
        print(f"  status={outcome.get('status', status)} candidates={report.get('candidate_count', 0)} "
              f"table_updated={outcome.get('table_updated', False)}")
        if report.get("next_day_input") and not report.get("report_reused"):
            if report.get("next_day_changed"):
                print(f"  次日归档变化，已重新取证: {','.join(report['next_day_changed'])}")
            counts = "，".join(
                f"{kind.upper()} {item['matched']} 条（异常 {item['invalid']}）"
                if item["status"] == "scanned" else f"{kind.upper()} 缺档"
                for kind, item in report["next_day_input"].items()
            )
            print(f"  次日日志匹配（清洗前）: {counts}")
            if report.get("single_tail_only_lane_windows"):
                print(f"  仅各次绿末一辆的车道窗口: {report['single_tail_only_lane_windows']}，"
                      "见 normalization_report.json 的 capacity_lane_windows，需核对供数。")
        for kind, item in report.get("next_day_input", {}).items():
            if item.get("deferred_tail_bytes"):
                print(f"  次日 {kind.upper()} 末行未写完，暂缓 {item['deferred_tail_bytes']} 字节，"
                      "文件变化后下次任务自动复查。")
        if paths["run_manifest"].is_file():
            print(f"  已有日记录: {paths['run_manifest']}")

    if args.auto:
        print(f"自动扫描完成，{len(days)}个来源日中{available}天通过首尾检查，合计耗时 {time.monotonic() - started:.1f} 秒。")
        yesterday = today - dt.timedelta(days=1)
        if latest_available is None:
            print("无可用的完整来源日，请核对 FLOW 和 EXTEND 文件。")
        elif latest_available < yesterday:
            print(f"注意：通过首尾检查的最晚来源日为 {latest_available}，未覆盖昨天 {yesterday}，请核对日志截止日。")
    if args.apply:
        data = json.loads(table.read_text(encoding="utf-8-sig")) if table.is_file() else {}
        print(f"经验表: {table}（{len(data)}个路口）")
        print(f"本次路口已收录: {[road for road in roads if road in data]}")
    else:
        print("预览完成；正式执行加--apply")
    return 1 if skipped else 0


if __name__ == "__main__":
    raise SystemExit(main())
