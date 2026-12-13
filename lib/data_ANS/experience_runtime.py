"""Server-owned daily experience-pool accumulation and table update.

The initial E_T training and buqi completion are intentionally absent here.
This module processes completed operational days while Server_AITC is running.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
from pathlib import Path
import threading

from app.config import ExperienceReleaseSettings
from app.paths import EXPERIENCE_ARTIFACT_DIR, EXPERIENCE_POOL_DIR, LOGS_DIR
from lib.intersection_strategy import PLATFORM_PHASE_ROAD_IDS, supports_online_experience_growth
from lib.data_ANS.cycle_quality import WINDOW_SECONDS
from lib.data_ANS.raw_data_cleaning import _time_seconds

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
    return {
        "state_dir": state_dir,
        "artifact_dir": artifact_dir,
        "run_manifest": state_dir / "runs" / f"{source_date_text}.json",
        "flow": log_dir / "flow" / f"{source_date_text}_flow.txt",
        "extend": log_dir / "extend" / f"{source_date_text}_extend.txt",
        "queue": log_dir / "queue" / f"{source_date_text}_queue.txt",
        "observations": artifact_dir / "observations.json",
        "normalization_report": artifact_dir / "normalization_report.json",
        "candidates": artifact_dir / "near_capacity_candidates.json",
        "pool_report": artifact_dir / "pool_update_report.json",
        "full_pool": state_dir / "online_experience_samples.json",
        "rolling_table": state_dir / "online_experience_rolling.json",
    }


def _source_signature(paths):
    """对比校验前和读取后的源文件，拒绝处理中被替换、截断或追加的日志。"""
    try:
        stats = [path.stat() for path in paths]
    except OSError:
        return None
    return [(s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns) for s in stats]


def _snapshot_lines(path, before, audit):
    # 次日日志仍在追加，每类只读本轮清洗开始前已存在的字节。
    with path.open("rb") as stream:
        if not os.path.samestat(before, os.fstat(stream.fileno())):
            raise OSError(f"次日记录打开前被替换: {path}")
        remaining = before.st_size
        audit.update(status="scanned", bytes=remaining, matched=0, invalid=0)
        while remaining:
            line = stream.readline(remaining)
            if not line:
                raise OSError(f"次日记录读取时被截断: {path}")
            remaining -= len(line)
            yield line
        after = path.stat()
        if (not os.path.samestat(before, after) or after.st_size < before.st_size
                or (after.st_size == before.st_size and after.st_mtime_ns != before.st_mtime_ns)):
            raise OSError(f"次日记录读取时被替换或改写: {path}")


def _late_lines(path, event_key, start, end, audit, before):
    """只为经验日更补取次日写入的本日事件，和主文件共用下游去重及冲突检查。"""
    try:
        for line in _snapshot_lines(path, before, audit):
            try:
                row = json.loads(line)
                event = _time_seconds(row[event_key])
                if not start <= event <= end:
                    continue
                logged = _time_seconds(row["AITC_SYS_TS"])
                if not end < logged <= end + 86400:
                    audit["invalid"] += 1
                    continue
            except (KeyError, ValueError, TypeError, OverflowError):
                audit["invalid"] += 1
                continue
            audit["matched"] += 1
            audit["first_log_time"] = min(audit.get("first_log_time", logged), logged)
            audit["last_log_time"] = max(audit.get("last_log_time", logged), logged)
            yield line
    except OSError:
        audit["status"] = "unreadable"
        raise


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


def _existing_terminal_manifest(path, source_paths=(), *, target_road_ids=(),
                                missing_crosses=None):
    manifest = _load_json(str(path), default={})
    if not isinstance(manifest, dict):
        return None
    status = str(manifest.get("status", ""))
    if status.startswith("completed") or status == "skipped_chronological_rebuild":
        completed_roads = set(manifest.get("pool_collection_road_ids", manifest.get("target_road_ids", [])))
        # 重建提示也是已核实的结论，正常重跑不能用旧的成功状态掩盖它。
        checked_roads = completed_roads | set(manifest.get("rebuild_required_roads", []))
        if (checked_roads.issuperset(target_road_ids)
                and (missing_crosses is None or missing_crosses == manifest.get("missing_crosses", []))):
            return manifest
        # 同日其他路口仍可补入；池内继续按日期、路口和样本去重。
        return None
    if status == "skipped_missing_source_data":
        missing_now = [str(source) for source in source_paths if not source.is_file()]
        if missing_now and missing_now == manifest.get("missing_files"):
            return manifest
    # 跳过不等于完成；文件或配置补齐后，下次调用重新检查，不增加后台重试。
    return None


def _run_experience_pool_day_unlocked(
    source_date, paths, runtime_path, *, release_settings=None, recheck=False,
):
    """按来源日积累经验，更新达到发布条件的运行表。"""
    target_roads = _configured_roads()
    source_paths = (paths["flow"], paths["extend"])
    if not recheck:
        terminal = _existing_terminal_manifest(
            paths["run_manifest"], source_paths, target_road_ids=target_roads,
        )
        if terminal is not None:
            return {**terminal, "report_reused": True}

    # 等锁期间源文件可能被替换。失败时不覆盖旧日记录。
    signature = _source_signature(source_paths)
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
    cross_info_path = _configured_path(
        "AITC_EXPERIENCE_CROSS_INFO", LIB_DIR / "cross_info.json",
    )
    cross_info = _load_json(str(cross_info_path), default={})
    missing_crosses = sorted(set(target_roads) - cross_info.keys())
    # 未配置的路口单独留痕，其余路口继续使用原学习和校验规则。
    target_roads = [road for road in target_roads if road in cross_info]
    if missing_crosses and not recheck:
        terminal = _existing_terminal_manifest(
            paths["run_manifest"], source_paths, target_road_ids=target_roads,
            missing_crosses=missing_crosses,
        )
        if terminal is not None:
            return {**terminal, "report_reused": True}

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
    }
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
    active_validation = validate_experience_table(
        active_table,
        cross_info,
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
    queue_path = str(paths["queue"]) if paths["queue"].is_file() else None
    next_day = source_date + dt.timedelta(days=1)
    next_day_report = {}
    late_inputs = {}
    for kind, key in (("flow", "ts"), ("extend", "time"), ("queue", "start_time")):
        path = paths[kind].with_name(f"{next_day}_{kind}.txt")
        try:
            before = path.stat()
        except FileNotFoundError:
            next_day_report[kind] = {"status": "missing"}
            continue
        except OSError:
            next_day_report[kind] = {"status": "unreadable"}
            return {**waiting, "next_day_input": next_day_report}
        next_day_report[kind] = {"status": "pending"}
        late_inputs[kind] = _late_lines(path, key, start_time, end_time, next_day_report[kind], before)
    try:
        observations, normalization_report = normalize_raw_feedback(
            flow_path=str(paths["flow"]),
            extend_path=str(paths["extend"]),
            queue_path=queue_path,
            cross_info=cross_info,
            source_date=source_date_text,
            start_time=start_time,
            end_time=end_time,
            target_cross_ids=target_roads,
            late_inputs=late_inputs,
        )
    except OSError:
        if any(entry["status"] == "unreadable" for entry in next_day_report.values()):
            return {**waiting, "next_day_input": next_day_report}
        if _source_signature(source_paths) != signature:
            return waiting
        raise
    if _source_signature(source_paths) != signature:
        return waiting
    base_report["next_day_input"] = next_day_report
    base_report["single_tail_only_lane_windows"] = normalization_report.get("summary", {}).get(
        "single_tail_only_lane_windows", 0
    )
    normalization_report["next_day_input"] = next_day_report
    candidates, conversion_stats = build_near_capacity_candidate_samples(
        observations
    )
    if processed_sources:
        # 旧版手工补录可能只处理半天。不能把另一半当成新一天再混合一次。
        late = set()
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
    updated_table, pool_report = run_daily_pool_update(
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
    release_result = None
    if changed_lanes > 0 or pool_report.get("publication_recovery_required"):
        release_settings = release_settings or ExperienceReleaseSettings()
        release_result = activate_validated_experience_table(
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
                "source_date": source_date_text,
                "candidate_count": candidate_count,
                "minimum_sample_count": minimum_samples,
                "selection_method": selection_method,
                "cluster_fraction": cluster_fraction,
                "pool_report": str(paths["pool_report"]),
            },
        )

    if release_result and (release_result.get("activated") or release_result.get("unchanged")):
        from lib.data_ANS.experience_pool import acknowledge_pool_publication
        acknowledge_pool_publication(str(paths["full_pool"]), updated_table)

    report = {
        **base_report,
        "status": (
            "completed_table_updated"
            if release_result and release_result.get("activated")
            else "completed_pool_updated_no_table_change"
        ),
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
    "reused_existing_report": "复用已有日记录",
    "completed_table_updated": "已发布经验表",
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
            if outcome is None or _existing_terminal_manifest(
                paths["run_manifest"], target_road_ids=_configured_roads(),
            ):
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
                    "source_date", "missing_files", "missing_crosses",
                    "triggered_at", "rebuild_required_roads", "observation_count",
                    "candidate_count", "minimum_sample_count", "artifacts",
                    "next_day_input", "single_tail_only_lane_windows") if key in report},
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
