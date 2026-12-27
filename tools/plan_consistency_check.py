"""核对 Nacos 时段表/方案与本地路口配置的一致性。

用法：

    .venv/bin/python tools/plan_consistency_check.py \
        --schedule <crossScheduleConfig.json> --plans <crossPlanConfig.json> \
        --cross-info lib/cross_info.json --road-info lib/road_info.json

`crossScheduleConfig.json` 是时段表（时刻 → "方案号_阶段数"），
`crossPlanConfig.json` 是每个方案的阶段绿时（`stageNo` + `stageTime`）。
两者合起来就是信号机本地时段表的真实绿时，由 `lib/nacos_config_sync.py`
同步、`lib/platform_timetable.py` 编译为时段快照，参考方案帧的
`phase_times` 即取自该快照。

逐路口、逐方案检查以下问题

1. 时段表在用的方案，`lib/road_info.json` 里没有对应方案编号；
2. 真实阶段顺序与平台方案的 `phase` 顺序不一致——`resolve_timetable`
   会因此拒用该时段，参考/自适应回退到平台边界；
3. 真实绿时低于平台方案的 `min_pass_time`；
4. 真实绿时高于 `platform_max_pass_time`。
5. 阶段字段或顺序号无效。

加 --no-flow-date YYYY-MM-DD 时，按所选调度的每个切换点查验平台缺流参考。
只读，不修改配置；输出 JSON 便于贴进排查记录。
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import date, datetime
import json
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SAMPLE_LIMIT = 20
RULES = [("aligned", "已对齐"), ("missing_program", "方案缺失"),
         ("invalid_stages", "阶段数据无效"), ("stage_order", "阶段顺序不一致"), ("below_min", "低于最小绿"),
         ("above_max", "高于最大绿")]


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _validate_schedule(schedule):
    for road, dispatch in schedule.items():
        if not isinstance(dispatch, dict):
            raise ValueError(f"{road} 调度配置必须是对象")
        for number, table in dispatch.items():
            if not isinstance(table, dict):
                raise ValueError(f"{road} 调度 {number} 必须是时段表对象")
            for start, token in table.items():
                if not isinstance(token, str) or not token.partition("_")[0].isdigit():
                    raise ValueError(f"{road} 调度 {number} {start} 必须使用方案号字符串")


def _programs(road_info, road):
    config = road_info.get(road) or {}
    return {key: value for key, value in config.items()
            if isinstance(value, dict) and "phase" in value}


def _non_zero(values):
    return [value for value in values if value]


def audit(schedule, plans, cross_info, road_info):
    """按"时段表在用的方案"逐项比对；同一方案跨多个时段只算一次。"""
    from lib.platform_timetable import _plan_stages

    report = {key: [] for key, _ in RULES}
    for road in sorted(schedule):
        programs = _programs(road_info, road)
        if not programs:
            continue
        used = sorted({str(token).split("_")[0] for table in schedule[road].values()
                       for token in table.values()})
        for program in used:
            if program not in programs:
                report["missing_program"].append({"road": road, "program": program})
                continue
            rows = (plans.get(road) or {}).get(program)
            if not rows:
                continue
            try:
                stages, greens = _plan_stages(rows, road, program)
            except ValueError as error:
                report["invalid_stages"].append({"road": road, "program": program, "reason": str(error)})
                continue
            mapping = (cross_info.get(road) or {}).get("phase") or {}
            real = [mapping.get(stage) for stage in stages]
            configured = programs[program]
            phases = _non_zero(configured.get("phase") or [])
            if real != phases:
                report["stage_order"].append({"road": road, "program": program,
                                              "real": real, "configured": phases})
                continue
            minimums = configured.get("min_pass_time") or []
            maximums = configured.get("platform_max_pass_time") or []
            flagged = False
            for index, (phase, green) in enumerate(zip(phases, greens)):
                if index == 0 and green == 0:
                    continue
                low = minimums[index] if index < len(minimums) else 0
                high = maximums[index] if index < len(maximums) else 0
                if low and green < low:
                    flagged = True
                    report["below_min"].append({"road": road, "program": program,
                                                "phase": phase, "real": green,
                                                "min": low})
                if high and green > high:
                    flagged = True
                    report["above_max"].append({"road": road, "program": program,
                                                "phase": phase, "real": green,
                                                "max": high})
            if not flagged:
                report["aligned"].append({"road": road, "program": program})
    report["roads"] = len({item["road"] for key, _ in RULES
                           for item in report[key]})
    return report


def summarize(report):
    lines = [f"路口 {report['roads']} 个；逐项计数："]
    lines.append("  " + "，".join(f"{label} {len(report[key])}"
                                  for key, label in RULES))
    for key, label in RULES:
        samples = report[key][:SAMPLE_LIMIT]
        if not samples:
            continue
        lines.append(f"[{label}]")
        for item in samples:
            detail = {k: v for k, v in item.items() if k != "road"}
            lines.append(f"  {item['road']} {json.dumps(detail, ensure_ascii=False)}")
        if len(report[key]) > SAMPLE_LIMIT:
            lines.append(f"  ……共 {len(report[key])} 条")
    return "\n".join(lines)


def audit_no_flow(schedule, plans, cross_info, road_info, day, *, roads=None, static_rules=None):
    """按平台实际切换点预检整口缺流的参考基准，不接入服务或执行发送。"""
    from lib.fine_turn_reference import reference_signature
    from lib.intersection_strategy import (PLATFORM_PHASE_ROAD_IDS, get_platform_scope, program_id_override,
                                           selected_schedule_id)
    from lib.platform_flow_coverage import flow_dispatch_permission
    from lib.platform_timetable import compile_timetable, match_timetable_slot

    if static_rules is None:
        from phase_check import get_intersection_result_config
        static_rules = get_intersection_result_config()
    allowed = PLATFORM_PHASE_ROAD_IDS | get_platform_scope().platform_ids
    selected = allowed if roads is None else set(roads)
    if not selected or not selected <= allowed:
        raise ValueError("仅支持已登记的平台路口")
    snapshot = compile_timetable(plans, schedule)
    rows, missing = [], []
    for road in sorted(selected):
        schedule_id = selected_schedule_id(road)
        programs, cross = road_info.get(road), cross_info.get(road)
        static = static_rules.get(road, {})
        override = program_id_override(road)
        default = str(override) if override is not None else None
        if default is not None and (not isinstance(programs, dict) or default not in programs):
            missing.append(road)
        dispatch = schedule.get(road)
        table = dispatch.get(schedule_id) if isinstance(dispatch, dict) else None
        signature = reference_signature([road, schedule_id, table, plans.get(road),
                                         cross, programs, default, static])
        issues = snapshot["issues"].get(road, {})
        compiled = {s["start"]: s for s in snapshot["roads"].get(road, [])}
        # 未配置或无效的调度也须报告。首个切换点晚于零点时，不借用前一天的方案。
        if not table or "schedule" in issues:
            table = {}
        starts = sorted(set(table) | {"00:00"})
        for start, end in zip(starts, starts[1:] + ["24:00"]):
            program = str(table[start]).partition("_")[0] if start in table else None
            slot = compiled.get(start)
            row = {"road": road, "schedule": schedule_id, "start": start, "end": end,
                   "program": program, "default_program": default, "config_sha256": signature,
                   "stage_chain": slot["stage_numbers"] if slot else None,
                   "raw_green": slot["phase_times"] if slot else None, "status": "blocked"}
            rows.append(row)
            if not slot:
                row["reason"] = issues.get(start) or issues.get("schedule") or (
                    "missing_schedule" if not table else "no_period_at_midnight")
                continue
            # 顺序号必须唯一。重复放行由现场阶段链确认，不能直接删段或推断为错配。
            if len(set(row["stage_chain"])) != len(row["stage_chain"]):
                row["warning"] = "阶段号重复，请核对现场放行顺序"
            if not isinstance(programs, dict) or not programs or not all(isinstance(p, dict) for p in programs.values()):
                row["reason"] = "invalid_road_info" if programs else "missing_road_info"
                continue
            if not isinstance(cross, dict) or not isinstance(cross.get("phase"), dict):
                row["reason"] = "missing_stage_mapping"
                continue
            row["platform_directions"] = [cross["phase"].get(n) for n in row["stage_chain"]]
            local = programs.get(program, {}).get("phase")
            row["local_directions"] = _non_zero(local) if isinstance(local, list) else None
            now = datetime.fromisoformat(f"{day}T{start}").replace(tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
            try:
                states, active = match_timetable_slot(road, programs, now, snapshot, slot, cross, static)
                proof = flow_dispatch_permission(program, states[program], {}, now,
                                                 schedule=active, static=static.get(program))
            except (KeyError, IndexError, TypeError, ValueError, NotImplementedError) as error:
                row["reason"] = str(error)
                continue
            if proof["mode"] != "reference":
                row["reason"] = proof.get("detail") or proof.get("reason", proof["mode"])
                continue
            row["checked_green"] = proof["period"]["phase_times"]
            row["status"] = "same" if row["checked_green"] == row["raw_green"] else "adjusted"
            row["bounds_program"] = active.get("bounds_program")
            row["fixed_only"] = active.get("fixed_only", False)
    counts = Counter(row["status"] for row in rows)
    return {"date": str(day), "scope": "平台切换点整口缺流基准预检，不代表已发送或执行",
            "summary": {"roads": len(selected), "slots": len(rows), "same": counts["same"],
                        "adjusted": counts["adjusted"], "blocked": counts["blocked"],
                        "missing_default_roads": missing,
                        "reasons": dict(Counter(r["reason"] for r in rows if r["status"] == "blocked"))},
            "slots": rows}


def main(argv=None):
    parser = argparse.ArgumentParser(description="核对 Nacos 时段表与本地配置")
    parser.add_argument("--schedule", required=True, help="crossScheduleConfig.json")
    parser.add_argument("--plans", required=True, help="crossPlanConfig.json")
    parser.add_argument("--cross-info", default="lib/cross_info.json")
    parser.add_argument("--road-info", default="lib/road_info.json")
    parser.add_argument("--json", action="store_true", help="输出完整 JSON")
    parser.add_argument("--no-flow-date", type=date.fromisoformat, help="按北京时间 YYYY-MM-DD 预检缺流参考")
    parser.add_argument("--roads", help="仅用于缺流预检，逗号分隔，默认所有平台路口")
    args = parser.parse_args(argv)
    if args.roads is not None and not args.no_flow_date:
        parser.error("--roads 必须与 --no-flow-date 同用")
    try:
        data = [load(path) for path in (args.schedule, args.plans, args.cross_info, args.road_info)]
        if not all(isinstance(item, dict) for item in data):
            raise ValueError("所有配置顶层必须是 JSON 对象")
        _validate_schedule(data[0])
        if args.no_flow_date:
            roads = {s.strip() for s in args.roads.split(",")} if args.roads is not None else None
            report = audit_no_flow(*data, args.no_flow_date, roads=roads)
            print(json.dumps(report if args.json else report["summary"], ensure_ascii=False, indent=2))
            return int(bool(report["summary"]["blocked"]))
    except (OSError, ValueError) as error:
        parser.error(str(error))
    report = audit(*data)
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json
          else summarize(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
