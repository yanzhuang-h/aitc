"""仅在给定归档内核对来源日、经验版本和同批候选。绝不跟随清单中的现场路径。"""

from __future__ import annotations

from datetime import date
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re

from datahub.archive import _full_scan, day_snapshot, day_traces, diagnostic_root, filtered_records, verified_day
from datahub.archive_index import CONTROL_MARKER, DECISION_MARKER, evidence_lines
from lib.data_ANS.experience_release import _canonical_hash
from lib.data_ANS.phase_definitions import PHASE_DIRECTION_MAP
from tools.check_online_learning import _daily_roads, _LEARNING_LABELS, _LOCAL_ZONE, _time, matched_experience_seconds


_REVIEW = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}")
_ROAD = re.compile(r"[0-9]{1,16}")
_TABLE = Path("experience_pool/online_experience.json")
_MANIFEST = Path("experience_versions/active_manifest.json")
_SCOPE = {"shared": "归档池", "candidate": "补训候选池", "current": "启动标记所选池", "before": "导出时原池"}
_RUNS = {
    "skipped_missing_source_data": "缺来源数据",
    "skipped_missing_cross_configuration": "缺路口配置",
    "skipped_invalid_active_table": "原运行表校验未通过",
    "skipped_chronological_rebuild": "需按日期顺序重建",
    "waiting_complete_source_pair": "来源数据未收齐",
    "waiting_stable_learning_configuration": "学习配置变化，暂缓处理",
    "reused_existing_report": "复用已有日记录",
    "completed_already_applied": "本轮可处理的样本已入池，未重复积累",
    "completed_no_qualified_samples": "未产生达标样本",
    "completed_pool_updated_no_table_change": "已积累样本，表未变化",
    "completed_table_updated": "日记录显示全池已更新表",
}


def _identifier(value):
    return value if isinstance(value, str) and _REVIEW.fullmatch(value) and ".." not in value else None


def _number(value):
    return value if type(value) is int and 0 <= value < 10**12 else None


def _boolean(value):
    return value if type(value) is bool else None


def _stamp(value):
    try:
        return _time(value).astimezone(_LOCAL_ZONE)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _safe(path):
    if ".." in path.parts or any(p.is_symlink() for p in (*reversed(path.parents), path)):
        raise ValueError("归档路径含链接或越界")
    return path


def _first(*paths):
    return next((p for p in paths if _safe(p).is_file()), None)


@lru_cache(maxsize=4)
def _document(raw, is_table):
    # 仅缓存日记录、复核清单和运行表。样本池、原始报文和逐批日志不入缓存。
    doc = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(doc, dict):
        raise ValueError("清单格式错误")
    return doc, sha256(raw).hexdigest(), _canonical_hash(doc) if is_table else None


def _read(path, root, out, expected=None):
    if not path:
        return {}, None
    doc, digest, canonical = _document(_safe(path).read_bytes(), path.name == _TABLE.name)
    out["sources"].append(str(path.relative_to(root)))
    if expected is not None and expected != digest:
        raise ValueError("复核文件指纹不符")
    return doc, canonical


def _pool(root, day, review_id, out):
    """current 只代表启动标记。无标记时优先直属日记录，不跨复核目录补证。"""
    reviews = _safe(root / "experience_reviews")
    marker = _first(reviews / "current")
    current = None
    if marker:
        current = _identifier(marker.read_text().strip())
        if not current:
            raise ValueError("启动标记无效")
        out["sources"].append("experience_reviews/current")
    run = Path("experience_pool/runs") / f"{day}.json"
    direct = _first(root / "review.json")
    if direct:
        if review_id and review_id != root.name:
            out["missing"].append("指定复核任务")
            return None
        work = root
    elif review_id or current:
        work = reviews / (review_id or current)
    elif _first(root / run, root / "runs" / run.name, root / run.name) or not reviews.is_dir():
        if _first(root / "before" / run):
            out["missing"].append("复核文件指纹清单")
            return root / "before", "before", None
        return root, "shared", None
    else:
        choices = sorted(p.name for p in reviews.iterdir()
                         if _identifier(p.name) and _first(p / "review.json")
                         and _first(p / "candidate" / run, p / "before" / run))
        if len(choices) > 1:
            out.update(status="ambiguous", summary="该来源日对应多个复核目录，请指定复核编号。",
                       review_ids=choices[:10])
            return None
        if not choices:
            return root, "shared", None
        work = reviews / choices[0]
    path = _first(work / "review.json")
    if not path:
        out["missing"].append("复核清单")
        return None
    review, _ = _read(path, root, out)
    out.update(review_id=review_id if direct else work.name, review_result=_number(review.get("result")),
               review_table_changed=_boolean(review.get("table_changed")),
               review_lane_masks_changed=_boolean(review.get("lane_masks_changed")))
    selected = current == work.name
    before = review.get("mode") == "collect" or (
        "mode" not in review and not _safe(work / "candidate").is_dir() and _safe(work / "before").is_dir()
    )
    scope = "before" if before else "current" if selected else "candidate"
    # 启动后的日更会继续写入所选池，不能再要求与准备时的快照一致。
    files = None
    if scope != "current":
        if "files" not in review:
            out["missing"].append("复核文件指纹清单")
        elif not isinstance(review["files"], dict):
            raise ValueError("复核文件指纹清单无效")
        else:
            files = review["files"]
    return work / ("before" if before else "candidate"), scope, files


def _reason(out, report, pool, item):
    road, status = out["road"], out["run_status"]
    if road:
        if out["requires_chronological_rebuild"]:
            return "该路口需按日期顺序重建，未参与本轮更新"
        if item["missing_cross"]:
            return "该路口缺配置"
        if road in report.get("queue_error_roads", []):
            return _LEARNING_LABELS["invalid_queue"]
        if item["covered"] is False:
            return "本轮未覆盖该路口"
        if item["learning_status"] in _LEARNING_LABELS and item["learning_status"] != "qualified":
            return _LEARNING_LABELS[item["learning_status"]]
        if item["qualified_samples"] == 0:
            return "该路口没有达标样本"
        if item["covered"] is None:
            # 采样前整批跳过时，重建或缺配置的结论只适用于上面已核对过的名单。
            scoped_skip = status in ("skipped_chronological_rebuild", "skipped_missing_cross_configuration")
            has_cells = status == "completed_pool_updated_no_table_change" and any(
                k.startswith(road + "/") for k in pool.get("compression", {}).get("lane_cells", {})
            )
            if scoped_skip or (status and status.startswith("completed") and not has_cells):
                out["requires_chronological_rebuild"] = None
                out["missing"].append("单口学习记录")
                return "仅有全局状态，无法确定该路口处理情况"
    if status == "completed_pool_updated_no_table_change":
        if road and "table_update_road_ids" in report and road not in report["table_update_road_ids"]:
            return "该路口仅采样，不在本轮更新范围"
        compression = pool.get("compression", {})
        cells = [v for k, v in compression.get("lane_cells", {}).items()
                 if not road or k.startswith(road + "/")]
        minimum = out["minimum_sample_count"]
        if cells and all(c.get("decision") == "insufficient_cumulative_samples" for c in cells):
            counts = [_number(c.get("sample_count")) for c in cells]
            if minimum and any(n is not None and n >= minimum for n in counts):
                out["missing"].append("一致的车道点门槛判定")
                return "门槛判定与累计样本数矛盾，需复核"
            out["insufficient_lane_cells"] = len(cells)
            if None not in counts:
                out["max_cumulative_samples"] = max(counts)
            threshold = f"（每点至少 {minimum} 个）" if minimum else ""
            return f"{len(cells)} 个车道点累计样本均未达到门槛{threshold}"
        if not road:
            if pool.get("update_allowed_lane_cells") == 0:
                return "没有允许更新的车道点"
            if (pool.get("status") == "pool_updated_threshold_not_met"
                    and compression.get("summary", {}).get("insufficient_lane_cells")):
                return "允许更新的车道点累计样本未达到门槛"
        # 达标点可能因缺旧点且禁止扩点而被保留。融合计数只按全池记录，不能套给某一口。
        eligible = {k for k, v in compression.get("lane_cells", {}).items()
                    if v.get("decision") in ("eligible_cumulative_p80", "eligible_cumulative_densest_cluster")}
        if (not road and pool.get("status") == "pool_updated_no_table_change"
                or any(not road or k.startswith(road + "/") for k in eligible)):
            blend = pool.get("blend", {})
            blended = _number(blend.get("lane_values_blended", 0))
            preserved = _number(blend.get("lane_values_preserved", 0))
            if (blended and not preserved and (not road or blended == len(eligible))
                    and not blend.get("lane_values_changed")):
                return "已有达标车道点，融合后表值未变化"
            if (not blended and preserved and (not road or preserved == len(eligible))
                    and blend.get("missing_old_or_p80_points")):
                return "已有达标车道点，缺少可配对的经验点，未融合"
            out["missing"].append("对应车道点的融合记录")
            return "已有达标车道点，全池表未变化，无法确认这些点是否实际融合"
        out["missing"].append("对应车道点的累计样本及融合记录")
        return "池已更新，无法确定表未变化的具体原因"
    return _RUNS.get(status, "无法确定本轮处理原因")


def _daily(out, report):
    road, day = out["road"], out["source_date"]
    if report.get("source_date", day) != day:
        raise ValueError("来源日不一致")
    coverage = report.get("learning_coverage", {})
    rebuild = set(report.get("rebuild_required_roads", []))
    rebuild.update(k for k, v in coverage.items() if v.get("status") == "rebuild_required")
    if any(not _ROAD.fullmatch(r) for r in rebuild):
        raise ValueError("路口编号无效")
    pool = report.get("pool_summary", {}).get("days", {}).get(day, {})
    item = _daily_roads(report, [road])[road] if road else {}
    status = report.get("status")
    if status not in _RUNS:
        out["missing"].append("可识别的日任务状态")
    release = report.get("release") or {}
    if release.get("source_metadata", {}).get("source_date", day) != day:
        out["missing"].append("同来源日发布清单")
        release = {}
    out.update(run_status=status if status in _RUNS else None,
               pool_committed=_boolean(report.get("pool_committed")),
               table_updated=_boolean(report.get("table_updated")),
               release_id=_identifier(release.get("release_id")),
               rebuild_required_roads=sorted(rebuild.intersection([road]) if road else rebuild),
               other_rebuild_count=len(rebuild - {road}) if road else None,
               requires_chronological_rebuild=road in rebuild if road else None,
               minimum_sample_count=_number(report.get("minimum_sample_count")
                                            or pool.get("compression", {}).get("minimum_sample_count")),
               qualified_samples=_number(item.get("qualified_samples") if road else report.get("candidate_count")))
    if road:
        learning = item["learning_status"]
        out.update(covered=item["covered"], learning_status=learning if learning in _LEARNING_LABELS else None,
                   stable_windows=_number(item["stable_windows"]), observations=_number(item["observations"]))
    out["reason"] = _reason(out, report, pool, item)
    notes = [out["reason"]]
    if out["qualified_samples"] is not None:
        notes.append(f"达标候选 {out['qualified_samples']} 个")
    if out["table_updated"] is not None:
        state = "日记录显示全池已更新表" if out["table_updated"] else "日记录显示全池未更新表"
        if state != out["reason"]:
            notes.append(state)
    if road and out["other_rebuild_count"]:
        notes.append(f"另有 {out['other_rebuild_count']} 个路口需按日期顺序重建")
    elif rebuild and not road:
        notes.append("另需按日期顺序重建的路口有 " + "、".join(sorted(rebuild)[:10])
                     + (f" 等 {len(rebuild)} 个" if len(rebuild) > 10 else ""))
    elif not road:
        notes.append("日记录未列出需顺序重建的路口")
    return "，".join(notes)


def _trace_scan(lines, controls, road, batch):
    # 只保留足以判定唯一性的两条依据。嵌套字段不能占用名额，同口截断行不能证明属于其他批次。
    road_field = re.compile(rb'"cross_id"\s*:\s*"' + road.encode() + rb'"')
    for n, line in lines:
        if DECISION_MARKER in line:
            yield n, line
        elif len(controls) < 2 and CONTROL_MARKER in line and road_field.search(line):
            try:
                row = json.loads(line[line.find(b"{"):])
            except (ValueError, RecursionError):
                controls.append(None)
            else:
                if isinstance(row, dict) and row.get("cross_id") == road and row.get("batch_id") == batch:
                    controls.append(row)


def _one_record(root, out, kind, path, modes, controls=None):
    name = "候选" if kind == "shadow" else "决策"
    if not path:
        out["missing"].append(name + "日志")
        return None
    package = verified_day(root)
    paths = day_traces(root, package) if package and kind == "trace" else [path]
    out["sources"].extend(str(file.relative_to(root)) for file in paths)
    road, batch_id = out["road"], out["batch_id"]
    trace = kind == "trace"
    field, at = ("intersection_id", "input_timestamp") if trace else ("road_id", "observed_at")
    audit = {}
    lines = None if package else evidence_lines(path, kind, road, batch=batch_id, with_control=trace)
    modes[kind] = "scan" if lines is None else "index"
    if trace:
        lines = _trace_scan(_full_scan(path) if lines is None else lines, controls, road, batch_id)
    records = filtered_records(
        path, field, {road}, marker=DECISION_MARKER if trace else None, audit=audit,
        lines=lines,
    )
    found = {}
    for row in records:
        if str(row.get(field)) != road or row.get("batch_id") != batch_id:
            continue
        if trace and row.get("event") != "aitc.decision":
            continue
        stamp = _stamp(row.get(at))
        if not stamp or stamp.date().isoformat() != out["source_date"]:
            continue
        if found:
            out.update(status="ambiguous", summary="同路口、同日、同批存在多条" + name + "记录，无法唯一关联。")
            return {}
        found = row
    if audit.get("state") != "read_ok":
        out["missing"].append("完整可读的" + name + "日志")
        return None  # 坏行可能是另一条同批记录，不能据此断定唯一命中。
    elif trace and found:
        out.update(decision_trace_id=_identifier(found.get("trace_id")), decision_batch_id=batch_id)
    if not found:
        out["missing"].append("同日同批" + name + "记录")
    return found


def _adjustments(out, controls, candidate, decision, revision, matched, final):
    """只报告同批有方向依据、且逐阶段保留到格式化结果的调整。"""
    road = out["road"]
    if None in controls:
        out["missing"].append("完整可读的同批阶段调整依据")
        return []
    if len(controls) > 1:
        out["missing"].append("唯一的同批阶段调整依据")
        return []
    control = controls[0] if controls else None
    if (not control or control.get("success") is not True
            or control.get("timing_source", "fine_turn") != "fine_turn"):
        return []
    fine = control.get("fine_turn") or {}
    if fine.get("experience_lane_masks_sha256") != candidate.get("experience_lane_masks_sha256"):
        out["missing"].append("与候选一致的车道覆盖版本")
        return []
    stamp = _stamp(fine.get("observed_at"))
    phases = control.get("phase_names") or []
    dispatch = decision["flow_dispatch"]
    # 同名阶段可被不同方案复用。旧记录允许缺一处编号，但调整前后都必须能定位方案。
    proof = control.get("flow_dispatch") or {}
    original = [control.get("state"), proof.get("program")]
    published = [dispatch.get("program"), decision["formatted_plan"].get("programID")]
    if (not any(p is not None for p in original) or not any(p is not None for p in published)
            or len({str(p) for p in original + published if p is not None}) != 1):
        out["missing"].append("调整与入仓一致的方案号")
        return []
    reference, proposed = fine.get("phase_reference") or [], fine.get("phase_candidate") or []
    reasons = fine.get("stage_reasons") or []
    if (not stamp or stamp.date().isoformat() != out["source_date"]
            or fine.get("input_issue") or fine.get("experience_revision") != revision
            or not 1 <= len(phases) == len(reference) == len(reasons) == len(proposed) <= 8
            or any(phases != item.get("phases", phases) or proposed != item.get("checked_greens", proposed)
                   for item in (proof, dispatch))
            or proposed != [p.get("duration") for p in final]
            or not all(_number(t) is not None for t in [*reference, *proposed])
            or decision.get("fallback_reason") or (decision.get("safety_report") or {}).get("fallback_source")):
        return []
    limited = {key: row["table_green_time"] for key, row in candidate.get("decisions", {}).items()
               if isinstance(row, dict) and row.get("status") == "over_capacity_at_max_time"
               and _number(row.get("requested_flow")) and _number(row.get("table_green_time"))
               and _number(row.get("capacity_at_selected_time")) and not row.get("fallback_source")}
    changes = []
    for i, (phase, basis, before, after) in enumerate(zip(phases, reasons, reference, proposed), 1):
        if basis == "方向经验" and before != after:
            targets, observed = fine.get("matched_targets", {}), matched
        elif basis == "超出经验容量，只加不减" and after > before:
            targets, observed = fine.get("over_capacity_targets", {}), limited
        else:
            continue
        movements = PHASE_DIRECTION_MAP.get(phase, ())
        linked = [m for m in movements if m in targets]
        if linked and all(m in observed and targets[m] == observed[m] for m in linked):
            changes.append(dict(stage=i, basis=basis, reference=before, published=after))
    return changes


def _batch(root, out, active, table, modes):
    day, road = out["source_date"], out["road"]
    shadow = f"flow_time_allocator_{day}.jsonl"
    directory = _safe(diagnostic_root(day, archive=root))
    files = [directory]
    if directory == root / "logs_data":
        files.append(root)
    package = verified_day(root, day)
    if package:
        shadow_path = root / shadow if shadow in package["files"] else None
        trace = root / f"server.log.{day}" if day_traces(root, package) else None
    else:
        shadow_path = _first(*(p / sub / shadow for p in files for sub in ("shadow", "")))
        trace = _first(*(p / name for name in (f"server.log.{day}", "server.log") for p in files))
    candidate = _one_record(root, out, "shadow", shadow_path, modes)
    if out["status"] == "ambiguous":
        return ""
    flow = []
    decision = _one_record(root, out, "trace", trace, modes, flow)
    if out["status"] == "ambiguous":
        return ""
    if not candidate and not decision:
        if candidate is not None and decision is not None:
            out["status"] = "no_match"
        return "无可关联的同日同批候选和决策"
    candidate, decision = candidate or {}, decision or {}
    revision = candidate.get("experience_road_sha256")
    revision = revision if isinstance(revision, str) and re.fullmatch("[0-9a-f]{64}", revision) else None
    row_match = None
    seen, created = _stamp(candidate.get("observed_at")), _stamp(active.get("created_at_utc"))
    if (revision and out["scope"] != "candidate" and out["manifest_matches_table"]
            and created and seen and created <= seen and table.get(road)):
        row_match = revision == _canonical_hash(table[road])
    source = candidate.get("selected_schedule_source")
    selected = source == "new" if source in ("new", "legacy") else None
    matched = matched_experience_seconds(candidate.get("decisions"))
    quality = _boolean(candidate.get("quality_passed"))
    read_nonempty = revision != _canonical_hash({}) if revision else None
    adopted_hit = (selected and quality and candidate.get("status") == "ok") if matched else None
    dispatch = decision.get("flow_dispatch") or {}
    mode = dispatch.get("mode")
    published = decision.get("status") == "published" if decision else None
    # 最终按参考表入仓时，必须逐阶段核对同批格式化结果。其余模式不能从候选秒数推断因果。
    plan = decision.get("formatted_plan") or {}
    final = plan.get("phase") or []
    if (str(plan.get("id", road)) != road
            or ("programID" in plan and "program" in dispatch and str(plan["programID"]) != str(dispatch["program"]))
            or any(_number(p.get("duration")) is None for p in final)):
        final = []
    reference = (dispatch.get("period") or {}).get("phase_times")
    unchanged = published and mode == "reference" and final and [p["duration"] for p in final] == reference
    changes = []
    if (published and final and mode in ("phase_service", "observed_flow") and selected and quality
            and candidate.get("status") == "ok" and read_nonempty):
        changes = _adjustments(out, flow, candidate, decision, revision, matched, final)
    out["batch"] = dict(
        batch_id=out["batch_id"], row_sha256=revision, row_matches_active=row_match,
        read_nonempty_row=read_nonempty, matched_seconds=matched, selected_new=selected,
        quality_passed=quality, matched_candidate_selected=adopted_hit,
        dispatch_mode=mode if mode in ("reference", "observed_flow", "phase_service", "configured", "withheld") else None,
        published=published, final_green_changed=True if changes else False if unchanged else None,
        retained_adjustments=changes,
    )
    notes = [{True: "本批读到非空经验行", False: "本批经验行为空", None: "本批读取的经验行未知"}[read_nonempty]]
    unverified = {}
    for direction, item in (candidate.get("decisions") or {}).items():
        if direction not in ("L", "R", "U", "D", "LTL", "RTL", "UTL", "DTL") or not isinstance(item, dict):
            continue
        profile = item.get("experience_profile")
        count = profile.get("unverified_lane_points") if isinstance(profile, dict) else None
        if type(count) is int and count > 0 and _number(item.get("requested_flow")):
            unverified[direction] = count
    if unverified:
        out["batch"]["unverified_lane_points"] = unverified
        notes.append("车道覆盖未证实，已排除" + "、".join(f"{k}方向{v}档" for k, v in sorted(unverified.items())))
    if row_match is not None:
        notes.append("与清单对应的路口行一致" if row_match else "与清单对应的路口行不一致")
    if matched:
        notes.append("阈值命中" + "、".join(f"{k} {v} 秒" for k, v in matched.items()))
    else:
        notes.append("无可核实的阈值命中")
    notes.append({True: "选用新候选", False: "沿用原候选", None: "候选选择未知"}[selected])
    if quality is False:
        notes.append("候选质量未通过")
    if changes:
        stages = "、".join(f"第{c['stage']}阶段由{c['reference']}秒调为{c['published']}秒" for c in changes)
        notes.append(f"最终入仓保留了经验调整（{stages}），现场执行和交通效果未知")
    elif unchanged:
        notes.append("最终按参考绿时入仓，未改变参考绿时")
    else:
        if mode == "reference":
            notes.append("调度采用分时参考")
        notes.append("无法确认经验是否改变最终绿时")
    return "，".join(notes)


def learning_evidence(root: Path, *, road: str | None, day: str, batch_id: str | None = None,
                      review_id: str | None = None, lookup_modes: dict | None = None) -> dict:
    """day 为学习来源日；可另查同一自然日的批次。二者没有隐含的版本或因果关系。"""
    result = dict(status="missing", summary="缺少对应的学习日记录。", sources=[], missing=[],
                  rebuild_required_roads=[])
    try:
        if (date.fromisoformat(day).isoformat() != day or (road is not None and not _ROAD.fullmatch(road))
                or (batch_id is not None and (not road or not re.fullmatch(r"[\w-]{1,128}", batch_id)))
                or (review_id is not None and not _identifier(review_id))):
            raise ValueError("参数错误")
        root = _safe(Path(root).absolute())
        result.update(road=road, source_date=day, review_id=review_id, batch_id=batch_id)
        package = verified_day(root)
        if package and (review_id or (batch_id and day != package["day"])):
            result["summary"] = f"当前日包只支持 {package['day']} 当日批次，不包含补训复核。"
            return result
        chosen = (root, "shared", None) if package else _pool(root, day, review_id, result)
        if not chosen:
            return result
        base, scope, expected = chosen
        result["scope"] = scope

        def read(path):
            # 导出按 files 白名单打包，解包目录可能残留其他任务的同名材料。
            if not path or expected is None:
                return _read(path, root, result)
            key = str(path.relative_to(base.parent))
            if not isinstance(expected.get(key), str):
                raise ValueError("文件不在复核清单内或缺少指纹")
            return _read(path, root, result, expected[key])

        main = base / "experience_pool/runs" / f"{day}.json"
        if package:
            runs = {root / entry["run"] for entry in package["learning"] if Path(entry["run"]).name == main.name}
            if len(runs) > 1:
                result.update(status="ambiguous", summary="日包中有多个同日学习池，无法唯一确定。")
                return result
            run = next(iter(runs), None)
        else:
            run = (_first(main, base / "runs" / main.name, base / main.name, base / "logs_data" / main.relative_to(base))
                   if scope == "shared" else _first(main))
        notes = []
        if run:
            report, _ = read(run)
            notes.append(f"{day} {_SCOPE[scope]}，" + _daily(result, report))
            if scope == "candidate" and expected is not None:
                old = expected.get("before/" + str(run.relative_to(base)))
                if isinstance(old, str) and re.fullmatch("[0-9a-f]{64}", old):
                    same = old == expected[str(run.relative_to(base.parent))]
                    result["day_record_matches_before"] = same
                    if same:
                        notes.append("日记录与补训前一致，无法证明此次补训重新处理了该日")
        else:
            result["missing"].append("来源日任务记录")
            notes.append(f"{day} {_SCOPE[scope]}缺少来源日任务记录")

        if package and not batch_id:
            result.update(status=("partial" if result["missing"] else "ok") if run else "missing",
                          summary="。".join(notes) + "。日包仅收录日志日前一日的学习任务，不能据此认定当日批次使用。")
            return result
        if package:
            active, _ = read(day_snapshot(root, package, "experience", str(_MANIFEST)))
            table, digest = read(day_snapshot(root, package, "experience", str(_TABLE)))
        else:
            active, _ = read(_first(base / _MANIFEST))
            table, digest = read(_first(base / _TABLE))
        active_day = active.get("source_metadata", {}).get("source_date")
        if not isinstance(active_day, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", active_day):
            active_day = None
        consistent = digest == active["active_sha256"] if digest and active.get("active_sha256") else None
        version = _identifier(active.get("release_id"))
        result.update(active_release_id=version if scope != "candidate" else None,
                      candidate_release_id=version if scope == "candidate" else None,
                      active_source_date=active_day if scope != "candidate" else None,
                      candidate_source_date=active_day if scope == "candidate" else None,
                      table_present=digest is not None,
                      road_present_in_table=bool(table.get(road)) if digest and road else None,
                      manifest_matches_table=consistent)
        if not package and _first(base / _MANIFEST.with_suffix(".json.pending")):
            result["manifest_matches_table"] = consistent = None
            result["missing"].append("已完成的发布清单")
            notes.append("存在待完成的发布记录")
        if not consistent:
            result["missing"].append("指纹一致的版本清单和运行表")
        if consistent is False:
            notes.append("清单与表指纹不一致")
        if result.get("table_updated") is False and result["road_present_in_table"]:
            notes.append("该池归档表中仍有该路口的经验行")
        if result["road_present_in_table"] is False:
            notes.append("该池归档表中未找到该路口的非空经验行")
        elif road and digest is None:
            notes.append("缺少归档运行表，无法核对该路口的经验行")
        if scope == "candidate":
            if result.get("review_table_changed") is not None:
                notes.append("此次补训前后全池表有变化" if result["review_table_changed"] else "此次补训前后全池表未变化")
            if result.get("review_lane_masks_changed"):
                notes.append("车道覆盖记录有更新")
            if result.get("review_result"):
                notes.append("补训未通过")
            notes.append("候选池的更新不能证明已上线")
        elif active and result["active_source_date"] and result["active_source_date"] != day:
            notes.append("清单来源日为 " + result["active_source_date"] + "，与所查来源日不同")
        if batch_id:
            notes.append(_batch(root, result, active, table, lookup_modes if lookup_modes is not None else {}))
            if result["status"] == "ambiguous":
                return result
        elif active or digest or run:
            notes.append("日记录和表文件无法证明在线批次实际使用")
        if result["status"] != "no_match" and (run or active or digest or result.get("batch")):
            result["status"] = "partial" if result["missing"] else "ok"
        if notes:
            result["summary"] = "。".join(notes) + "。"
        return result
    except (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError):
        return dict(status="error", summary="请核对查询参数、归档路径、清单内容及指纹。", sources=[],
                    missing=["有效的学习证据"], rebuild_required_roads=[])
