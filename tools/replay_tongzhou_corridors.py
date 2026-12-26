"""Report historical evidence gaps and run clearly labelled synthetic green-wave comparisons."""

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
import json
import math
from pathlib import Path
import re
from statistics import median
from tempfile import TemporaryDirectory

from control.synergy.green_wave import load_corridor
from datahub import daily_package
from datahub.archive import day_snapshot, diagnostic_root, filtered_records, first_file
from datahub.coordination_input import _stage_feedback
from datahub.flow_index import indexed_lines
from infra.logging import plan_fingerprint
from infra.send_evidence import sent_timestamp, socket_timestamp
from tools.check_online_learning import _time
from tools.compare_green_wave import compare_batches
from tools.daily_logs import travel_confident
from tools.daily_sources import _checked


SHANGHAI = timezone(timedelta(hours=8))
CORRIDORS = {
    "chunming-west-northbound": (("2706149", "2706150", "2706151"), "D"),
    "hongan-eastbound": (("1700545", "1700450", "1700449"), "L"),
}
CYCLE_STATES = {"cycle_patterns_unconfigured", "extend_data_empty", "no_complete_stable_cycle",
                "complete_cycle_segment_selected"}
EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "tongzhou_coordination"


def _source(root, day, kind, manifest):
    name = f"flow_time_allocator_{day}.jsonl" if kind == "shadow" else f"{day}_{kind}.txt"
    if manifest is not None:
        if f"segments/flat/{name}" in manifest["files"]:
            raise ValueError(f"{kind} 有多份日志来源，无法唯一核对")
        return root / name
    folder = diagnostic_root(day.isoformat(), archive=root)
    return _checked(first_file(folder / kind / name, folder / name, root / "logs_data" / kind / name))


def _interval(day, start, end):
    if start >= end or start.tzinfo is not None or end.tzinfo is not None:
        raise ValueError("需指定同一北京时间日期内的有效时段")
    return tuple(int(datetime.combine(day, clock, SHANGHAI).timestamp() * 1000)
                 for clock in (start, end))


def _rows(path, field, identifiers, audit, *, lines=None):
    # 大日志先按原始编号粗筛，目标行仍由归档解析器精确匹配字段、记录读取或解析异常。
    def candidates():
        ids = tuple(k.encode() for k in identifiers)
        with path.open("rb") as stream:
            for n, line in enumerate(stream, 1):
                if not line.rstrip().endswith(b"}") or any(key in line for key in ids):
                    yield n, line

    return filtered_records(path, field, identifiers, audit=audit,
                            lines=candidates() if lines is None else lines)


def _vehicles(path, cross_info, start, end, audit, manifest):
    """一次扫描两条走廊，只保留目标进口时间窗内的匹配键。"""
    # 必须先按全部路口、全部进口核对归属，再按走廊方向筛选。
    owners = Counter(detector for entry in cross_info.values()
                     if isinstance(entry, dict) and isinstance(entry.get("jtll_ddbh"), dict)
                     for detector in entry["jtll_ddbh"])
    detectors, ambiguous = {}, set()
    for key, (roads, approach) in CORRIDORS.items():
        for road in roads:
            for detector, direction in cross_info.get(road, {}).get("jtll_ddbh", {}).items():
                if direction != approach:
                    continue
                if owners[detector] != 1:
                    ambiguous.add(road)
                    continue
                detectors[detector] = (key, road)
    audit["ambiguous_approaches"] = sorted(ambiguous)
    configured = {road for _, road in detectors.values()}
    audit["missing_approaches"] = sorted(
        road for roads, _ in CORRIDORS.values() for road in roads if road not in configured
    )

    vehicles = defaultdict(lambda: defaultdict(set))
    unlinked = Counter()
    if manifest is not None:
        meta = manifest.get("logs", {}).get("files", {}).get(path.name, {})
        sealed_ids = meta.get("travel_id_format") == "day-ordinal-v1"
        pattern = re.compile(f"{manifest['day']}/[1-9][0-9]*")
    lines = indexed_lines(path, (start, end + 150_000))
    for row in _rows(path, "jtll_ddbh", detectors, audit=audit, lines=lines):
        target = detectors.get(str(row.get("jtll_ddbh")))
        if not target:
            continue
        try:
            stamp = int(row["ts"])
            if not start <= stamp < end + 150_000:
                continue
            # 已校验日包只用同日匿名编号。旧原始日志仍在进程内匹配，报告不包含标识。
            if manifest is not None:
                identity = row.get("AITC_TRAVEL_ID")
                if not sealed_ids or not isinstance(identity, str) or not pattern.fullmatch(identity):
                    unlinked[target[0]] += 1
                    continue
            else:
                identity = row.get("ycsb_cthphm")
                if not isinstance(identity, str) or len(identity.strip()) < 7 or identity.strip().upper() == "UNKNOWN":
                    unlinked[target[0]] += 1
                    continue
            if not travel_confident(row["ycsb_cpzxd"]):
                unlinked[target[0]] += 1
                continue
        except (KeyError, ValueError, TypeError, OverflowError):
            audit["invalid_lines"] += 1
            continue
        corridor, road = target
        vehicles[corridor][identity].add((stamp, road))
    audit["unlinked_records"] = unlinked
    return vehicles


def _flow_stats(vehicles, road_ids, end):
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


def _package_config(root, manifest, start_ms, end_ms):
    # 取首口出发窗口及最多 150 秒的下游跟踪时间。区间内映射发生变化时禁止套用最后一版。
    points = manifest["timeline"]
    selected = [point for i, point in enumerate(points)
                if point["at_ns"] < (end_ms + 150_000) * 10**6
                and (i + 1 == len(points) or points[i + 1]["at_ns"] > start_ms * 10**6)]
    path = day_snapshot(root, {**manifest, "timeline": selected}, "config", "lib/cross_info.json")
    return path, list(dict.fromkeys(p["config_id"] for p in selected))


def historical_report(root, day, start, end, cross_info=None):
    """旧目录兼容传入映射或路径。日包总是校验并读取内部版本。"""
    root = Path(root).absolute()
    if root.is_dir() and (root / str(day)).is_dir():
        root = root / str(day)
    if re.fullmatch(r"\d{4}-\d\d-\d\d", root.name) and root.name != str(day):
        raise ValueError("目录日期与回放日期不符")
    if not root.exists() or root.resolve() != root:
        raise ValueError("归档路径缺失、含链接或越界")
    # 旧共享归档也可能有整盘 SHA256SUMS 或配置版本库。仅识别明确的 logs_data 布局，
    # 不让残缺的日期包退回本机配置，亦不跨目录补齐它的文件。
    if (root.name != str(day) and not (root / "manifest.json").exists()
            and not (root / "manifest.json").is_symlink() and not (root / "releases").exists()
            and (root / "logs_data").is_dir() and not (root / f"{day}.tar.gz").exists()
            and any((root / k).exists() for k in ("SHA256SUMS", "config_versions"))):
        root = _checked(root / "logs_data")
    sealed = any((root / k).exists() or (root / k).is_symlink()
                 for k in ("manifest.json", "SHA256SUMS", "config_versions", "releases"))
    packages = [root] if root.is_file() else list(root.glob("*.tar.gz"))
    if packages:
        if len(packages) != 1 or packages[0].name != f"{day}.tar.gz" or sealed:
            raise ValueError("日包日期不符或来源不唯一")
        with TemporaryDirectory() as temp:
            folder = daily_package.unpack(packages[0], Path(temp))
            # unpack 已校验内容与引用，临时目录仅供本次使用。
            return _report(folder, day, start, end, cross_info, json.loads((folder / "manifest.json").read_bytes()))
    return _report(root, day, start, end, cross_info, daily_package.verify(root, str(day)) if sealed else None)


def _report(root, day, start, end, cross_info, manifest):
    start_ms, end_ms = _interval(day, start, end)
    config = {"source": "provided" if cross_info is not None else "repository_baseline"}
    if manifest is not None:
        path, ids = _package_config(root, manifest, start_ms, end_ms)
        config = {"source": "daily_package", "config_ids": ids, "package_status": manifest["status"]}
        if path is None:
            config["reason"] = "missing_or_changing_cross_info"
            cross_info = {}
        else:
            mapping = json.loads(path.read_bytes())
            if cross_info is not None:
                supplied = json.loads(cross_info.read_bytes()) if isinstance(cross_info, Path) else cross_info
                if supplied != mapping:
                    raise ValueError("外部 cross_info 与日包映射不一致")
            cross_info = mapping
    else:
        if cross_info is None:
            cross_info = EXAMPLE.parents[1] / "lib" / "cross_info.json"
        if isinstance(cross_info, Path):
            cross_info = json.loads(cross_info.read_bytes())
    sources = {kind: _source(root, day, kind, manifest) for kind in ("flow", "extend", "send", "shadow")}
    all_roads = {road for roads, _ in CORRIDORS.values() for road in roads}
    audit = {kind: {} for kind in sources}
    feedback = defaultdict(lambda: defaultdict(list))
    for row in _rows(sources["extend"], "CrossId", all_roads, audit=audit["extend"]):
        road, stamp = str(row.get("CrossId")), str(row.get("time"))
        if not (stamp.isascii() and stamp.isdecimal() and len(stamp) == 13):
            audit["extend"]["invalid_lines"] += 1
            continue
        stamp = int(stamp)
        if road in all_roads and start_ms - 30_000 <= stamp < end_ms:
            feedback[road][stamp].append({k: row.get(k) for k in ("time", "curStageNo", "stagePlanNo")})
    times = {road: sorted(feedback[road]) for road in all_roads}

    sent = defaultdict(dict)
    conflicts = defaultdict(set)
    clocks = Counter()
    for row in _rows(sources["send"], "id", all_roads, audit=audit["send"]):
        payload = row.get("additional")
        frame = payload.get("tlLogic") if isinstance(payload, dict) else None
        if not isinstance(frame, dict):
            audit["send"]["invalid_lines"] += 1
            continue
        if str(frame.get("id")) not in all_roads:
            continue
        road, batch = str(frame["id"]), row.get("AITC_DECISION_BATCH_ID")
        stamp = sent_timestamp(row)
        phases = frame.get("phase")
        if (type(stamp) not in (int, float) or not math.isfinite(stamp)
                or not isinstance(phases, list) or not phases
                or not all(isinstance(p, dict) and type(p.get("duration")) in (int, float)
                           and math.isfinite(p["duration"]) and p["duration"] >= 0 for p in phases)):
            audit["send"]["invalid_lines"] += 1
            continue
        stamp_ms = round(stamp * 1000)
        if not start_ms <= stamp_ms < end_ms:
            continue
        clocks["socket_completed" if socket_timestamp(row) else "log_recorded"] += 1
        if not isinstance(batch, str) or not batch.strip():
            audit["send"]["missing_batch_id"] = audit["send"].get("missing_batch_id", 0) + 1
            continue
        record = (stamp_ms, plan_fingerprint(frame), tuple(p["duration"] for p in phases))
        if road in sent[batch] and sent[batch][road][1] != record[1]:
            conflicts[batch].add(road)
        sent[batch][road] = min(sent[batch].get(road, record), record)

    shadow = defaultdict(Counter)
    shadow_batches = defaultdict(set)
    for row in _rows(sources["shadow"], "road_id", all_roads, audit=audit["shadow"]):
        road = str(row.get("road_id"))
        try:
            stamp = _time(row.get("observed_at")).timestamp() * 1000
        except (TypeError, ValueError, OverflowError, OSError):
            audit["shadow"]["invalid_lines"] += 1
            continue
        if road in all_roads and start_ms <= stamp < end_ms:
            status = row.get("cycle_status")
            shadow[road][status if isinstance(status, str) and status in CYCLE_STATES else "unknown"] += 1
            if isinstance(row.get("batch_id"), str):
                shadow_batches[road].add(row["batch_id"])

    vehicles = _vehicles(sources["flow"], cross_info, start_ms, end_ms, audit["flow"], manifest)
    reports = {}
    for corridor, (roads, _) in CORRIDORS.items():
        blockers = {road: Counter() for road in roads}
        totals = Counter()
        matched = set()
        for batch, frames in sent.items():
            if not all(road in frames for road in roads):
                continue
            matched.add(batch)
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
                observations = feedback[road][times[road][index]]
                latest = _stage_feedback({0: observations}, cutoff, 30_000)
                status = latest["status"]
                if status != "observed":
                    reason = "stage_unknown" if status in ("unknown_stage", "missing") else status
                    reasons["feedback_" + reason] += 1
                elif not latest["history"][-1]["program"]:
                    reasons["feedback_program_missing"] += 1
        send_ok = audit["send"]["state"] == "read_ok" and not audit["send"].get("missing_batch_id")
        shadow_ok = audit["shadow"]["state"] == "read_ok"
        missing = sorted(set(roads).intersection(audit["flow"]["missing_approaches"]))
        gap = None
        if missing:
            gap = config.get("reason", "missing_approaches")
        elif audit["flow"]["state"] != "read_ok":
            gap = audit["flow"]["state"]
        elif not vehicles[corridor] and audit["flow"]["unlinked_records"][corridor]:
            gap = "vehicle_identity_unavailable"
        reports[corridor] = {
            "roads": list(roads),
            "matched_travel": _flow_stats(vehicles[corridor], roads, end_ms) if not gap else None,
            "travel_gap": gap,
            "matched_send_batches": len(matched) if matched or send_ok else None,
            "sent_green_sums": [{"seconds": vector, "batches": count}
                                for vector, count in totals.most_common()],
            "evidence_gaps_by_road": blockers,
            "cycle_diagnostics": {road: shadow[road] for road in roads} if shadow or shadow_ok else None,
            "matched_cycle_batches": {road: len(shadow_batches[road] & matched) for road in roads}
                                     if shadow_ok and send_ok else None,
            "status": "skipped",
            "reason": ("candidate_snapshot_unavailable" if matched else
                       "no_matching_send_batches" if send_ok else "send_evidence_incomplete"),
            "before_bandwidth_seconds": None,
            "bandwidth_seconds": None,
        }
    return {"source": "historical", "day": day.isoformat(), "start": start.isoformat(),
            "end": end.isoformat(), "mapping": config, "files_checked": audit, "send_clocks": clocks, "corridors": reports}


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
    parser.add_argument("--cross-info", type=Path, help="旧归档可指定映射，日包只接受相同内容")
    args = parser.parse_args(argv)
    report = {"synthetic": synthetic_report()}
    if args.data_root:
        try:
            report["historical"] = historical_report(args.data_root, args.date, args.start, args.end, args.cross_info)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
