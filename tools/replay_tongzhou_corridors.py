"""Report historical evidence gaps and run clearly labelled synthetic green-wave comparisons."""

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
import json
from pathlib import Path
from statistics import median

from control.synergy.green_wave import load_corridor
from tools.compare_green_wave import compare_batches


SHANGHAI = timezone(timedelta(hours=8))
CORRIDORS = {
    "chunming-west-northbound": (("2706149", "2706150", "2706151"), "D"),
    "hongan-eastbound": (("1700545", "1700450", "1700449"), "L"),
}
EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "tongzhou_coordination"


def _rows(path, identifiers):
    with path.open("rb") as source:
        for row in source:
            if any(identifier in row for identifier in identifiers):
                yield json.loads(row)


def _source(root, day, kind):
    name = f"flow_time_allocator_{day}.jsonl" if kind == "shadow" else f"{day}_{kind}.txt"
    legacy = root / f"{day.month}.{day.day}" / name
    return legacy if legacy.is_file() else root / "logs_data" / kind / name


def _interval(day, start, end):
    if start >= end or start.tzinfo is not None or end.tzinfo is not None:
        raise ValueError("需指定同一北京时间日期内的有效时段")
    return tuple(int(datetime.combine(day, clock, SHANGHAI).timestamp() * 1000)
                 for clock in (start, end))


def _flow_stats(path, detectors, road_ids, start, end):
    vehicles = defaultdict(set)
    for row in _rows(path, tuple(detector.encode() for detector in detectors)):
        road = detectors.get(str(row.get("jtll_ddbh")))
        plate = row.get("ycsb_cthphm")
        if not road or not isinstance(plate, str) or len(plate) < 7:
            continue
        try:
            stamp = int(row["ts"])
            confidence = float(row["ycsb_cpzxd"])
        except (KeyError, ValueError, TypeError):
            continue
        if start <= stamp < end + 150_000 and confidence >= 0.8:
            vehicles[plate].add((stamp, road))

    links = {link: [] for link in zip(road_ids, road_ids[1:])}
    for events in vehicles.values():
        ordered = sorted(events)
        for (stamp, road), (next_stamp, next_road) in zip(ordered, ordered[1:]):
            duration = next_stamp - stamp
            link = (road, next_road)
            if stamp < end and link in links and 8_000 <= duration <= 150_000:
                links[link].append(duration / 1000)
    result = []
    for (upstream, downstream), samples in links.items():
        samples.sort()
        result.append({
            "upstream": upstream, "downstream": downstream, "samples": len(samples),
            "p10_seconds": round(samples[(len(samples) - 1) // 10], 1) if samples else None,
            "median_seconds": round(median(samples), 1) if samples else None,
            "p90_seconds": round(samples[9 * (len(samples) - 1) // 10], 1) if samples else None,
        })
    return result


def historical_report(root, day, start, end, cross_info):
    start_ms, end_ms = _interval(day, start, end)
    sources = {kind: _source(root, day, kind) for kind in ("flow", "extend", "send", "shadow")}
    all_roads = {road for roads, _ in CORRIDORS.values() for road in roads}
    encoded = tuple(road.encode() for road in all_roads)
    feedback = defaultdict(dict)
    for row in _rows(sources["extend"], encoded):
        road, stamp = str(row.get("CrossId")), row.get("time")
        if road not in all_roads or not str(stamp).isdigit():
            continue
        stamp = int(stamp)
        if start_ms - 30_000 < stamp < end_ms:
            feedback[road].setdefault(stamp, set()).add(
                (str(row.get("curStageNo") or ""), str(row.get("stagePlanNo") or "")))
    times = {road: sorted(feedback[road]) for road in all_roads}

    sent = defaultdict(dict)
    conflicts = defaultdict(set)
    for row in _rows(sources["send"], encoded):
        frame = row.get("additional", {}).get("tlLogic", {})
        road, batch = str(frame.get("id")), row.get("AITC_DECISION_BATCH_ID")
        stamp = row.get("AITC_SYS_TS")
        if road not in all_roads or not batch or type(stamp) is not int:
            continue
        record = (stamp * 1000, str(frame.get("programID")),
                  tuple(phase["duration"] for phase in frame["phase"]))
        if start_ms <= record[0] < end_ms:
            if road in sent[batch] and sent[batch][road][1:] != record[1:]:
                conflicts[batch].add(road)
            sent[batch][road] = min(sent[batch].get(road, record), record)

    shadow = None
    if sources["shadow"].is_file():
        shadow = defaultdict(Counter)
        for row in _rows(sources["shadow"], encoded):
            road = str(row.get("road_id"))
            if road not in all_roads:
                continue
            stamp = datetime.fromisoformat(row["observed_at"]).timestamp() * 1000
            if start_ms <= stamp < end_ms:
                shadow[road][str(row.get("cycle_status") or "unknown")] += 1

    reports = {}
    for corridor, (roads, approach) in CORRIDORS.items():
        detectors = {detector: road for road in roads
                     for detector, direction in cross_info[road]["jtll_ddbh"].items()
                     if direction == approach}
        blockers = {road: Counter() for road in roads}
        totals = Counter()
        matched = 0
        for batch, frames in sent.items():
            if not all(road in frames for road in roads):
                continue
            matched += 1
            if not conflicts[batch].intersection(roads):
                totals[tuple(sum(frames[road][2]) for road in roads)] += 1
            cutoff = min(frames[road][0] for road in roads)
            for road in roads:
                reasons = blockers[road]
                if road in conflicts[batch]:
                    reasons["conflicting_sent_plan"] += 1
                reasons["candidate_snapshot_unavailable"] += 1
                index = bisect_right(times[road], cutoff) - 1
                if index < 0:
                    reasons["feedback_missing"] += 1
                    continue
                observed_at = times[road][index]
                observations = feedback[road][observed_at]
                if cutoff - observed_at >= 30_000:
                    reasons["feedback_stale"] += 1
                elif len(observations) != 1:
                    reasons["feedback_conflicting"] += 1
                elif not next(iter(observations))[1]:
                    reasons["feedback_program_missing"] += 1
        reports[corridor] = {
            "roads": list(roads),
            "matched_travel": _flow_stats(sources["flow"], detectors, roads, start_ms, end_ms),
            "matched_send_batches": matched,
            "sent_green_sums": [{"seconds": vector, "batches": count}
                                for vector, count in totals.most_common()],
            "evidence_gaps_by_road": blockers,
            "cycle_diagnostics": {road: shadow[road] for road in roads} if shadow is not None else None,
            "status": "skipped",
            "reason": "candidate_snapshot_unavailable" if matched else "no_matching_send_batches",
            "before_bandwidth_seconds": None,
            "bandwidth_seconds": None,
        }
    return {"source": "historical", "day": day.isoformat(), "start": start.isoformat(),
            "end": end.isoformat(), "corridors": reports}


def synthetic_report():
    sample = json.loads((EXAMPLE / "input.json").read_text(encoding="utf-8"))
    template = load_corridor(EXAMPLE / "corridor.json")
    reports = {}
    for corridor_id, (roads, _) in CORRIDORS.items():
        corridor = replace(template, corridor_id=corridor_id, config_version="synthetic-example-v1",
                           roads=tuple(replace(road, road_id=key)
                                       for road, key in zip(template.roads, roads, strict=True)))
        batches = [{**batch, "roads": dict(zip(roads, (batch["roads"][key] for key in ("A", "B", "C")),
                                               strict=True))} for batch in sample.values()]
        starts = {sample["normal"]["batch_id"]: dict(zip(roads, (10, 60, 70), strict=True))}
        reports[corridor_id] = compare_batches(batches, [corridor], replay_starts=starts)["results"]
    return {"source": "synthetic", "corridors": reports}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, help="共享目录。省略时只跑模拟样例。")
    parser.add_argument("--date", default="2026-12-15", type=date.fromisoformat)
    parser.add_argument("--start", default="10:00", type=time.fromisoformat)
    parser.add_argument("--end", default="12:00", type=time.fromisoformat)
    parser.add_argument("--cross-info", type=Path, default=EXAMPLE.parents[1] / "lib" / "cross_info.json")
    args = parser.parse_args(argv)
    report = {"synthetic": synthetic_report()}
    if args.data_root:
        cross_info = json.loads(args.cross_info.read_text(encoding="utf-8"))
        report["historical"] = historical_report(args.data_root, args.date, args.start, args.end, cross_info)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
