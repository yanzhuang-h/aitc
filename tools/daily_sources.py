"""按北京时间收集闭合历史。只读共享实例，不导入当前运行配置或打开清单中的绝对路径。"""

from datetime import date, datetime, time, timedelta
import fcntl
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from app import config_store

DAY_NS = 86_400_000_000_000
CONFIG = "config_versions"
EXPERIENCE = "experience_history"
TABLE = "experience_pool/online_experience.json"
MANIFEST = "experience_versions/active_manifest.json"
FLAGS = {
    "AITC_ENABLE_PREDICTION_SCHEDULER", "AITC_CONTROL_SNAPSHOT_ENABLED", "AITC_DECISION_INTERVAL_SECONDS",
    "AITC_FLOW_ALLOCATOR_PILOT_MODE", "AITC_FLOW_ALLOCATOR_PILOT_ROADS",
    "AITC_FLOW_ALLOCATOR_SHADOW_ENABLED", "AITC_FLOW_ALLOCATOR_SHADOW_ROADS",
    "AITC_CONFIG_SYNC_TASKS", "AITC_ENABLE_CONFIG_SYNC", "AITC_EXPERIENCE_POOL_ENABLED",
    "AITC_GREEN_WAVE_SHADOW_ENABLED",
}
RUN_KEYS = {"boot_id", "started_ns", "stopped_ns", "release", "pool", "flags", "config_id", "experience_id"}
COMPLETED = {"completed_table_updated", "completed_already_applied", "completed_pool_updated_no_table_change",
             "completed_no_qualified_samples"}


def _id(value):
    return isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value)


def _plain(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]*", value)


def _checked(path):
    if path.resolve() != path or path.is_symlink():
        raise ValueError("归档来源含链接或越界")
    return path


def _stamp(path):
    obj = _checked(path).stat()
    if not path.is_file():
        raise ValueError("归档来源并非普通文件")
    return obj.st_dev, obj.st_ino, obj.st_size, obj.st_mtime_ns, obj.st_ctime_ns


def _object(path):
    _stamp(path)
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict):
        raise ValueError("元数据必须是对象")
    return data


def _digest(path):
    with _checked(path).open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _config_name(name):
    return (name in (*config_store.FILES, config_store.CONTROLLER)
            or re.fullmatch(re.escape(config_store.SCHEDULE)
                            + r"/(?:Time_schedule_(?:weekend_)?[0-9]+|FIne_turn(?:_weekend)?|"
                              r"Outer_time_schedule|time_schedule_manifest)\.json", name))


def _snapshot_files(shared, kind, identity):
    if not _id(identity):
        raise ValueError("缺少有效快照 ID")
    folder = shared / kind / identity
    manifest = folder / "manifest.json"
    hashes = _object(manifest)
    if sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest() != identity:
        raise ValueError("快照 ID 不符")
    if kind == CONFIG:
        if not set(config_store.REQUIRED).issubset(hashes) or not all(map(_config_name, hashes)):
            raise ValueError("配置快照白名单或完整性错误")
        config_store.validate(folder / "files")
    else:
        if not {TABLE, MANIFEST}.issubset(hashes) or not all(
            name in (TABLE, MANIFEST) or re.fullmatch(r"experience_versions/experience_[\w.-]+\.json", name)
            for name in hashes
        ):
            raise ValueError("经验快照白名单或完整性错误")
        active = _object(folder / "files" / MANIFEST)
        for key, digest_key in (("version_path", "active_sha256"), ("rollback_version_path", "previous_sha256")):
            expected = active.get(digest_key)
            if key == "rollback_version_path" and not expected:
                continue
            name = active.get(key)
            if not isinstance(name, str) or not _id(expected):
                raise ValueError("经验版本记录缺项")
            relative = f"experience_versions/{Path(name).name}"
            if relative not in hashes:
                raise ValueError("经验版本快照缺失")
            for entry in ([relative, TABLE] if key == "version_path" else [relative]):
                data = _object(folder / "files" / entry)
                canonical = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                if sha256(canonical.encode()).hexdigest() != expected:
                    raise ValueError("经验表和版本清单冲突")
    files = [manifest]
    for name, expected in hashes.items():
        path = folder / "files" / name
        if not _id(expected) or _digest(path) != expected:
            raise ValueError("快照散列不符")
        files.append(path)
    return files


def _events(shared, kind, end, gap):
    root = shared / kind
    rows = []
    path = root / "events.jsonl"
    try:
        limit = _stamp(path)[2]
        if kind == CONFIG:
            active = _object(root / "active.json")
            limit = active.get("events_end", limit)
            if type(limit) is not int or limit != path.stat().st_size or (root / "pending.json").exists():
                gap("配置历史存在未闭合写入，请稍后重试")
            if type(limit) is not int or not 0 <= limit <= path.stat().st_size:
                raise ValueError("事件边界损坏")
        previous = None
        with path.open("rb") as stream:
            while stream.tell() < limit:
                raw = stream.readline()
                row = json.loads(raw)
                if (stream.tell() > limit or not raw.endswith(b"\n") or not isinstance(row, dict)
                        or type(row.get("at_ns")) is not int
                        or (kind == CONFIG and not _id(row.get("id")))
                        or (kind == EXPERIENCE and not _plain(row.get("boot_id")))):
                    raise ValueError("事件格式异常")
                if kind == EXPERIENCE and not _id(row.get("id")):
                    row["id"] = None
                if kind == CONFIG and row.get("previous") != previous:
                    gap("配置修订链不连续")
                previous = row["id"]
                if row["at_ns"] < end:
                    rows.append(row)
        if kind == CONFIG and previous != active.get("id"):
            gap("配置历史尾部与已提交指针不符")
    except (OSError, ValueError, RuntimeError):
        gap(f"{kind} 事件历史缺失或损坏")
    return sorted(rows, key=lambda row: row["at_ns"])


def _runs(shared, start, end, gap):
    result = []
    folder = _checked(shared / "server_logs")
    for directory in sorted(folder.iterdir()) if folder.is_dir() else []:
        if directory.is_symlink():
            gap("启动段目录中发现链接")
            continue
        if not directory.is_dir():
            continue
        try:
            data = _object(directory / "run.json")
            begin = data["started_ns"]
            stop = data.get("stopped_ns")
            if type(begin) is not int or (stop is not None and (type(stop) is not int or stop <= begin)):
                raise ValueError("启动段边界异常")
            if begin >= end or (stop is not None and stop <= start):
                continue
            boundary = _checked(directory / "stop_bound.json")
            if stop is None and boundary.is_file():
                upper = _object(boundary)["not_running_by_ns"]
                if type(upper) is not int or upper <= begin:
                    raise ValueError("启动段上界异常")
                if upper <= start:
                    continue
                if upper < end:
                    gap(f"启动段 {directory.name} 异常结束，仅有停止上界 {upper}")
            if (not _plain(directory.name) or data["boot_id"] != directory.name or data.keys() - RUN_KEYS
                    or not isinstance(data["release"], dict) or set(data["release"]) != {"version", "commit"}
                    or not all(_plain(v) for v in data["release"].values())
                    or not isinstance(data["flags"], dict) or data["flags"].keys() - FLAGS
                    or any(not isinstance(v, (str, int, float, bool)) for v in data["flags"].values())
                    or any(data.get(k) is not None and not _id(data[k]) for k in ("config_id", "experience_id"))
                    or not isinstance(data["pool"], str) or not re.fullmatch(
                        r"\.|experience_reviews/[a-zA-Z0-9_-][a-zA-Z0-9_.-]*/candidate", data["pool"])):
                raise ValueError("启动段元信息异常")
            result.append(data)
        except (ValueError, KeyError, RuntimeError, OSError):
            gap("启动段元信息缺失、损坏或含未授权字段")
    return sorted(result, key=lambda run: run["started_ns"])


def _timeline(runs, configs, experiences, start, end, gap):
    # 先继承跨午夜进程的日初基线，再按事件时钟推进。停机及重叠均不猜版本。
    points = {start}
    for run in runs:
        points.update(x for x in (run["started_ns"], run.get("stopped_ns")) if x and start <= x < end)
    points.update(row["at_ns"] for row in (*configs, *experiences) if row["at_ns"] >= start)
    timeline = []
    ci = ei = 0
    cfg = None
    latest = {}
    for at in sorted(points):
        while ci < len(configs) and configs[ci]["at_ns"] <= at:
            cfg = configs[ci]
            ci += 1
        while ei < len(experiences) and experiences[ei]["at_ns"] <= at:
            event = experiences[ei]
            latest[event.get("boot_id")] = event["id"]
            ei += 1
        matches = [r for r in runs if r["started_ns"] <= at < (r.get("stopped_ns") or end)]
        point = dict(at_ns=at, boot_id=None, commit=None, config_id=None, experience_id=None)
        if len(matches) == 1:
            run = matches[0]
            boot = run["boot_id"]
            point.update(boot_id=boot, commit=run["release"]["commit"],
                         config_id=cfg["id"] if cfg and cfg["at_ns"] >= run["started_ns"] else run.get("config_id"),
                         experience_id=latest.get(boot, run.get("experience_id")))
        else:
            gap(f"启动段{'重叠' if matches else '缺失'}，起点 {at}")
        timeline.append(point)
    return timeline


def _pending_publication(path):
    # 样本池可能很大，不能为检查单个字段把整张表载入内存。
    previous = b""
    with _checked(path).open("rb") as stream:
        while data := stream.read(1024 * 1024):
            if re.search(rb'"pending_publication"\s*:\s*true\b', previous + data):
                return True
            previous = data[-128:]
    return False


def _pool_idle(root):
    # 仅探测已存在的生产锁，不创建锁。大文件复制全过程不占用学习写锁。
    if _checked(root / (MANIFEST + ".pending")).exists():
        return False
    for name in ("online_experience_samples", "online_experience"):
        path = _checked(root / "experience_pool" / f"{name}.json.lock")
        if path.exists():
            with path.open("rb") as stream:
                try:
                    fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    return False
    return True


def _learning(shared, day, runs, emit, gap, warn):
    # 取运行日实际使用的池，学习证据固定为前一来源日。
    pools = list(dict.fromkeys(run["pool"] for run in runs))
    results = []
    absent = 0
    daily = shared / "logs_data/experience_pool/daily" / day
    for pool in pools:
        inputs = []
        root = shared / pool
        report = root / "experience_pool/runs" / f"{day}.json"
        try:
            if not _checked(report).exists():
                absent += 1
                continue
            if not _pool_idle(root):
                gap("经验发布尚未完成，请稍后重试")
                continue
            before = _stamp(report)
            data = _object(report)
            status = data.get("status")
            if data.get("source_date") != day:
                gap(f"{day} 日更记录来源日不符")
                continue
            prefix = "" if not results else f"learning_pools/{len(results)}/"
            run_file = prefix + f"experience_pool/runs/{day}.json"
            if status in ("skipped_missing_source_data", "waiting_complete_source_pair"):
                # 有跳过记录但没有本次学习产物，避免把同名旧结果归到本次。
                warn(f"{day} 日更未产出，仅影响学习核对，无需补交")
                emit(report, run_file)
                results.append(dict(pool=pool, run=run_file, status=status))
                continue
            if status not in COMPLETED:
                gap(f"{day} 日更状态异常")
            inputs.append((report, run_file))
            row = dict(pool=pool, run=run_file, status=status if status in COMPLETED else "pending",
                       samples_as_of="collection_time")
            results.append(row)
            local = root / "daily" / day
            if pool != "." and _checked(local).is_dir():
                artifacts = data.get("artifacts", {})
                local_source = isinstance(artifacts, dict) and str(artifacts.get("observations", "")).endswith(
                    f"/{pool}/daily/{day}/observations.json")
                source = local if local_source or not daily.is_dir() else daily
            else:
                source = daily
            updated = status in COMPLETED and status != "completed_no_qualified_samples"
            for name in ("observations", "normalization_report", "near_capacity_candidates", "pool_update_report"):
                path = source / f"{name}.json"
                if _checked(path).is_file():
                    if name == "pool_update_report" and not updated:
                        continue
                    inputs.append((path, prefix + f"logs_data/experience_pool/daily/{day}/{name}.json"))
                elif status in COMPLETED and (name != "pool_update_report" or updated):
                    warn(f"{day} 日更缺少 {name}.json")
            for name in ("online_experience_samples", "online_experience_rolling"):
                path = root / "experience_pool" / f"{name}.json"
                if _checked(path).is_file():
                    # 采集时点的可变样本不冒充历史活动表；大文件由 add 流式处理。
                    if name == "online_experience_samples" and _pending_publication(path):
                        gap("样本池仍有待发布记录，请稍后重试")
                    row[name + "_mtime_ns"] = path.stat().st_mtime_ns
                    inputs.append((path, prefix + f"experience_pool/{name}.json"))
                elif updated:
                    warn(f"{day} 日更缺少 {name}.json")
        except (ValueError, OSError, RuntimeError, TypeError):
            gap(f"{day} 日更证据异常，需重新核实")
        for path, relative in inputs:
            emit(path, relative)
        if inputs and (before != _stamp(report) or not _pool_idle(root)):
            gap("日更期间证据发生变化，请稍后重试")
    disabled = runs and all(str(r["flags"].get("AITC_EXPERIENCE_POOL_ENABLED", "1")).lower()
                            in ("0", "no", "false", "off") for r in runs)
    # 日更只供学习核对。当批实际用过的经验仍由 _snapshot_files 严格校验。
    if absent and not disabled:
        warn(f"{absent} 个经验池缺少来源日 {day} 的日更记录，仅影响学习核对，无需补交")
    return results


def collect(shared: Path, day: str, add, gap) -> dict:
    """同步复制经过路径与指纹检查的源文件，缺证时保留明确的未知区间。"""
    shared = _checked(Path(shared).absolute())
    source_date = date.fromisoformat(day)
    if source_date.isoformat() != day:
        raise ValueError("日期应为 YYYY-MM-DD")
    start = int(datetime.combine(source_date, time.min, ZoneInfo("Asia/Shanghai")).timestamp()) * 10**9
    end = start + DAY_NS
    seen = {}

    def emit(path, relative):
        path.relative_to(shared)
        seen[path] = _stamp(path)
        add(path, relative)

    for path in (shared / CONFIG / "active.json", shared / CONFIG / "events.jsonl",
                 shared / EXPERIENCE / "events.jsonl"):
        try:
            seen[path] = _stamp(path)
        except (OSError, ValueError, RuntimeError):
            gap("历史元数据缺失或异常")
    all_runs = _runs(shared, start, end, gap)
    runs = [r for r in all_runs if r["started_ns"] < end]
    for run in runs:
        boot = run["boot_id"]
        path = shared / "server_logs" / boot / "run.json"
        if _object(path) != run:
            gap("启动段在采集时发生变化，请稍后重试")
            continue
        emit(path, f"releases/{boot}/run.json")
    configs = _events(shared, CONFIG, end, gap)
    experiences = _events(shared, EXPERIENCE, end, gap)
    timeline = _timeline(runs, configs, experiences, start, end, gap)
    # 既要提取继承基线，也须保留两个进程之间发生、尚未被加载的修订。
    changes = []
    for event in configs:
        if event["at_ns"] < start:
            continue
        deleted = event.get("deleted", [])
        if not isinstance(deleted, list) or not all(isinstance(k, str) and _config_name(k) for k in deleted):
            gap("配置历史包含未知删除项")
            deleted = []
        changes.append(dict(at_ns=event["at_ns"], config_id=event["id"], deleted=deleted))
    pool_changes = [dict(at_ns=r["at_ns"], experience_id=r["id"], boot_id=r["boot_id"])
                    for r in experiences if r["at_ns"] >= start]
    for kind, key, rows in ((CONFIG, "config_id", changes), (EXPERIENCE, "experience_id", pool_changes)):
        copied = set()
        for item in [*timeline, *rows, *runs]:
            identity = item.get(key)
            if not _id(identity):
                gap(f"{kind} 缺少已确认版本")
                item[key] = None
                continue
            if identity in copied:
                continue
            try:
                paths = _snapshot_files(shared, kind, identity)
            except (ValueError, OSError, RuntimeError):
                gap(f"{kind} 快照缺失或校验失败 {identity}")
                item[key] = None
                continue
            for path in paths:
                emit(path, str(path.relative_to(shared)))
            copied.add(identity)
    warnings = []
    learning = _learning(shared, (source_date - timedelta(days=1)).isoformat(), runs, emit, gap, warnings.append)
    for path, stamp in seen.items():
        try:
            if _stamp(path) == stamp:
                continue
        except (ValueError, OSError, RuntimeError):
            pass
        gap("收集期间源文件发生变化，请稍后重试")
        break
    return dict(timeline=timeline, config_events=changes, experience_events=pool_changes,
                learning=learning, warnings=warnings, boot_ids=[r["boot_id"] for r in runs])
