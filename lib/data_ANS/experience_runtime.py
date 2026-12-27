"""Server-owned daily experience-pool accumulation and table update.

The initial E_T training and buqi completion are intentionally absent here.
This module processes completed operational days while Server_AITC is running.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
import threading

from app.config import ExperienceReleaseSettings
from app.paths import PLATFORM_ONLY, CROSS_INFO_PATH, EXPERIENCE_ARTIFACT_DIR, EXPERIENCE_POOL_DIR, LOGS_DIR
from lib.intersection_strategy import PLATFORM_PHASE_ROAD_IDS, supports_online_experience_growth
from lib.platform_flow_coverage import sensor_layout_digest
from lib.platform_timetable import leading_zero, timetable_periods
from lib.data_ANS.cycle_quality import WINDOW_SECONDS
from lib.data_ANS.lane_policy import LANE_POLICY_VERSION
from lib.data_ANS.experience_layout import Layout, learning_layout
from lib.data_ANS.experience_inputs import daily_inputs, changed_archives, source_day_signature

from lib.data_ANS.experience_pool import (
    DEFAULT_DENSE_CLUSTER_FRACTION,
    DEFAULT_POOL_SELECTION_METHOD,
    ExperiencePool,
    _candidate_sample_count,
    _load_json,
    _write_json_atomic,
    run_daily_pool_update,
)
from lib.data_ANS.experience_release import (
    _canonical_hash,
    activate_validated_experience_table,
    validate_experience_table,
)
from lib.data_ANS.raw_feedback_normalizer import (
    build_near_capacity_candidate_samples,
    normalize_raw_feedback,
)


LOGGER = logging.getLogger("ExperiencePoolRuntime")
PROJECT_ROOT = Path(__file__).resolve().parents[2]
LIB_DIR = PROJECT_ROOT / "lib"
# Persistent pool memory belongs with the deployed model assets. Large daily
# diagnostics remain under logs_data and can be cleaned independently.
DEFAULT_STATE_DIR = EXPERIENCE_POOL_DIR
DEFAULT_ARTIFACT_DIR = EXPERIENCE_ARTIFACT_DIR
DEFAULT_MIN_SAMPLE_COUNT = 30
DEFAULT_SOURCE_DAY_DELAY = 1
DEFAULT_DAILY_RUN_TIME = dt.time(12, 0)
DEFAULT_CATCHUP_DAYS = 10
# 生产启动后留出接收和配时的预热时间，显式设为 0 时只运行中午日更。
DEFAULT_INITIAL_DELAY_SECONDS = 300
# 与 V2.65 保持一致：采集 30 个路口的运行样本。
DEFAULT_POOL_COLLECTION_ROAD_IDS = frozenset({
    "1300039",
    "1300067",
    "1300070",
    "1300086",
    "1300087",
    "1300089",
    "1300094",
    "1300108",
    "1300120",
    "1300147",
    "1300153",
    "1300166",
    "1300179",
    "1300229",
    "1300230",
    "1300239",
    "1300253",
    "1300255",
    "1300266",
    "1300306",
    "1300358",
    "1300362",
    "1300364",
    "1300409",
    "2272",
    "2620",
})
# 与 V2.65 保持一致：27 个路口参与每日经验表更新（覆盖全部试点路口）。
DEFAULT_TABLE_UPDATE_ROAD_IDS = frozenset({
    "1300039",
    "1300067",
    "1300068",
    "1300069",
    "1300070",
    "1300086",
    "1300087",
    "1300089",
    "1300094",
    "1300108",
    "1300120",
    "1300147",
    "1300153",
    "1300166",
    "1300179",
    "1300229",
    "1300230",
    "1300239",
    "1300253",
    "1300255",
    "1300266",
    "1300306",
    "1300358",
    "1300362",
    "1300364",
    "1300409",
    "2272",
    "2620",
})


if PLATFORM_ONLY:
    DEFAULT_POOL_COLLECTION_ROAD_IDS = frozenset()
    DEFAULT_TABLE_UPDATE_ROAD_IDS = frozenset()


def _read_bool_env(name, default=False):
    value = os.environ.get(name)
    if value is None:
        return bool(default)
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _configured_path(name, default):
    return Path(os.environ.get(name, str(default))).resolve()


def published_experience_path() -> Path:
    """解析在线经验任务锁定和发布的运行表路径。"""
    return _configured_path(
        "AITC_EXPERIENCE_RUNTIME_TABLE", DEFAULT_STATE_DIR / "online_experience.json",
    )


def _configured_road_ids(environment_name, defaults):
    if PLATFORM_ONLY:
        return set()
    configured = os.environ.get(environment_name, "").strip()
    if configured:
        return {
            item.strip()
            for item in configured.split(",")
            if item.strip()
        }
    return {str(road_id) for road_id in defaults}


def _configured_collection_roads():
    # Update roads are always collected as well; otherwise a road selected for
    # table updates could never accumulate the evidence needed to update it.
    collection_roads = _configured_road_ids(
        "AITC_EXPERIENCE_POOL_ROADS",
        DEFAULT_POOL_COLLECTION_ROAD_IDS | PLATFORM_PHASE_ROAD_IDS,
    )
    return sorted(collection_roads | _configured_update_roads())


def _configured_update_roads():
    return _configured_road_ids(
        "AITC_EXPERIENCE_TABLE_UPDATE_ROADS",
        DEFAULT_TABLE_UPDATE_ROAD_IDS | PLATFORM_PHASE_ROAD_IDS,
    )


def _configured_roads(active_table=None):
    """Return the collection scope; ``active_table`` is kept for old callers."""
    return _configured_collection_roads()


def _source_day_bounds(source_date):
    local_tz = dt.datetime.now().astimezone().tzinfo
    start = dt.datetime.combine(source_date, dt.time.min, tzinfo=local_tz)
    end = start + dt.timedelta(days=1) - dt.timedelta(seconds=1)
    return int(start.timestamp()), int(end.timestamp())


def _run_paths(source_date, *, log_dir=None):
    source_date_text = source_date.isoformat()
    log_dir = Path(log_dir or os.environ.get("AITC_RUNTIME_OUTPUT_DIR") or LOGS_DIR)
    state_dir = _configured_path(
        "AITC_EXPERIENCE_POOL_STATE_DIR",
        DEFAULT_STATE_DIR,
    )
    artifact_root = _configured_path(
        "AITC_EXPERIENCE_POOL_ARTIFACT_DIR",
        DEFAULT_ARTIFACT_DIR,
    )
    artifact_dir = artifact_root / source_date_text
    tomorrow = source_date + dt.timedelta(days=1)
    return {
        "state_dir": state_dir,
        "artifact_dir": artifact_dir,
        "run_manifest": state_dir / "runs" / f"{source_date_text}.json",
        "flow": log_dir / "flow" / f"{source_date_text}_flow.txt",
        "extend": log_dir / "extend" / f"{source_date_text}_extend.txt",
        "queue": log_dir / "queue" / f"{source_date_text}_queue.txt",
        "next_logs": {kind: log_dir / kind / f"{tomorrow}_{kind}.txt" for kind in ("flow", "extend", "queue")},
        "observations": artifact_dir / "observations.json",
        "normalization_report": artifact_dir / "normalization_report.json",
        "candidates": artifact_dir / "near_capacity_candidates.json",
        "pool_report": artifact_dir / "pool_update_report.json",
        "full_pool": state_dir / "online_experience_samples.json",
        "rolling_table": state_dir / "online_experience_rolling.json",
    }


def _source_pair_status(paths, source_date):
    """检查两个日文件首尾的接收时间，不要求每个路口持续有车流。"""
    start_time, end_time = _source_day_bounds(source_date)
    issue = {"missing": [], "incomplete": [], "unreadable": []}
    for kind in ("flow", "extend"):
        try:
            with paths[kind].open("rb") as stream:
                head = stream.read(8192).strip().splitlines()
                stream.seek(max(0, stream.seek(0, os.SEEK_END) - 8192))
                tail = stream.read().strip().splitlines()
            first = int(json.loads(head[0])["AITC_SYS_TS"])
            last = int(json.loads(tail[-1])["AITC_SYS_TS"])
        except FileNotFoundError:
            issue["missing"].append(kind)
        except OSError:
            issue["unreadable"].append(kind)
        except (ValueError, TypeError, KeyError, IndexError, OverflowError):
            issue["incomplete"].append(kind)
        else:
            if not (start_time <= first < start_time + WINDOW_SECONDS
                    and end_time - WINDOW_SECONDS < last <= end_time):
                issue["incomplete"].append(kind)

    if any(issue.values()):
        return {"status": "waiting_complete_source_pair",
                **{key: kinds for key, kinds in issue.items() if kinds}}
    return None


@dataclass(frozen=True)
class _LearningInputs:
    path: Path
    crosses: dict
    periods: dict
    digests: dict
    layout: Layout


def _observation_signature(period):
    """只在显式首段跳过时扩展旧签名，正秒之间调时不改变观测链。"""
    stages = period.get("stage_numbers")
    original = (period.get("start"), period.get("end"), stages)
    if leading_zero(stages, period.get("phase_times")):
        return (*original, "skip_first_stage")
    return original


def _learning_inputs(roads, *, verify=False):
    """固定该日采样使用的配置。绿时上下限不参与灯态识别，不因它们变化重算。"""
    path = _configured_path("AITC_EXPERIENCE_CROSS_INFO", CROSS_INFO_PATH)
    crosses = _load_json(str(path), default={})
    periods, digests = {}, {}
    layout = learning_layout(verify=verify)
    for road in roads:
        if road not in crosses or road in layout.revoked:
            continue
        platform = supports_online_experience_growth(road)
        periods[road] = timetable_periods(road) if platform else ()
        digests[road] = _canonical_hash([
            LANE_POLICY_VERSION, sensor_layout_digest(crosses[road]), platform,
            [_observation_signature(p) for p in periods[road]],
        ])
        if road in layout.since_ns:
            digests[road] = _canonical_hash([digests[road], layout.since_ns[road]])
    return _LearningInputs(path, crosses, periods, digests, layout)


def _learning_coverage(normalized, candidates):
    """只报告实际扫描过的路口。候选数与入池、发布分开记录。"""
    coverage = {}
    cleaned = normalized.get("cleaning", {}).get("crosses", {})
    for road, audit in normalized.get("crosses", {}).items():
        tallies = audit["summary"]
        flow = cleaned[road]["flow"]
        directions = cleaned[road]["flow_coverage"]["configured_directions"]
        missing = audit["missing_lane_directions"]
        groups = candidates["roads"].get(road, {}).get("directions", {})
        count = sum(len(samples) for times in groups.values() for samples in times.values())
        stable = tallies.get("accepted_cycle_windows", 0)
        observed = tallies.get("observations", 0)
        if count:
            status = "qualified"
        elif not directions:
            status = "missing_detector"
        elif directions == missing:
            status = "missing_lane_mapping"
        elif not audit["eligible_movements"]:
            status = "no_eligible_lanes"
        elif not stable:
            status = "no_stable_windows"
        elif not flow.get("accepted"):
            status = "no_usable_flow"
        elif not observed:
            status = "no_observations"
        else:
            status = "no_qualified_samples"
        coverage[road] = {
            "status": status, "missing_lane_directions": missing,
            **{k: tallies[k] for k in ("prior_layout", "layout_boundary") if k in tallies},
            "stable_windows": stable, "observations": observed, "candidate_count": count,
            "accepted_flow": flow.get("accepted", 0), "invalid_lane": flow.get("invalid_lane", 0),
        }
    return coverage


def _existing_terminal_manifest(paths, *, target_road_ids=(), inputs=None):
    source_paths = (paths["flow"], paths["extend"])
    manifest = _load_json(str(paths["run_manifest"]), default={})
    if not isinstance(manifest, dict):
        return None
    status = str(manifest.get("status", ""))
    if status.startswith("completed") or status == "skipped_chronological_rebuild":
        completed_roads = set(manifest.get("pool_collection_road_ids", manifest.get("target_road_ids", [])))
        # 重建提示也是已核实的结论，正常重跑不能用旧的成功状态掩盖它。
        checked_roads = completed_roads | set(manifest.get("rebuild_required_roads", []))
        if (status.startswith("completed")
                and changed_archives(manifest.get("next_day_input", {}), paths["next_logs"])):
            return None
        # 已归档的旧日记录只能证明过去完成过，不能当作按新配置重新采样。
        previous = manifest.get("learning_input_sha256", {})
        if not previous and checked_roads.issuperset(target_road_ids) and any(
            not path.is_file() for path in source_paths
        ):
            return {**manifest, "historical_config_unverified": True}
        # 配置相同也可能补录了原日的过车、灯态或阻塞。旧清单有源档时复查一次。
        saved = manifest.get("source_day_input")
        if not saved or saved != source_day_signature(paths):
            return None
        inputs = inputs or _learning_inputs(target_road_ids)
        if not inputs.layout.matches(inputs.crosses):
            return None
        configured = set(inputs.digests)
        missing = set(target_road_ids) - configured - inputs.layout.revoked
        if (not checked_roads.issuperset(configured)
                or missing != set(target_road_ids).intersection(manifest.get("missing_crosses", []))):
            return None
        # 旧记录无配置指纹时，原始日志收齐后重新核对一次。已入池的差异按原规则留待重建。
        if not configured or any(previous.get(r) != inputs.digests[r] for r in configured):
            return None
        return manifest
    if status == "skipped_missing_source_data":
        missing_now = [str(source) for source in source_paths if not source.is_file()]
        if missing_now and missing_now == manifest.get("missing_files"):
            return manifest
    # 跳过不等于完成；文件或配置补齐后，下次调用重新检查，不增加后台重试。
    return None


class _LearningInputChanged(Exception):
    """采样依据已变，放弃本次更新，下一轮重新扫描。"""


def _run_experience_pool_day_unlocked(
    source_date, paths, runtime_path, *, release_settings=None, recheck=False,
):
    """按来源日积累经验，更新达到发布条件的运行表。"""
    requested_roads = _configured_roads()
    inputs = _learning_inputs(requested_roads, verify=True)
    if not recheck:
        terminal = _existing_terminal_manifest(paths, target_road_ids=requested_roads, inputs=inputs)
        if terminal is not None:
            return {**terminal, "report_reused": True}

    # 等锁期间源文件可能被替换。失败时不覆盖旧日记录。
    signature = source_day_signature(paths)
    pending = _source_pair_status(paths, source_date)
    waiting = {"status": "waiting_complete_source_pair", "pool_committed": False, "table_updated": False}
    if pending or signature is None:
        if pending and pending.get("missing") and not paths["run_manifest"].exists():
            report = {**waiting, "status": "skipped_missing_source_data",
                      "source_date": source_date.isoformat(),
                      "missing_files": [str(paths[key]) for key in pending["missing"]]}
            _write_json_atomic(str(paths["run_manifest"]), report)
            return report
        return {**waiting, **(pending or {})}
    previous = _load_json(str(paths["run_manifest"]), default={})
    if not isinstance(previous, dict):
        previous = {}
    previous_source = previous.get("source_day_input", {})
    old_queue = previous_source.get("queue")
    if old_queue and old_queue["bytes"]:
        # 先前用于排除阻塞的文件丢失或被截断，不能把同一窗口重新判为可学习。
        queue = signature["queue"]
        if queue is None:
            return {**waiting, "missing": ["queue"]}
        if queue["bytes"] < old_queue["bytes"]:
            return {**waiting, "incomplete": ["queue"]}
    cross_info_path, cross_info = inputs.path, inputs.crosses
    layout = inputs.layout
    if not layout.matches(cross_info):
        return {**waiting, "status": "waiting_stable_learning_configuration",
                "reason": "unverified_layout_history"}
    missing_crosses = sorted(set(requested_roads) - cross_info.keys() - layout.revoked)
    target_roads = list(inputs.digests)

    rebuild_required_roads = []
    processed_sources = {}
    if target_roads and paths["full_pool"].is_file():
        pool = ExperiencePool(_load_json(str(paths["full_pool"]), default={}))
        rebuild_required_roads = pool.roads_requiring_chronological_rebuild(source_date, target_roads)
        processed_sources = pool.processed_lane_samples(source_date, target_roads)
        del pool
        if rebuild_required_roads:
            late = set(rebuild_required_roads)
            target_roads = [road for road in target_roads if road not in late]

    source_date_text = source_date.isoformat()
    base_report = {
        "schema_version": 1,
        "source_date": source_date_text,
        "triggered_at": dt.datetime.now().astimezone().isoformat(),
        "source_day_delay": DEFAULT_SOURCE_DAY_DELAY,
        "learning_input_sha256": inputs.digests,
        "source_day_input": signature,
    }
    if layout.revoked:
        base_report["revoked_roads"] = sorted(layout.revoked)
    if layout.since_ns:
        base_report["layout_since_ns"] = layout.since_ns
    if previous_source and previous_source != signature:
        base_report["source_day_changed"] = [k for k, v in signature.items() if previous_source.get(k) != v]
    if missing_crosses:
        base_report["missing_crosses"] = missing_crosses
    if rebuild_required_roads:
        base_report["rebuild_required_roads"] = rebuild_required_roads
    if not target_roads:
        report = {
            **base_report,
            "pool_committed": False,
            "table_updated": False,
        }
        if rebuild_required_roads:
            report["status"] = "skipped_chronological_rebuild"
        else:
            report["status"] = "skipped_missing_cross_configuration"
        _write_json_atomic(str(paths["run_manifest"]), report)
        return report

    active_table = _load_json(str(runtime_path), default={})
    update_roads = _configured_update_roads().intersection(target_roads)
    # 缺配置本身不能证明撤销。旧表只允许已正式撤销的旧行使用可校验的历史布局。
    archived = {r: layout.historical[r] for r in layout.revoked if r in layout.historical}
    active_validation = validate_experience_table(
        active_table,
        {**archived, **cross_info},
        allow_legacy_records=True,
    )
    # 首次启动允许空字典进入原始数据积累；非空损坏表仍拒绝处理。
    # 激活候选表时仍执行完整校验，不向配时链路发布空表。
    bootstrap_empty_table = isinstance(active_table, dict) and not active_table
    if not bootstrap_empty_table and not active_validation["valid"]:
        report = {
            **base_report,
            "status": "skipped_invalid_active_table",
            "active_table": str(runtime_path),
            "validation": active_validation,
            "pool_committed": False,
            "table_updated": False,
        }
        _write_json_atomic(str(paths["run_manifest"]), report)
        return report

    start_time, end_time = _source_day_bounds(source_date)
    queue_path = str(paths["queue"]) if signature["queue"] is not None else None
    next_day_report = {}
    previous_inputs = previous.get("next_day_input", {})
    if previous.get("learning_input_sha256"):
        hashes = previous["learning_input_sha256"]
        changed = sorted(r for r, digest in inputs.digests.items() if r in hashes and hashes[r] != digest)
        if changed:
            base_report["learning_input_changed"] = changed
    if previous_inputs:
        changes = changed_archives(previous_inputs, paths["next_logs"])
        if changes:
            base_report["next_day_changed"] = changes
    try:
        input_rows = daily_inputs(paths, start_time, end_time, next_day_report, previous_inputs)
        observations, normalization_report = normalize_raw_feedback(
            flow_path=str(paths["flow"]),
            extend_path=str(paths["extend"]),
            queue_path=queue_path,
            cross_info=cross_info,
            source_date=source_date_text,
            start_time=start_time,
            end_time=end_time,
            target_cross_ids=target_roads,
            input_rows=input_rows,
            periods_by_road=inputs.periods,
            layout_since_ns=layout.since_ns,
        )
    except OSError:
        if any(entry["status"] == "unreadable" for entry in next_day_report.values()):
            return {**waiting, "next_day_input": next_day_report}
        if source_day_signature(paths) != signature:
            return waiting
        raise
    if source_day_signature(paths) != signature:
        return waiting
    # 首扫和补档都检查已读的排队证据。无法确定来源的坏行保留旧记录，能定位的仅暂缓对应路口。
    queue_stats = normalization_report.get("queue", {})
    errors = {key: queue_stats[key] for key in (
        "invalid_json_or_fields", "invalid_lane_rows", "invalid_lane_value",
        "invalid_lane", "conflicting_lane_second",
    ) if queue_stats.get(key)}
    if errors:
        affected = set(queue_stats.get("error_road_ids", ()))
        if queue_stats.get("unattributed_errors") or not affected or affected.issuperset(target_roads):
            return {**waiting, "unreadable": ["queue"], "queue_errors": errors}
        base_report.update(queue_error_roads=sorted(affected), queue_errors=errors)
        target_roads = [road for road in target_roads if road not in affected]
        update_roads -= affected
        observations = [row for row in observations if row["CrossId"] not in affected]
        for road in affected:
            processed_sources.pop(road, None)
    # 扫描大文件期间若映射或有效阶段链被替换，留待下次按一致配置处理。
    def stable_layout():
        current = _learning_inputs(requested_roads)
        return (current.digests == inputs.digests and current.layout == layout
                and current.layout.matches(current.crosses))

    if not stable_layout():
        return {**waiting, "status": "waiting_stable_learning_configuration"}
    for kind, item in next_day_report.items():
        old = previous_inputs.get(kind, {})
        if (item.get("deferred_tail_bytes") and
                item["bytes"] - item["deferred_tail_bytes"] < old.get("bytes", 0) - old.get("deferred_tail_bytes", 0)):
            item.update(status="unreadable", error="此前已读的次日完整记录现已被截断")
            return {**waiting, "next_day_input": next_day_report}
    base_report["next_day_input"] = next_day_report
    base_report["single_tail_only_lane_windows"] = normalization_report.get("summary", {}).get(
        "single_tail_only_lane_windows", 0
    )
    normalization_report["next_day_input"] = next_day_report
    candidates, conversion_stats = build_near_capacity_candidate_samples(
        observations
    )
    # 保存筛选结果，再独立判断本日能否入池。待重建路口也保留采样证据。
    base_report["learning_coverage"] = _learning_coverage(normalization_report, candidates)
    for road in base_report.get("queue_error_roads", ()):
        base_report["learning_coverage"][road]["status"] = "invalid_queue"
    # 旧清单无指纹时，同样的灯态可能因阶段重排而产生此前没有的候选。
    # 已结算路口先核对历史配置，强制复查也不能当作该日首次采样。
    unverified = set(previous.get("unverified_history_roads", []))
    if not previous.get("learning_input_sha256") and str(previous.get("status", "")).startswith("completed"):
        unverified.update(previous.get("pool_collection_road_ids", previous.get("target_road_ids", [])))
    unverified = unverified.intersection(candidates["roads"]) - processed_sources.keys()
    if unverified:
        base_report["unverified_history_roads"] = sorted(unverified)
    if processed_sources or unverified:
        # 旧版手工补录可能只处理半天。不能把另一半当成新一天再混合一次。
        late = set(unverified)
        for road, known in processed_sources.items():
            current = {
                (sample["source_id"], lane, sample["flow"][lane])
                for times in candidates["roads"].get(road, {}).get("directions", {}).values()
                for samples in times.values() for sample in samples
                for lane in sample["metadata"]["capacity_lane_indexes"]
            }
            if current != known:
                late.add(road)
        if late:
            base_report["rebuild_required_roads"] = sorted(late.union(rebuild_required_roads))
            target_roads = [road for road in target_roads if road not in late]
            if not target_roads:
                report = {**base_report, "status": "skipped_chronological_rebuild",
                          "candidate_count": _candidate_sample_count(candidates),
                          "pool_committed": False, "table_updated": False}
                _write_json_atomic(str(paths["run_manifest"]), report)
                return report
            update_roads -= late
            observations = [row for row in observations if row["CrossId"] not in late]
            candidates, conversion_stats = build_near_capacity_candidate_samples(observations)
    normalization_report["candidate_conversion"] = conversion_stats
    _write_json_atomic(str(paths["observations"]), observations)
    _write_json_atomic(
        str(paths["normalization_report"]),
        normalization_report,
    )
    _write_json_atomic(str(paths["candidates"]), candidates)

    candidate_count = _candidate_sample_count(candidates)
    if candidate_count == 0:
        report = {
            **base_report,
            "status": "completed_no_qualified_samples",
            "target_road_ids": target_roads,
            "pool_collection_road_ids": target_roads,
            "table_update_road_ids": sorted(update_roads),
            "observation_count": len(observations),
            "candidate_count": 0,
            "pool_committed": False,
            "table_updated": False,
            "artifacts": {
                "observations": str(paths["observations"]),
                "normalization_report": str(paths["normalization_report"]),
                "candidates": str(paths["candidates"]),
            },
        }
        _write_json_atomic(str(paths["run_manifest"]), report)
        return report

    minimum_samples = int(
        os.environ.get(
            "AITC_EXPERIENCE_POOL_MIN_SAMPLES",
            DEFAULT_MIN_SAMPLE_COUNT,
        )
    )
    selection_method = os.environ.get(
        "AITC_EXPERIENCE_POOL_SELECTION_METHOD",
        DEFAULT_POOL_SELECTION_METHOD,
    ).strip().lower()
    cluster_fraction = float(
        os.environ.get(
            "AITC_EXPERIENCE_POOL_CLUSTER_FRACTION",
            DEFAULT_DENSE_CLUSTER_FRACTION,
        )
    )
    def verify_inputs():
        if source_day_signature(paths) != signature:
            raise _LearningInputChanged("waiting_complete_source_pair")
        if not stable_layout():
            raise _LearningInputChanged("waiting_stable_learning_configuration")

    # 池和滚动表以 replace 写入。锁内保留旧文件硬链接，复核失败时恢复，
    # 以免下次启动把过期资料当成中断待发布的版本。普通断电恢复仍沿用原流程。
    with tempfile.TemporaryDirectory(dir=paths["full_pool"].parent) as saved:
        files = (paths["full_pool"], paths["rolling_table"])
        for path in files:
            if path.exists():
                try:
                    os.link(path, Path(saved) / path.name)
                except OSError:
                    shutil.copyfile(path, Path(saved) / path.name)
        try:
            release_settings = release_settings or ExperienceReleaseSettings()
            manifest = _load_json(str(release_settings.active_manifest_path), default={})
            table_hash = _canonical_hash(active_table)
            active_masks = (manifest.get("seeded_point_lane_masks")
                            if manifest.get("active_sha256") == table_hash else None)
            stale = layout.stale(manifest, table_hash)
            if stale.intersection(active_table):
                base_report["isolated_experience_roads"] = sorted(stale.intersection(active_table))
            updated_table, pool_report = run_daily_pool_update(
                layout_since_ns=layout.since_ns, reset_roads=stale,
                before_commit=verify_inputs,
                active_seeded_point_lane_masks=active_masks,
                candidate_samples_path=str(paths["candidates"]),
                full_pool_path=str(paths["full_pool"]),
                old_table_path=str(runtime_path),
                output_path=str(paths["rolling_table"]),
                report_path=str(paths["pool_report"]),
                min_sample_count=minimum_samples,
                update_road_ids=update_roads,
                authoritative_old_table=True,
                selection_method=selection_method,
                cluster_fraction=cluster_fraction,
                new_point_road_ids={road for road in update_roads if supports_online_experience_growth(road)},
            )
            changed_lanes = int(
                pool_report.get("blend", {}).get("lane_values_changed", 0)
            )
            verify_inputs()
            release_result = None
            masks = pool_report.pop("seeded_point_lane_masks", None)
            if changed_lanes > 0 or pool_report.get("lane_masks_changed") or pool_report.get("publication_recovery_required"):
                release_result = activate_validated_experience_table(
                    before_activate=verify_inputs,
                    seeded_point_lane_masks=masks,
                    table=updated_table,
                    runtime_path=str(runtime_path),
                    cross_info_path=str(cross_info_path),
                    versions_dir=str(release_settings.versions_dir.resolve()),
                    manifest_path=str(release_settings.active_manifest_path),
                    release_kind="daily_experience_pool",
                    required_road_ids=[
                        road for road in update_roads if road in updated_table
                    ],
                    allow_legacy_records=True,
                    require_manifest=True,
                    source_metadata={
                        **({"layout_since_ns": layout.since_ns} if layout.since_ns else {}),
                        "source_date": source_date_text,
                        "candidate_count": candidate_count,
                        "minimum_sample_count": minimum_samples,
                        "selection_method": selection_method,
                        "cluster_fraction": cluster_fraction,
                        "pool_report": str(paths["pool_report"]),
                    },
                )
        except _LearningInputChanged as changed:
            for path in files:
                previous_file = Path(saved) / path.name
                if previous_file.exists():
                    os.replace(previous_file, path)
                else:
                    path.unlink(missing_ok=True)
            return {**waiting, "status": str(changed)}

    if release_result and (release_result.get("activated") or release_result.get("unchanged")):
        from lib.data_ANS.experience_pool import acknowledge_pool_publication
        acknowledge_pool_publication(str(paths["full_pool"]), updated_table)

    if release_result and release_result.get("activated"):
        status = "completed_table_updated"
    elif pool_report["days"][source_date_text]["status"] == "already_applied":
        status = "completed_already_applied"
    else:
        status = "completed_pool_updated_no_table_change"
    report = {
        **base_report,
        "status": status,
        "target_road_ids": target_roads,
        "pool_collection_road_ids": target_roads,
        "table_update_road_ids": sorted(update_roads),
        "observation_count": len(observations),
        "candidate_count": candidate_count,
        "minimum_sample_count": minimum_samples,
        "selection_method": selection_method,
        "cluster_fraction": cluster_fraction,
        "pool_committed": True,
        "table_updated": bool(
            release_result and release_result.get("activated")
        ),
        "pool_summary": pool_report,
        "release": (
            release_result.get("manifest") if release_result else None
        ),
        "artifacts": {
            "observations": str(paths["observations"]),
            "normalization_report": str(paths["normalization_report"]),
            "candidates": str(paths["candidates"]),
            "pool_report": str(paths["pool_report"]),
            "full_pool": str(paths["full_pool"]),
            "rolling_table": str(paths["rolling_table"]),
        },
    }
    _write_json_atomic(str(paths["run_manifest"]), report)
    return report


def run_experience_pool_day(source_date, *, release_settings=None, recheck=False, log_dir=None):
    """共享池锁覆盖读取运行表、更新样本和最终发布，防止调度与手工补训覆盖彼此。"""
    from lib.data_ANS.experience_pool import pool_update_lock
    if isinstance(source_date, str):
        source_date = dt.date.fromisoformat(source_date)
    if not isinstance(source_date, dt.date):
        raise TypeError("source_date must be a date or ISO date string")
    runtime_path = published_experience_path()
    paths = _run_paths(source_date, log_dir=log_dir)
    with pool_update_lock(paths["full_pool"]), pool_update_lock(runtime_path):
        return _run_experience_pool_day_unlocked(
            source_date, paths, runtime_path, release_settings=release_settings, recheck=recheck,
        )


def _run_execution_summary(report):
    """描述本次执行，历史报告只提供来源日的处理状态。"""
    if report.get("report_reused"):
        return {
            "status": "reused_existing_report",
            "previous_status": report["status"],
            "pool_committed": False,
            "table_updated": False,
        }
    return {key: report[key] for key in ("status", "pool_committed", "table_updated") if key in report}


_CATCHUP_PROGRESS_LABELS = {
    "waiting_complete_source_pair": "待数据收齐",
    "waiting_stable_learning_configuration": "采样配置变化，本日暂缓",
    "reused_existing_report": "复用已有日记录",
    "completed_table_updated": "已发布经验表",
    "completed_already_applied": "已复核，样本已入池，未重复积累",
    "completed_pool_updated_no_table_change": "已积累经验",
    "completed_no_qualified_samples": "无达标样本",
    "skipped_missing_source_data": "待数据收齐",
    "skipped_chronological_rebuild": "待按日期重建",
    "skipped_invalid_active_table": "经验表校验未通过",
    "run_failed_or_busy": "任务失败或已在运行，本轮结束",
}


class ExperiencePoolScheduler:
    """Server-owned scheduler with an optional initial run and noon runs."""

    def __init__(self, logger=None, *, release_settings=None, log_dir=None, production=True):
        self.logger = logger or LOGGER
        self.release_settings = release_settings
        self.log_dir = log_dir
        self._default_startup_delay = DEFAULT_INITIAL_DELAY_SECONDS if production else 0
        self._stop_event = threading.Event()
        self._thread = None
        self._run_lock = threading.Lock()

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self.logger.info("experience_pool_schedule %s", json.dumps({
            "source_day_delay": DEFAULT_SOURCE_DAY_DELAY,
            "daily_run_time": DEFAULT_DAILY_RUN_TIME.isoformat(),
            "next_daily_run_in_seconds": round(self.seconds_until_next_daily_run()),
            "initial_delay_seconds": self.initial_delay_seconds(),
            "catchup_days": DEFAULT_CATCHUP_DAYS,
            "minimum_samples": os.environ.get("AITC_EXPERIENCE_POOL_MIN_SAMPLES", str(DEFAULT_MIN_SAMPLE_COUNT)),
            "collection_roads": _configured_collection_roads(),
            "update_roads": sorted(_configured_update_roads()),
        }, separators=(",", ":")))
        self._thread = threading.Thread(
            target=self._run_loop,
            name="experience-pool-daily-noon",
            daemon=True,
        )
        self._thread.start()

    def stop(self):
        self._stop_event.set()

    @staticmethod
    def source_date_for_run(run_date):
        return run_date - dt.timedelta(days=DEFAULT_SOURCE_DAY_DELAY)

    @staticmethod
    def seconds_until_next_daily_run(now=None):
        now = now or dt.datetime.now().astimezone()
        next_run = dt.datetime.combine(
            now.date(),
            DEFAULT_DAILY_RUN_TIME,
            tzinfo=now.tzinfo,
        )
        if next_run <= now:
            next_run += dt.timedelta(days=1)
        return max(0.0, (next_run - now).total_seconds())

    def initial_delay_seconds(self):
        raw_value = os.environ.get(
            "AITC_EXPERIENCE_POOL_INITIAL_DELAY_SECONDS",
            str(self._default_startup_delay),
        )
        try:
            return max(0.0, float(raw_value))
        except (TypeError, ValueError):
            return float(self._default_startup_delay)

    def _log_catchup_progress(self, title, checked, detail):
        bar = "#" * checked + "-" * (DEFAULT_CATCHUP_DAYS - checked)
        self.logger.info("%s [%s] 已检查 %d/%d %s", title, bar, checked, DEFAULT_CATCHUP_DAYS, detail)

    def run_catchup(self, run_date=None, *, startup=False):
        """同一任务串行补齐近期来源日，沿用日更去重和发布校验。"""
        run_date = run_date or dt.datetime.now().astimezone().date()
        last = self.source_date_for_run(run_date)
        first = last - dt.timedelta(days=DEFAULT_CATCHUP_DAYS - 1)
        title = "启动预热补训" if startup else "定时补训"
        days = {}
        self._log_catchup_progress(title, 0, f"检查 {first} 至 {last} 的来源日")
        for offset in reversed(range(DEFAULT_CATCHUP_DAYS)):
            if self._stop_event.is_set():
                self._log_catchup_progress(title, len(days), "服务停止，本轮结束")
                break
            source_date = last - dt.timedelta(days=offset)
            paths = _run_paths(source_date, log_dir=self.log_dir)
            outcome = _source_pair_status(paths, source_date)
            if outcome is None or _existing_terminal_manifest(paths, target_road_ids=_configured_roads()):
                report = self.run_for_date(source_date=source_date)
                outcome = {"status": "run_failed_or_busy"} if report is None else {
                    **_run_execution_summary(report),
                    **{key: report[key] for key in ("candidate_count", "rebuild_required_roads")
                       if key in report},
                }
            days[source_date.isoformat()] = outcome
            status = outcome.get("status", "已检查")
            self._log_catchup_progress(
                title, len(days), f"{source_date} {_CATCHUP_PROGRESS_LABELS.get(status, status)}",
            )
            if status == "run_failed_or_busy":
                break
        self.logger.info("experience_pool_catchup %s", json.dumps(days, separators=(",", ":")))
        return days

    def run_for_date(self, run_date=None, source_date=None):
        if source_date is None:
            run_date = run_date or dt.datetime.now().astimezone().date()
            source_date = self.source_date_for_run(run_date)
        elif isinstance(source_date, str):
            source_date = dt.date.fromisoformat(source_date)
        if not self._run_lock.acquire(blocking=False):
            self.logger.warning("Experience pool daily task is already running")
            return None
        try:
            report = run_experience_pool_day(
                source_date, release_settings=self.release_settings, log_dir=self.log_dir,
            )
            pool = {} if report.get("report_reused") else report.get("pool_summary", {})
            self.logger.info("experience_pool_run %s", json.dumps({
                **_run_execution_summary(report),
                **{key: report[key] for key in (
                    "source_date", "missing_files", "missing", "incomplete", "source_day_changed",
                    "missing_crosses", "historical_config_unverified",
                    "unverified_history_roads",
                    "triggered_at", "rebuild_required_roads", "observation_count", "learning_input_changed",
                    "candidate_count", "minimum_sample_count", "artifacts",
                    "next_day_input", "next_day_changed", "single_tail_only_lane_windows") if key in report},
                "missing_lane_mappings": {
                    road: item["missing_lane_directions"]
                    for road, item in report.get("learning_coverage", {}).items()
                    if item["missing_lane_directions"]
                },
                "accumulation": pool.get("accumulation", {}),
                "blend": pool.get("blend", {}),
                "days": {day: {
                    "status": item.get("status"),
                    "eligible_lane_cells": item.get("compression", {}).get("summary", {}).get("eligible_lane_cells"),
                } for day, item in pool.get("days", {}).items()},
                "validation_errors": report.get("validation", {}).get("errors", [])[:10],
            }, separators=(",", ":")))
            return report
        except Exception:
            self.logger.exception(
                "Experience pool daily task failed: source_date=%s",
                source_date,
            )
            return None
        finally:
            self._run_lock.release()

    def _run_loop(self):
        initial_delay = self.initial_delay_seconds()
        if initial_delay > 0:
            self.logger.info(
                "启动预热补训将在 %.0f 秒后开始",
                initial_delay,
            )
            if self._stop_event.wait(initial_delay):
                return
            test_source_date = os.environ.get(
                "AITC_EXPERIENCE_POOL_TEST_SOURCE_DATE",
                "",
            ).strip()
            if test_source_date:
                self.run_for_date(source_date=test_source_date)
            else:
                self.run_catchup(startup=True)

        while not self._stop_event.is_set():
            wait_seconds = self.seconds_until_next_daily_run()
            if self._stop_event.wait(wait_seconds):
                return
            self.run_catchup()


def start_experience_pool_scheduler(logger=None):
    if not _read_bool_env("AITC_EXPERIENCE_POOL_ENABLED", default=True):
        (logger or LOGGER).info("Experience pool scheduler is disabled")
        return None
    scheduler = ExperiencePoolScheduler(logger=logger)
    scheduler.start()
    return scheduler
