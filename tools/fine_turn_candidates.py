"""从所选范围内的批次日志生成待回放的底数候选；仅输出到 stdout。"""
import argparse
from collections import defaultdict
from datetime import datetime
import json
from pathlib import Path
from statistics import median
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lib.control_functions.global_processors.phase_adapter import MINIMUM_TOTAL_GREEN_SECONDS
from lib.data_ANS.phase_definitions import PHASE_DIRECTION_MAP
from lib.fine_turn_reference import fine_turn_roads, reference_signature


def propose(paths, min_days):
    if min_days < 2:
        raise ValueError("长期底数需要跨日观测")
    selected = fine_turn_roads()
    groups = {}
    malformed = 0
    for path in paths:
        with Path(path).open(encoding="utf-8") as file:
            for line in file:
                _, found, payload = line.partition("flow_control {")
                if not found:
                    continue
                try:
                    row = json.loads("{" + payload)
                except json.JSONDecodeError:
                    malformed += 1
                    continue
                trace = row.get("fine_turn")
                road = row.get("cross_id")
                if (road not in selected or not trace or not row.get("success")
                        or not row.get("batch_id") or not trace.get("source_signature")
                        or trace.get("baseline_version") != "平台" or trace.get("baseline_issue")
                        or trace.get("input_issue") or trace.get("cold_start_issue")
                        or not trace.get("experience_revision")
                        or row["flow_dispatch"].get("missing_approaches")):
                    continue
                at = datetime.fromisoformat(trace["observed_at"])
                bucket = datetime.fromisoformat(trace["sample_bucket"]).strftime("%H:%M")
                key = (road, trace["source_signature"], bucket)
                group = groups.setdefault(key, (trace, defaultdict(dict)))
                for i, (phase, reason) in enumerate(zip(row["phase_names"], trace["stage_reasons"])):
                    if reason != "方向经验":
                        continue
                    targets = [trace["matched_targets"][m] for m in PHASE_DIRECTION_MAP[phase]
                               if m in trace["matched_targets"]]
                    unknown_demand = any(trace["movement_flows"].get(m, 0) > 0 and m not in trace["matched_targets"]
                                         for m in PHASE_DIRECTION_MAP[phase])
                    if targets and not unknown_demand:
                        # 每天同一半小时只留一组方向样本，采用不重叠的十分钟观测。
                        day_samples = group[1][i].setdefault(at.date(), [])
                        if all(abs((at - t).total_seconds()) >= 600 for t, _ in day_samples):
                            day_samples.append((at, max(targets)))
    roads = {}
    for (road, signature, bucket), (trace, phases) in sorted(groups.items()):
        base = trace["phase_reference"]
        candidate = list(base)
        coverage = {}
        for i, by_day in phases.items():
            if len(by_day) < min_days:
                continue
            daily = [median(v for _, v in values) for values in by_day.values()]
            # 仅接纳各日都指向基准同一侧的经验；候选仍需冻结回放和现场核验。
            if not (min(daily) > base[i] or max(daily) < base[i]):
                continue
            floor = base[i] if trace["traffic_period"] == "peak" else trace["minimums"][i]
            candidate[i] = max(floor, min(trace["maximums"][i], round(median(daily))))
            coverage[str(i)] = len(by_day)
        if candidate != base and sum(candidate) >= MINIMUM_TOTAL_GREEN_SECONDS and (
                trace.get("max_total_green") is None or sum(candidate) <= trace["max_total_green"]):
            roads.setdefault(road, {}).setdefault(signature, {})[bucket] = {
                "phase_times": candidate, "reference": base, "days_per_stage": coverage,
                "stage_numbers": trace["stage_numbers"]}
    return {"malformed_records": malformed, "status": "candidate", "version": reference_signature(roads), "roads": roads}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--min-days", type=int, required=True, help="同一时段和配置所需的独立日期数")
    parser.add_argument("logs", nargs="+", help="按时间顺序的 server.log，可输入多天")
    args = parser.parse_args()
    print(json.dumps(propose(args.logs, args.min_days), indent=2, ensure_ascii=False))
