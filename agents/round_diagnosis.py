"""总控只读诊断。目录由宿主指定，查询使用北京时间。"""

from datetime import datetime, timedelta
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import TypedDict
from zoneinfo import ZoneInfo

from datahub.archive import daily_files as _files, diagnostic_root as _root, filtered_records as _records
from datahub.archive_index import evidence_lines
from infra.logging import plan_fingerprint
from infra.send_evidence import SendEvidence, sent_timestamp, socket_timestamp
from . import green_wave_evidence
from .ops_trace import step
from tools.check_online_learning import _time, matched_experience_seconds

BJ = ZoneInfo("Asia/Shanghai")
EMPTY_TABLE = sha256(b"{}").hexdigest()


class Query(TypedDict, total=False):
    cross_id: str
    date: str
    time: str
    batch_id: str
    platform_greens: list[int]
    question: str
    audit: dict
    choices: list[dict]
    linked_sends: list[dict]
    result: dict


def _stamp(value):
    try:
        return _time(value).astimezone(BJ)
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _frame(frame):
    if not frame:
        return None
    return {
        "program": frame.get("programID"),
        "greens": [p.get("duration") for p in frame.get("phase", [])],
    }


def _leading_zero(greens):
    # 只认实际阶段数组中的首位零。十槽旧向量可能是方向需求，末尾的零只是补位。
    return (isinstance(greens, list) and 2 <= len(greens) <= 8
            and type(greens[0]) in (int, float) and greens[0] == 0
            and all(type(g) in (int, float) and g > 0 for g in greens[1:]))


def _phase_text(greens):
    return f"各阶段 {greens} 秒" + ("（首段 0 秒，保留原位）" if _leading_zero(greens) else "")


def _schedule_evidence(dispatch):
    """只摘录同批所选方案的参考。借用异号时段或人工换号时不归因为原方案。"""
    from lib.platform_timetable import leading_zero

    slot = dispatch.get("platform_schedule")
    if not isinstance(slot, dict):
        return None
    program = str(slot.get("program"))
    stages, greens = slot.get("stage_numbers"), slot.get("phase_times")
    phases = dispatch.get("phases")
    if (not re.fullmatch("[0-9]+", program) or program != str(dispatch.get("program"))
            or program != str(slot.get("controller_program", program))
            or not isinstance(stages, list) or not isinstance(greens, list)
            or not isinstance(phases, list) or not 1 <= len(stages) == len(greens) == len(phases) <= 8
            or not all(re.fullmatch("[0-9]+", str(s)) for s in stages)
            or not all(type(g) is int and g >= 0 for g in greens)
            or (0 in greens and not leading_zero(stages, greens))):
        return None
    return {"program": program, "stage_numbers": stages, "phase_times": greens}


_EXPERIENCE_STATUS = {
    "matched_capacity_threshold": "匹配经验阈值",
    "over_capacity_at_max_time": "超过经验覆盖能力",
    "fallback_missing_experience_points": "经验点不足",
    "cold_start_observed_cycle": "冷启动",
    "fallback_zero_controlled_demand": "受控需求为零，回退",
    "zero_demand_minimum_time": "零需求最小绿",
}


def _experience(row):
    """只提取候选方向的统计项。回退时 table_green_time 也可能为正。"""
    decisions = row.get("decisions")
    if not isinstance(decisions, dict):
        return None
    directions = {}
    for key, record in decisions.items():
        if not re.fullmatch("[LRUD](?:TL)?", key) or not isinstance(record, dict):
            continue
        status = record.get("status")
        if not isinstance(status, str) or status not in _EXPERIENCE_STATUS:
            continue
        fields = {
            name: record[name]
            for name in ("requested_flow", "table_green_time", "selected_green_time", "experience_point_count")
            if type(record.get(name)) is int and record[name] >= 0
        }
        if not fields.get("requested_flow") and not record.get("active"):
            continue
        directions[key] = dict(fields, status=status)
    matched = matched_experience_seconds(decisions)
    return {
        "directions": directions,
        "matched_seconds": matched,
        "row_sha256": revision if isinstance(revision := row.get("experience_road_sha256"), str)
        and re.fullmatch("[0-9a-f]{64}", revision) else None,
        "quality_passed": row.get("quality_passed") if type(row.get("quality_passed")) is bool else None,
        "selected_new": row.get("selected_schedule_source") == "new" if row.get("selected_schedule_source") else None,
    } if directions else None


def _experience_note(result):
    info = (result.get("candidate") or {}).get("experience")
    decision = result.get("decision") or {}
    mode = decision.get("dispatch_mode")
    notes = []
    if info:
        parts = []
        for key, item in info["directions"].items():
            matched = info["matched_seconds"].get(key)
            label = _EXPERIENCE_STATUS[item["status"]]
            if item["status"] == "matched_capacity_threshold" and not matched:
                label = "匹配证据不全"
            parts.append(f"{key} {label}" + (f" {matched} 秒" if matched else ""))
        notes.append("候选方向中" + "、".join(parts) + "。")
        if info["quality_passed"] is False:
            notes.append("候选质量校验未通过。")
        if info["selected_new"] is False:
            notes.append("该批没有选用新候选。")
    missing = decision.get("missing_approaches")
    if missing:
        notes.append("放行覆盖检查缺少 " + "、".join(missing) + " 方向的完整观测。")
    if mode == "reference":
        notes.append("本批调度采用分时参考。")
    elif mode == "observed_flow":
        notes.append("本批调度按观测车流处理。")
    elif mode == "phase_service":
        notes.append("本批调度采用阶段调整。")
    if info and info["matched_seconds"]:
        notes.append("方向命中不能单独证明经验改变了最终配时。")
    return "".join(notes)


def _safety_evidence(report):
    """只提取可核对的规则名和边界摘要。旧版回退原因可能是单个代码或代码列表。"""
    from safety.coverage import read_bounds_check

    if not isinstance(report, dict):
        report = {}
    rules = report.get("missing_rules")
    missing = [
        rule for rule in rules
        if isinstance(rule, str) and re.fullmatch(r"intersection_config|program_config|phase_[0-8]_bounds", rule)
    ] if isinstance(rules, list) else []
    reason = report.get("fallback_reason")
    if isinstance(reason, list):
        reason = [code for code in reason if isinstance(code, str)]
    elif not isinstance(reason, str):
        reason = None
    status = report.get("safety_status")
    return {
        "safety_status": status if status in ("valid", "partial", "invalid", "no_action") else None,
        "safety_fallback": reason,
        "bounds_check": read_bounds_check(report),
        "missing_rules": list(dict.fromkeys(missing)),
    }


def _bounds_note(decision):
    """静态规则缺项和当批实际检查分别说明。日志的下标从零开始，运维看到阶段序号。"""
    check = decision.get("bounds_check")
    if not check:
        return ""
    notes = []
    if "phase_service_expired_baseline" in (decision.get("fallback") or []):
        notes.append("微调过期后已复核同批基准，以下阶段检查记录对应回退前的安全门。")
    missing = decision.get("missing_rules") or []
    if "intersection_config" in missing:
        notes.append("独立边界配置缺少该路口。")
    elif "program_config" in missing:
        notes.append("独立边界配置缺少该方案。")
    phases = [int(rule.split("_")[1]) for rule in missing if rule.startswith("phase_")]

    def stages(indexes):
        return "第 " + "、".join(str(i + 1) for i in indexes) + " 阶段"

    if phases:
        notes.append(f"独立边界配置缺少{stages(phases)}的上下限。")
    source = check["source"]
    status = check["status"]
    if status == "unknown":
        if source == "road_info":
            notes.append("旧记录提示用过 road_info 兜底，无法确认逐阶段检查范围。")
        elif source == "controller_period":
            notes.append("旧记录包含分时合并规则，无法确认逐阶段检查范围。")
        else:
            notes.append("缺少当批边界检查明细，无法确认哪些阶段已检查。")
    elif status == "not_applicable":
        notes.append("本批不适用阶段绿时边界检查。")
    else:
        labels = {
            "intersection_result_config": "独立边界配置",
            "road_info": " road_info ",
            "mixed": "独立边界配置与 road_info ",
            "controller_period": "信号机分时合并规则",
            "platform_timetable": "平台时段补全的合并规则",
        }
        if check["checked_indexes"]:
            notes.append(f"{stages(check['checked_indexes'])}已按{labels[source]}检查绿时边界。")
        if source == "mixed" and check["road_info_indexes"]:
            notes.append(f"其中{stages(check['road_info_indexes'])}采用 road_info。")
        if check["missing_indexes"]:
            notes.append(f"{stages(check['missing_indexes'])}缺少边界规则，未检查绿时上下限。")
        elif status == "missing":
            notes.append("本批缺少可用边界规则，未检查绿时上下限。")
        if check["zero_minimum_indexes"]:
            notes.append(f"{stages(check['zero_minimum_indexes'])}的绿时下限为 0 秒。")
    if decision.get("safety_status") == "partial":
        notes.append("安全校验仍为部分覆盖。")
    return "".join(notes)


def _socket_note(result):
    summary = result.get("files_checked", {}).get("send", {}).get("socket_observations", {})
    text = ""
    if summary.get("multi_connection_broadcasts"):
        text += f"发现 {summary['multi_connection_broadcasts']} 次多连接广播。"
    if summary.get("same_connection_rebroadcasts"):
        text += f"同批相同方案在同一连接上重发 {summary['same_connection_rebroadcasts']} 次。"
    if summary.get("unclassified_records") and (result.get("send_records_total") or 0) > 1:
        text += "存在缺少连接、批次或广播标识的记录，不能仅凭记录条数认定重发。"
    return text


def _evidence(path, kind, road, *, audit=None, **selection):
    field = {"trace": "intersection_id", "shadow": "road_id", "send": "id"}[kind]
    marker = b'"aitc.decision"' if kind == "trace" else None
    with step("archive_lookup", kind=kind) as event:
        lines = evidence_lines(path, kind, road, **selection)
        event["mode"] = "scan" if lines is None else "index"
        yield from _records(path, field, {road}, marker=marker, audit=audit, lines=lines)


def _locate(q):
    road = q["cross_id"]
    start = datetime.fromisoformat(q["date"] + "T" + q["time"]).replace(tzinfo=BJ)
    end = start + timedelta(seconds=60 if len(q["time"]) == 5 else 1)
    files = _files(q["date"])
    # 平台给出的时间通常是发送时间，批次可把它关联到稍早的决策。
    anchored = {q["batch_id"]} if q.get("batch_id") else set()
    send_anchors = {}
    if not anchored and len(q["time"]) == 8:
        send_anchors = {item["batch_id"]: item["at"] for item in _sends(q, files) if item["batch_id"]}
        anchored.update(send_anchors)
    audit = {}
    rounds = {}
    for key, field, time_key in [
        ("shadow", "road_id", "observed_at"),
        ("trace", "intersection_id", "input_timestamp"),
    ]:
        entry_audit = audit[key] = {}
        hits = 0
        selection = {}
        if key == "trace":
            selection = dict(batch=q.get("batch_id"), window=(start.timestamp(), end.timestamp()),
                             linked=anchored | set(rounds))
        for row in _evidence(files[key], key, road, audit=entry_audit, **selection):
            if row.get(field) != road or (key == "trace" and row.get("event") != "aitc.decision"):
                continue
            when = _stamp(row.get(time_key))
            batch = row.get("batch_id")
            if q.get("batch_id") and batch != q["batch_id"]:
                continue
            if not when or when.date() != start.date():
                continue
            if not (start <= when < end or batch in anchored or batch in rounds):
                continue
            hits += 1
            identity = batch or (key, when)
            entry = rounds.setdefault(
                identity, {"batch_id": batch, "at": when.isoformat(timespec="seconds")}
            )
            if key == "shadow":
                entry["candidate_at"] = when.isoformat()
                cold = row.get("cold_start") or {}
                entry["candidate"] = {
                    k: cold[k]
                    for k in (
                        "phase_names",
                        "reference_phase_times",
                        "allocated_phase_times",
                        "reference_cycle_count",
                        "held_phase_indexes",
                        "flow_weights",
                        "status",
                    )
                    if k in cold
                }
                entry["candidate"].update(
                    experience=_experience(row),
                    selected=row.get("selected_schedule_source"),
                    direction_vector=row.get("selected_schedule"),
                    observed=row.get("flow_directions"),
                    empty_experience=row["experience_road_sha256"] == EMPTY_TABLE
                    if row.get("experience_road_sha256")
                    else None,
                )
                runtime = row.get("runtime_input") or {}
                entry["window"] = runtime.get("target_flow_seconds")
                entry["selected_window"] = {
                    k: runtime.get(k) for k in ("selected_flow_start", "selected_flow_end")
                }
                entry["mapping"] = row.get("effective_cross_info")
                version = re.search(r"AITC-(V[\d.]+)", str(row.get("cross_info", "")))
                entry["version_hint"] = version.group(1) if version else None
                entry["candidate"]["configured_sensor_directions"] = sorted(
                    set(((entry["mapping"] or {}).get("jtll_ddbh") or {}).values())
                )
                entry["candidate"]["selection_reason"] = row.get("selection_fallback_reason") or row.get(
                    "candidate_rejection_reason"
                )
            else:
                dispatch = row.get("flow_dispatch") or {}
                missing = dispatch.get("missing_approaches")
                decision = {
                    "trace_id": row.get("trace_id"),
                    "status": row.get("status"),
                    "candidate": row.get("candidate_legacy"),
                    "final": row.get("final_legacy"),
                    "published": _frame(row.get("formatted_plan"))
                    if row.get("status") == "published"
                    else None,
                    "fallback": row.get("fallback_reason"),
                    "sha256": row.get("plan_sha256"),
                    "request_at": when.isoformat(),
                    "traffic_vector": (
                        row.get("traffic_snapshot") or row.get("input_request") or {}
                    ).get("traffic_vector"),
                    "flow_windows": {
                        k: {
                            f: w.get(f)
                            for f in (
                                "cutoff_ms",
                                "window_seconds",
                                "event_window_applied",
                                "accepted",
                                "unidentified",
                            )
                        }
                        | {"identified": len(w["ids"]) if isinstance(w.get("ids"), list) else None}
                        for k, w in (row.get("flow_evidence") or {}).items()
                        if isinstance(w, dict)
                    },
                    "dispatch_mode": dispatch.get("mode"),
                    "platform_schedule": _schedule_evidence(dispatch),
                    "missing_approaches": [d for d in "LRUD" if d in missing] if isinstance(missing, list) else None,
                    "dispatch_reason": dispatch.get("reason"),
                    **_safety_evidence(row.get("safety_report")),
                }
                if q.get("question") == "green_wave":
                    if (entry.get("decision", decision) != decision
                            or (row.get("formatted_plan") or {}).get("id", road) != road):
                        entry["conflicting_decisions"] = True
                entry["decision"] = decision
        _finish_scan(entry_audit, hits)
    linked_sends = []
    if len(set(rounds) | set(send_anchors)) <= 1:
        # 同一分钟可能只有一批留下决策，却有多批发送。复用查因所需的发送扫描，
        # 在按已知批次过滤前记住窗内其他批次，避免误归因和重复读取归档。
        row = next(iter(rounds.values()), {})
        audit["send"] = {}
        minute_batches = {}
        linked_sends = _sends(
            q, files, row.get("batch_id") or q.get("batch_id"), audit["send"],
            window_batches=minute_batches if not q.get("batch_id") and len(q["time"]) == 5 else None,
        )
        # 仅有一批无关发送时，保留定位到的决策且不挂接该发送。
        if len(minute_batches) > 1:
            send_anchors.update(minute_batches)
    if len(set(rounds) | set(send_anchors)) > 1:
        for bid, at in send_anchors.items():
            rounds.setdefault(bid, {"batch_id": bid, "at": at})
    return {"choices": sorted(rounds.values(), key=lambda item: item["at"]),
            "audit": audit, "linked_sends": linked_sends}


def _raw_replay(q, choice, files):
    """调用回放解析器和当前版本的纯单口计算，限定为已知空经验冷启动场景。"""
    from runtime.replay import load_capture
    from datahub.cache_processor import aggregate_flow, process_extend_data
    from lib.data_ANS import flow_time_allocator
    from Lambdas import flow_map_single_intersection_lambda

    allocate_from_runtime_data = flow_time_allocator.allocate_from_runtime_data

    road = q["cross_id"]
    mapping = choice.get("mapping") or {}
    detectors = mapping.get("jtll_ddbh") or {}
    duration = choice.get("window")
    conditions = []
    if not detectors or not isinstance(duration, int) or not 0 < duration <= 3600:
        conditions.append("该批检测器映射及观测窗口")
    if choice.get("candidate", {}).get("status") != "observed_cycle_flow_budget":
        conditions.append("本地复算仅支持有近期灯态参考的空经验候选；其他路径需匹配版本的隔离回放")
    if not choice.get("candidate", {}).get("empty_experience"):
        conditions.append("该批经验表快照与指纹")
    for kind in ("flow", "extend"):
        if not files[kind].is_file():
            conditions.append(files[kind].name)
    config = _root(q["date"]) / "road_info.json"
    if not config.is_file():
        conditions.append("同期 road_info.json")
    if conditions:
        return {"status": "unavailable", "needed": conditions}

    states = json.loads(config.read_bytes())
    if not states.get(road):
        return {"status": "unavailable", "needed": ["同期路口阶段配置"]}
    now = datetime.fromisoformat(choice.get("candidate_at") or choice["at"]).timestamp()
    first_day = datetime.fromtimestamp(now - duration, BJ).date()
    last_day = datetime.fromtimestamp(now, BJ).date()
    inputs = [files] if first_day == last_day else [_files(first_day.isoformat()), files]
    records = {}
    scans = {}
    with TemporaryDirectory() as directory:
        for kind, field, keys in [
            ("flow", "jtll_ddbh", set(detectors)),
            ("extend", "CrossId", {road}),
        ]:
            target = Path(directory) / kind
            count = 0
            with target.open("w") as out:
                for daily in inputs:
                    source = daily[kind]
                    scan = {}
                    hits = 0
                    for item in _records(source, field, keys, audit=scan):
                        ts = item.get("AITC_SYS_TS")
                        if (
                            isinstance(ts, (int, float))
                            and now - duration < ts <= now
                            and str(item.get(field)) in keys
                        ):
                            # 仅保留重放计算所需字段。
                            keep = (
                                "AITC_SYS_TS",
                                "jtll_ddbh",
                                "ts",
                                "ycsb_cdbh",
                                "ycsb_xsfx",
                                "ycsb_cpzxd",
                                "CrossId",
                                "time",
                                "curStageNo",
                                "stagePlanNo",
                                "curStageRemainLen",
                            )
                            out.write(json.dumps({k: item[k] for k in keep if k in item}) + "\n")
                            count += 1
                            hits += 1
                    _finish_scan(scan, hits)
                    scans[source.name if len(inputs) > 1 else kind] = scan
            bad = [a["file"] for a in scans.values() if a["state"] not in {"matched", "no_match"}]
            if bad or not count:
                return {
                    "status": "unavailable",
                    "files_checked": scans,
                    "needed": bad or [f"{kind} 本批观测窗口的完整可读记录"],
                }
            records[kind], _ = load_capture(target, "tcp", limit=count)
    layout = SimpleNamespace(
        map_lambda={road: {}},
        intersection_flow_lambda={road: [0] * 4},
        location_to_intersection_lambda={int(k): (road, v) for k, v in detectors.items()},
        aibi_to_xinkongji={},
        flow_map_single_intersection_lambda=flow_map_single_intersection_lambda,
        platform_cross_info={road: mapping},
    )
    _, flows, counts = aggregate_flow(
        [r.payload for r in records["flow"]], layout, window_seconds=duration, as_of=now
    )
    extend = process_extend_data([(int(r.received_at), r.payload) for r in records["extend"]], layout)
    result = allocate_from_runtime_data(
        road,
        flows[road],
        extend[road],
        experience_table={road: {}},
        cross_info={road: mapping},
        road_info={road: states[road]},
        zero_demand_fallback=True,
        target_flow_seconds=duration,
    )
    cold = result["runtime_input"]["cold_start"]
    greens = cold.get("allocated_phase_times")
    historical = choice["candidate"].get("allocated_phase_times")
    return {
        "status": "current_code_candidate_only",
        "files_checked": scans,
        "all_lines_parseable": all(a["state"] in {"matched", "no_match"} for a in scans.values()),
        "allocator_sha256": sha256(Path(flow_time_allocator.__file__).read_bytes()).hexdigest(),
        "inputs": {k: len(v) for k, v in records.items()},
        "accepted_flow": counts["accepted"],
        "cutoff": datetime.fromtimestamp(now, BJ).isoformat(),
        "window_seconds": duration,
        "window_basis": "候选时间作为接收截止的代理，按日志记录时间左开右闭拼窗；事件窗口按当前 aggregate_flow 实现。",
        "greens": greens,
        "matches_candidate": greens == historical if greens and historical else None,
        "cycles": cold.get("reference_cycle_count"),
        "config": config.name,
    }


def _finish_scan(audit, hits):
    if audit.get("state") == "read_ok":
        audit.update(state="matched" if hits else "no_match", matches=hits)
    elif hits:
        audit["verified_matches"] = hits


def _sends(q, files, batch=None, audit=None, *, window_batches=None):
    """直接查发送须同时满足时刻和批次。查因时允许决策和同批发送跨秒。"""
    road = q["cross_id"]
    start = datetime.fromisoformat(q["date"] + "T" + q["time"]).replace(tzinfo=BJ)
    end = start + timedelta(seconds=60 if len(q["time"]) == 5 else 1)
    groups = {}
    # 分钟 + 批次也可能指决策分钟。保留晚发证据，不能掩盖明确的秒级冲突或混入重发。
    later = {}
    outside = conflicting = False
    evidence, late_evidence = SendEvidence(), SendEvidence()
    for item in _evidence(files["send"], "send", road, audit=audit):
        payload = item.get("additional")
        frame = payload.get("tlLogic") if isinstance(payload, dict) else None
        # 正则预筛也可能命中其它路口的嵌套 id，不能把其阶段异常算到本口。
        if isinstance(frame, dict) and frame.get("id") is not None and frame["id"] != road:
            continue
        if (
            not isinstance(frame, dict)
            or not isinstance(frame.get("phase"), list)
            or not all(
                isinstance(p, dict) and type(p.get("duration")) in (int, float)
                for p in frame.get("phase", [])
            )
        ):
            if audit is not None:
                audit["invalid_lines"] += 1
            continue
        when = _stamp(sent_timestamp(item))
        if not when and audit is not None:
            audit["invalid_lines"] += 1
        if not when or frame.get("id") != road:
            continue
        sent_batch = item.get("AITC_DECISION_BATCH_ID")
        if when.date() != start.date():
            continue
        in_window = start <= when < end
        if window_batches is not None and in_window and sent_batch:
            window_batches.setdefault(sent_batch, when.isoformat(timespec="seconds"))
        target, observations = groups, evidence
        if batch:
            if sent_batch != batch:
                conflicting |= in_window
                continue
            if q.get("question") == "send" and not in_window:
                outside = True
                if len(q["time"]) != 5 or when < start:
                    conflicting = True
                    continue
                target, observations = later, late_evidence
        elif not in_window:
            continue
        plan = _frame(frame)
        if audit is not None:
            observations.observe(item, plan_fingerprint(frame))
        key = (
            when.isoformat(timespec="seconds"),
            sent_batch,
            plan["program"],
            tuple(plan["greens"]),
            item.get("AITC_PLAN_SHA256"),
            item.get("AITC_TIMING_SOURCE"),
            "socket_completed" if socket_timestamp(item) is not None else "log_recorded",
        )
        target[key] = target.get(key, 0) + 1
    if not groups and later and not conflicting:
        groups, evidence = later, late_evidence
        if audit is not None:
            audit["linked_after_window"] = True
    if audit is not None:
        _finish_scan(audit, sum(groups.values()))
        if groups:
            audit["socket_observations"] = evidence.summary()
        elif outside:
            audit["batch_outside_window"] = True
    return [
        {
            "at": at,
            "batch_id": bid,
            "program": program,
            "greens": list(greens),
            "records": count,
            "sha256": fingerprint,
            "source_override": override,
            "clock": clock,
        }
        for (at, bid, program, greens, fingerprint, override, clock), count in groups.items()
    ]


def _flow_window_note(name, window):
    # 旧记录可能只保留部分字段。计入数量和聚合截止是两份独立的证据。
    count = window["accepted"]
    identified, unidentified = window["identified"], window["unidentified"]
    if count is None and identified is not None and type(unidentified) is int and unidentified >= 0:
        count = identified + unidentified
    total = f"计入 {count} 条 FLOW" if type(count) is int and count >= 0 else "计入条数未知"
    ms = window["cutoff_ms"]
    cutoff = _stamp(ms / 1000) if type(ms) in (int, float) and ms > 0 else None
    end = f"聚合截止 {cutoff.isoformat()}" if cutoff else "聚合截止时间未知"
    seconds = window["window_seconds"]
    duration = f"，窗长 {seconds} 秒" if type(seconds) in (int, float) and seconds > 0 else ""
    return f"{name} 窗口{total}，{end}{duration}。"


def _explain(q):
    files = _files(q["date"])
    rows = q["choices"]
    result = {
        "cross_id": q["cross_id"],
        "date": q["date"],
        "time": q["time"],
        "platform_reported_greens": q.get("platform_greens"),
        "controller_execution": "未核实。核实执行需该时段信号机的模式、方案号及阶段回读。",
    }
    if len(rows) > 1:
        result.update(
            status="ambiguous",
            rounds=[{"at": r["at"], "batch_id": r["batch_id"]} for r in rows],
            needed=["请选择具体秒或批次 ID"],
        )
        result["files_checked"] = q["audit"]
        return {"result": result}

    row = rows[0] if rows else {}
    batch = row.get("batch_id") or q.get("batch_id")
    audit = dict(q["audit"])
    sends = q["linked_sends"]
    result["files_checked"] = audit
    sources = {}
    needed = []
    candidate = row.get("candidate") or {}
    decision = row.get("decision") or {}
    # 批次允许跨秒、跨分钟关联，但不能把同一天任意时刻解释成该批。
    # 各时间已统一为北京时间 ISO 格式，按用户给出的分钟或秒精度核对。
    if q.get("batch_id") and (row or sends):
        prefix = f"{q['date']}T{q['time']}"
        times = (row.get("candidate_at"), decision.get("request_at"), *(s["at"] for s in sends))
        if not any(at and at.startswith(prefix) for at in times):
            result.update(
                status="clarify",
                sent=[],
                send_records_total=None,
                needed=["该批次可核实的候选、决策和发送时刻均不在查询范围，请核对批次 ID 和北京时间。"],
            )
            return {"result": result}
    if candidate:
        sources["candidate"] = files["shadow"].name
    else:
        needed.append(f"{q['date']} {q['time']} 前后该口的 {files['shadow'].name} 候选与选用依据")
    if decision:
        sources["decision"] = files["trace"].name
    else:
        needed.append(f"{q['date']} {q['time']} 前后该口 server.log 中的 aitc.decision 决策记录")
    if sends:
        sources["send"] = files["send"].name
    elif decision.get("status") != "withheld":
        needed.append(f"{files['send'].name} 中本轮之后带批次的发送记录")
    association = ("batch" if batch else "time_only") if sends else None
    send_summary = {
        "sent": sends[:12],
        "send_records_total": sum(x["records"] for x in sends),
        "send_groups_omitted": max(0, len(sends) - 12),
        "send_association": association,
    }
    if audit["send"]["state"] not in {"matched", "no_match"} and not sends:
        send_summary["send_records_total"] = None
    result.update(send_summary)
    if q.get("question") == "green_wave":
        audit["green_wave"] = {}
        if row.get("conflicting_decisions"):
            decision = {}
            detail = None
            audit["green_wave"]["state"] = "conflict"
        else:
            detail = green_wave_evidence.lookup(files["trace"], q["cross_id"], batch, decision, audit["green_wave"])
        needed = []
        if detail:
            sources["green_wave"] = files["trace"].name
        else:
            needed.append(green_wave_evidence.describe(detail, audit["green_wave"]))
        result.update(
            status="located" if detail else "missing_evidence", batch_id=batch,
            decision={k: decision.get(k) for k in ("trace_id", "request_at", "status", "published")} if decision else None,
            green_wave=detail, sources=sources, needed=needed,
        )
        return {"result": result}
    if not rows:
        result.update(
            status="missing_evidence",
            sources=sources,
            reasons=[],
            decision=None,
            candidate=None,
            replay={"status": "unavailable"},
            needed=needed
            + [
                f"复算需 {files['flow'].name}、{files['extend'].name}（覆盖决策前观测窗口）、同期配置和经验快照"
            ],
        )
        return {"result": result}

    reasons = list(decision.get("fallback") or [])
    for reason in (
        candidate.get("selection_reason"),
        decision.get("dispatch_reason"),
    ):
        if reason and reason not in reasons:
            reasons.append(reason)
    safety_reason = decision.get("safety_fallback") or []
    for code in [safety_reason] if isinstance(safety_reason, str) else safety_reason:
        if code and code not in reasons and f"safety:{code}" not in reasons:
            reasons.append(code)
    if candidate.get("status") == "no_matching_program_bounds":
        reasons.append("冷启动观测到的阶段链未匹配到方案绿时边界，不能据此按车流分配")
    elif candidate.get("status") == "conflicting_matching_program_bounds":
        reasons.append("冷启动匹配的多套方案绿时边界互相冲突，不能据此按车流分配")
    if candidate.get("empty_experience"):
        reasons.append("该口经验表指纹匹配空表，无法按历史经验选时长")
    if candidate.get("observed") is not None:
        reasons.append("本批有受控车流记录的方向：" + (",".join(candidate["observed"]) or "无"))
    if (row.get("mapping") or {}).get("jtll_ddbh"):
        cardinals = {"L": "西", "R": "东", "U": "北", "D": "南"}
        phases = candidate.get("phase_names") or []
        used = {
            direction
            for name in phases
            if isinstance(name, str) and set(name) <= cardinals.keys()
            for direction in name
        }
        unbound = used - set(candidate["configured_sensor_directions"])
        if unbound:
            reasons.append(
                "本批配置未绑定"
                + "、".join(cardinals[d] for d in sorted(unbound))
                + "向检测器，方向观测不全"
            )
    if candidate.get("reference_phase_times") and candidate.get("held_phase_indexes") == list(
        range(len(candidate["reference_phase_times"]))
    ):
        reasons.append(
            f"冷启动候选保留最近 {candidate.get('reference_cycle_count')} 个参考周期的各阶段时长"
        )
    published = decision.get("published") or {}
    schedule = decision.get("platform_schedule")
    if _leading_zero(published.get("greens")):
        if (schedule and schedule["program"] == str(published["program"])
                and len(schedule["phase_times"]) == len(published["greens"])
                and _leading_zero(schedule["phase_times"])):
            reasons.append(
                f"当批时段参考 {schedule['program']} 号方案为 {schedule['phase_times']} 秒，"
                f"首段对应阶段号 {schedule['stage_numbers'][0]}，发布时保留了该位置的 0 秒"
            )
        else:
            needed.append("请核实同批 aitc.decision 的 flow_dispatch.platform_schedule，确认首段 0 秒依据")
    if not reasons:
        needed.append("本批候选选择或回退原因记录")

    try:
        with step("candidate_replay", batch_id=batch) as event:
            replay = _raw_replay(q, row, files)
            event["result_status"] = replay["status"]
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
    ) as exc:
        replay = {
            "status": "unavailable",
            "needed": ["请核实同期 FLOW、EXTEND 及路口配置格式与阶段映射"],
            "error_type": type(exc).__name__,
        }
    if replay["status"] == "current_code_candidate_only":
        sources.update(
            flow=files["flow"].name,
            extend=files["extend"].name,
            road_config=replay["config"],
        )
    input_notes = []
    vector = decision.get("traffic_vector")
    if isinstance(vector, list) and all(type(n) is int for n in vector):
        input_notes.append(f"决策记录的 LRUD 车流为 {vector}，共 {sum(vector)} 辆。")
    if row.get("version_hint") or row.get("window"):
        input_notes.append(
            f"候选记录的版本线索 {row.get('version_hint') or '缺失'}，目标车流窗口 {row.get('window') or '未知'} 秒。"
        )
    if decision.get("flow_windows"):
        for name, w in decision["flow_windows"].items():
            input_notes.append(_flow_window_note(name, w))
            if w.get("event_window_applied"):
                input_notes.append("该窗口按过车时间左开右闭筛选。")
    elif decision or candidate:
        input_notes.append(
            "历史记录未给出实际聚合截止点和逐条计入明细；请求时间与日志写入时间只能作为线索。"
        )
    if replay.get("status") == "current_code_candidate_only":
        input_notes.append(
            f"本地复算以 {replay['cutoff']} 为截止，{replay['window_seconds']} 秒窗内读取 {replay['inputs']['flow']} 条 FLOW，聚合计入 {replay['accepted_flow']} 条。"
        )
    result["flow_input_evidence"] = dict(
        notes=input_notes,
        recorded_window_seconds=row.get("window"),
        selected_interval=row.get("selected_window"),
    )
    same = (
        all(
            s["greens"] == published["greens"] and str(s["program"]) == str(published["program"])
            for s in sends
        )
        if published and sends and batch
        else None
    )
    from .round_replay import replay_batch

    with step("batch_replay_check", batch_id=batch) as event:
        full_replay = replay_batch(_root(q["date"]), row, q["cross_id"])
        event["result_status"] = full_replay["status"]
    result.update(
        status="located",
        batch_replay=full_replay,
        batch_id=batch,
        at=row["at"],
        candidate=candidate or None,
        decision=decision or None,
        archive_config_version_hint=row.get("version_hint"),
        reasons=reasons,
        sources=sources,
        sent_timing_matches_published=same,
        replay=replay,
        needed=needed,
    )
    return {"result": result}


def _send_only(q):
    files = _files(q["date"])
    scan = {}
    sent = _sends(q, files, q.get("batch_id"), scan)
    rounds = {(r["batch_id"] or (r["at"], r["program"], tuple(r["greens"]))): r for r in sent}
    ok = scan["state"] in {"matched", "no_match"}
    status = "ambiguous" if len(rounds) > 1 else ("sent" if sent else scan["state"])
    result = {
        "cross_id": q["cross_id"],
        "date": q["date"],
        "time": q["time"],
        "status": status,
        "sent": sent[:12],
        "send_groups_omitted": max(0, len(sent) - 12),
        "send_records_total": sum(x["records"] for x in sent) if ok else None,
        "sources": {"send": files["send"].name},
        "files_checked": {"send": scan},
        "platform_reported_greens": q.get("platform_greens"),
        "controller_execution": "现场执行待信号机回读。旧日志仅有记录时间时无法确认写入完成时刻。",
        "needed": [] if ok else [f"请核对 {files['send'].name} 在该时段的可读原始记录"],
    }
    if scan.get("batch_outside_window"):
        result.update(
            status="clarify",
            send_records_total=None,
            needed=["已查到该批次的发送记录，时刻与查询条件不符，请核对批次和发送时刻。"],
        )
    elif status == "ambiguous":
        result.update(
            rounds=[{"at": r["at"], "batch_id": r["batch_id"]} for r in list(rounds.values())[:12]],
            needed=["请选择具体发送秒或批次 ID"],
        )
    return {"result": result}


def _send_text(records):
    parts = []
    for item in records:
        label = "本机写入完成" if item["clock"] == "socket_completed" else "发送日志记录"
        parts.append(f"{label} {item['at'][11:19]}，{item['program']} 号方案，{_phase_text(item['greens'])}")
    return "；".join(parts) + "。" if parts else ""


def operator_summary(result):
    prefix = f"{result['cross_id']} 北京时间 {result['date']} {result['time']}。"
    if result["status"] == "clarify":
        return prefix + "".join(result["needed"])
    if result["status"] == "ambiguous":
        return prefix + f"找到 {len(result['rounds'])} 轮，请选择具体秒或批次 ID。"
    if result["status"] == "sent":
        if result["files_checked"]["send"].get("linked_after_window"):
            prefix += "按批次关联，发送记录晚于查询分钟。"
        partial = (
            "发送文件另有坏行，可核实范围为已解析记录。"
            if result["files_checked"]["send"]["state"] != "matched"
            else ""
        )
        return prefix + partial + _send_text(result["sent"]) + _socket_note(result)
    scan_messages = {
        "no_match": "已读取发送日志，该范围未找到匹配记录。",
        "file_missing": "缺发送日志，无法核实。",
        "read_failed": "发送日志读取失败。",
        "parse_failed": "发送日志含无法解析的记录，无法完整核实。",
    }
    if "green_wave" in result:
        decision = result.get("decision") or {}
        published = decision.get("published")
        if published:
            prefix += f"原链发布 {published['program']} 号方案，{_phase_text(published['greens'])}。"
        if result["send_association"] == "time_only":
            prefix += "发送仅按时间匹配，无法关联同批。"
        prefix += _send_text(result["sent"]) or scan_messages.get(result["files_checked"]["send"]["state"], "")
        return prefix + green_wave_evidence.describe(result["green_wave"], result["files_checked"]["green_wave"]) + "信号机执行未核实。"
    if result["status"] in scan_messages:
        return prefix + scan_messages[result["status"]]
    if result["status"] == "missing_evidence":
        platform = result.get("platform_reported_greens")
        detail = f"平台报称各阶段 {platform} 秒。" if platform is not None else ""
        detail += _send_text(result.get("sent", []))
        return prefix + detail + "缺少本轮决策证据，成因待核实。请按 needed 补日志。"
    decision = result.get("decision") or {}
    published = decision.get("published")
    detail = ""
    candidate = (result.get("candidate") or {}).get("allocated_phase_times")
    if _leading_zero(candidate):
        detail += f"冷启动候选{_phase_text(candidate)}。"
    if published:
        detail += f"已发布 {published['program']} 号方案，{_phase_text(published['greens'])}。"
    if decision.get("status") == "withheld":
        detail += "该轮暂停发布。"
    if result.get("sent"):
        detail += _send_text(result["sent"])
        same = result.get("sent_timing_matches_published")
        if same is not None:
            detail += "同批发送与发布一致。" if same else "同批发送与发布不一致，请核对方案号和各阶段时长。"
    detail += _experience_note(result) + _bounds_note(decision) + _socket_note(result)
    detail += "".join(result.get("flow_input_evidence", {}).get("notes", []))
    explanation = "；".join(
        "新候选配时向量长度不符合要求（invalid_new_schedule_length）"
        if reason == "invalid_new_schedule_length" else str(reason)
        for reason in result["reasons"]
    )
    return prefix + detail + (explanation + "。" if explanation else "该轮采用或回退的原因仍待核实。")


@lru_cache(maxsize=1)
def _workflow():
    from langgraph.graph import END, START, StateGraph

    graph = StateGraph(Query)

    def locate(q):
        with step("batch_link", cross_id=q["cross_id"]) as event:
            found = _locate(q)
            event["candidates"] = len(found["choices"])
            if len(found["choices"]) == 1:
                event["batch_id"] = found["choices"][0]["batch_id"]
            return found

    graph.add_node("locate", locate)
    graph.add_node("explain", _explain)
    graph.add_node("send_only", _send_only)
    graph.add_conditional_edges(
        START,
        lambda q: "send_only" if q.get("question") == "send" else "locate",
        {"send_only": "send_only", "locate": "locate"},
    )
    graph.add_edge("send_only", END)
    graph.add_edge("locate", "explain")
    graph.add_edge("explain", END)
    return graph.compile()


def diagnose_round(cross_id, date, time, batch_id=None, platform_greens=None, question="why"):
    if question not in ("send", "why", "green_wave"):
        raise ValueError("question 应为 send、why 或 green_wave")
    if not isinstance(cross_id, str) or not re.fullmatch(r"[0-9]{1,16}", cross_id):
        raise ValueError("请提供数字路口编号")
    if not isinstance(date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        raise ValueError("日期格式 YYYY-MM-DD")
    if not isinstance(time, str) or not re.fullmatch(r"\d{2}:\d{2}(:\d{2})?", time):
        raise ValueError("北京时间格式 HH:MM 或 HH:MM:SS")
    datetime.fromisoformat(date + "T" + time)
    if batch_id is not None and (
        not isinstance(batch_id, str) or not re.fullmatch(r"[\w-]{1,128}", batch_id)
    ):
        raise ValueError("批次 ID 无效")
    if platform_greens is not None and (
        not isinstance(platform_greens, list)
        or not 1 <= len(platform_greens) <= 10
        or any(type(x) is not int or x < 0 for x in platform_greens)
    ):
        raise ValueError("请按阶段顺序提供平台秒数")
    return _workflow().invoke(
        dict(
            cross_id=cross_id,
            date=date,
            time=time,
            batch_id=batch_id,
            platform_greens=platform_greens,
            question=question,
        )
    )["result"]
