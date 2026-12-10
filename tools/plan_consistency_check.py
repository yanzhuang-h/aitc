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

逐路口、逐方案输出四类不一致：

1. 时段表在用的方案，`lib/road_info.json` 里没有对应方案编号；
2. 真实阶段顺序与平台方案的 `phase` 顺序不一致——`resolve_timetable`
   会因此拒用该时段，参考/自适应回退到平台边界；
3. 真实绿时低于平台方案的 `min_pass_time`；
4. 真实绿时高于 `platform_max_pass_time`。

只读，不修改配置；输出 JSON 便于贴进排查记录。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

SAMPLE_LIMIT = 20
RULES = [("aligned", "已对齐"), ("missing_program", "方案缺失"),
         ("stage_order", "阶段顺序不一致"), ("below_min", "低于最小绿"),
         ("above_max", "高于最大绿")]


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _programs(road_info, road):
    config = road_info.get(road) or {}
    return {key: value for key, value in config.items()
            if isinstance(value, dict) and "phase" in value}


def _directions(cross_info, road, rows):
    stages = (cross_info.get(road) or {}).get("phase") or {}
    return [stages.get(str(row["stageNo"])) for row in rows]


def _non_zero(values):
    return [value for value in values if value]


def audit(schedule, plans, cross_info, road_info):
    """按"时段表在用的方案"逐项比对；同一方案跨多个时段只算一次。"""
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
            real = _directions(cross_info, road, rows)
            greens = [int(row["stageTime"]) for row in rows]
            configured = programs[program]
            phases = _non_zero(configured.get("phase") or [])
            if real != phases:
                report["stage_order"].append({"road": road, "program": program,
                                              "real": real, "configured": phases})
                continue
            minimums = _non_zero(configured.get("min_pass_time") or [])
            maximums = _non_zero(configured.get("platform_max_pass_time") or [])
            flagged = False
            for index, (phase, green) in enumerate(zip(phases, greens)):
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


def main(argv=None):
    parser = argparse.ArgumentParser(description="核对 Nacos 时段表与本地配置")
    parser.add_argument("--schedule", required=True, help="crossScheduleConfig.json")
    parser.add_argument("--plans", required=True, help="crossPlanConfig.json")
    parser.add_argument("--cross-info", default="lib/cross_info.json")
    parser.add_argument("--road-info", default="lib/road_info.json")
    parser.add_argument("--json", action="store_true", help="输出完整 JSON")
    args = parser.parse_args(argv)
    report = audit(load(args.schedule), load(args.plans),
                   load(args.cross_info), load(args.road_info))
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json
          else summarize(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
