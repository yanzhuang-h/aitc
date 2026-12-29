"""一次性迁根，按 1221.0 的实例路径读取。只写调用方创建的私有空暂存目录。

调用方负责核实同版安装、实际环境、跨根停写和切换。这里不导入旧版代码，
不解析 .env，也不修改交接记录。检查期间的快照不可代替停写后的最终快照。
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date
import fcntl
import hashlib
from itertools import chain
import json
import os
from pathlib import Path
import re
import stat
import time


# 88449a9 app/config_store.py REQUIRED + tools/config_upgrade.py BASELINES。
REQUIRED = {
    "lib/cross_info.json", "lib/road_info.json", "intersection_result_config.json",
    "lib/green_wave_corridors.json", "lib/floating_value.json", "lib/road_state.json",
    "lib/plan_id_overrides.json", "lib/offline_experience.json",
}
_CONFIG = REQUIRED | {"lib/code_config.json", "lib/online_intersection_config.json", "nacos_sync_state.json"}
_SCHEDULE = "time_schedule/schedule_json"
_CONTROLLER = "datahub/runtime/controller_timetable.json"
_TABLE = "experience_pool/online_experience.json"
_SAMPLES = "experience_pool/online_experience_samples.json"
_ROLLING = "experience_pool/online_experience_rolling.json"
_MANIFEST = "experience_versions/active_manifest.json"
_CURRENT = "experience_reviews/current"
_DAY = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
_WORK = r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}"
_VERSION = r"experience_[A-Za-z0-9_-]+\.json"
_SERVER = rf"(?:server|AITC)\.log(?:\.{_DAY})?"
_KINDS = "flow|extend|queue|send|stage|online|heartbeat|overflowWarning|radar|boyan|history|phase_check|flow_pre|queue_pre"
_RUNTIME = r"(?:runtime/(?:flow|queue|stage|heartbeat|online|latest|extend|overflow_warning|radar|radar_event|boyan|history|unsupported)\.jsonl|(?:experience|config)/items\.json)"
_DAILY = rf"{_DAY}/(?:observations|normalization_report|near_capacity_candidates|pool_update_report)\.json"
_LOGS = (
    rf"(?P<kind>{_KINDS})/{_DAY}_(?P=kind)\.txt",
    rf"(?P<pred>flow|queue)_predictions/(?P=pred)_predictions_{_DAY}\.json",
    rf"EXP/[0-9]+/EXP_{_DAY}-[0-9]{{2}}-[0-9]{{2}}\.json",
    rf"experience_pool/daily/{_DAILY}", rf"shadow/flow_time_allocator_{_DAY}\.jsonl",
    r"control_snapshots/control_[0-9]{8}_[0-9]{6}_[0-9]{6}\.json", rf"model_usage/{_DAY}\.jsonl",
)
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _require(ok, message):
    if not ok:
        raise ValueError(message)


@contextmanager
def _directory(path):
    """逐段打开目录，即使父目录可写也不跟随被换入的链接。"""
    _require(path.anchor == "/" and ".." not in path.parts, "要求绝对路径，不允许上级目录")
    fd = os.open("/", _DIR)
    try:
        for component in path.parts[1:]:
            child = os.open(component, _DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _identity(meta):
    return (meta.st_dev, meta.st_ino, meta.st_mode, meta.st_nlink, meta.st_size,
            meta.st_mtime_ns, meta.st_ctime_ns)


def _needed(rel, version, since):
    """仅在原根应用。调用前必须先通过原文件规则。"""
    if version:
        return not re.fullmatch(_SERVER, rel)
    if not rel.startswith("logs_data/"):
        return not rel.startswith("server_logs/")
    parts = rel.split("/")
    kind = parts[1]
    if kind in {"flow", "extend", "queue", "flow_pre", "queue_pre"}:
        day = parts[-1][:10]
    elif kind in {"flow_predictions", "queue_predictions"}:
        day = parts[-1][-15:-5]
    elif kind == "experience_pool":
        day = parts[-2]
    else:
        return False
    return date.fromisoformat(day) >= since


def _walk(root, *, version, online=False, since: date | None = None, retained=None):
    """旧版本只进入已知数据位置。shared 和数据子树默认拒绝未知内容。"""
    entries = {}

    def visit(fd, prefix):
        for name in sorted(os.listdir(fd)):
            rel = prefix + name
            if version:
                _require(rel not in {".aitc-backfill", ".aitc-config-plan.json", ".aitc-compat.json",
                                     "runtime/instance.json"}, "存在待切换标记或来源不是原 1221 布局")
                if prefix == "" and rel not in {"time_schedule", "lib", "datahub", "runtime", *_CONFIG}:
                    if not re.fullmatch(_SERVER, rel):
                        continue
                if prefix in {"lib/", "time_schedule/", "datahub/", "runtime/"}:
                    if rel not in _CONFIG and rel not in {_SCHEDULE, "datahub/runtime"}:
                        continue
            meta = os.stat(name, dir_fd=fd, follow_symlinks=False)
            _require(meta.st_dev == device, "数据目录包含跨设备挂载")
            if stat.S_ISDIR(meta.st_mode):
                _require(_managed_dir(rel, version), f"未知数据目录 {rel!r}")
                # 两类纯输出可含千万条历史小文件。仅检查目录入口，不访问其内容。
                if since is not None and not version and rel in {"logs_data/EXP", "logs_data/control_snapshots"}:
                    continue
                child = os.open(name, _DIR, dir_fd=fd)
                try:
                    _require(_identity(os.fstat(child)) == _identity(meta), f"扫描期间目录被替换 {rel!r}")
                    visit(child, rel + "/")
                    end = _identity(os.fstat(child))
                    # 在线时 EXP 分钟桶和新日志会创建文件。文件级差异由前后清单单独核对。
                    variable = online and not version and rel.startswith("logs_data/")
                    _require(end == _identity(meta) or variable and end[:3] == _identity(meta)[:3],
                             f"扫描期间目录发生变化 {rel!r}")
                finally:
                    os.close(child)
            else:
                _require(stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1, f"数据不是独立普通文件 {rel!r}")
                if since is not None and not version and rel == "logs_data/data-20261112.tar.gz":
                    # 已确认的手工导出原位保留。禁止把其他未知压缩包视为可忽略。
                    _require(meta.st_size == 180027342, f"历史手工包大小已变化 {rel!r}，保留原件待核")
                    if retained is not None:
                        retained.append("shared/" + rel)
                    continue
                if not version and rel.startswith("logs_data/") and rel.endswith((".tar.gz", ".zip", ".tgz")):
                    raise ValueError(f"未知数据，疑似未核准手工包 {rel!r}，保留原件待核")
                if _managed_file(rel, version) and (since is None or _needed(rel, version, since)):
                    entries[rel] = _identity(meta)

    with _directory(root) as directory:
        device = os.fstat(directory).st_dev
        visit(directory, "")
    return entries


def _managed_dir(rel, version):
    if version:
        if rel in {"time_schedule", _SCHEDULE, "lib", "datahub", "runtime"}:
            return True
    else:
        if rel == _CURRENT:
            return False
        if rel in {"datahub", "experience_reviews", "logs_data", "server_logs"}:
            return True
        if re.fullmatch(rf"experience_reviews/{_WORK}(?:/candidate|/before)?", rel):
            return True
        if rel.startswith("logs_data/"):
            suffix = rel.removeprefix("logs_data/")
            return re.fullmatch(rf"{_KINDS}|(?:flow|queue)_predictions|EXP(?:/[0-9]+)?|shadow|"
                                rf"control_snapshots|model_usage|experience_pool(?:/daily(?:/{_DAY})?)?", suffix)
        nested = re.fullmatch(rf"experience_reviews/{_WORK}/(before|candidate)/(.+)", rel)
        if nested:
            rel = nested[2]
            if rel == "datahub" or re.fullmatch(rf"daily(?:/{_DAY})?", rel):
                return True
        if rel in {"experience_pool", "experience_pool/runs", "experience_pool/archive", "experience_versions"}:
            return True
    return re.fullmatch(r"datahub/runtime(?:/runtime|/experience|/config)?", rel)


def _managed_file(rel, version):
    if rel.startswith("datahub/runtime/") and re.fullmatch(_RUNTIME, rel.removeprefix("datahub/runtime/")):
        return True
    if version:
        if rel in _CONFIG or re.fullmatch(_SERVER, rel):
            return True
        if rel.startswith(_SCHEDULE + "/") and re.fullmatch(
            r"(?:FIne_turn(?:_weekend)?|Outer_time_schedule|Time_schedule_(?:weekend_)?[0-9]+|"
            r"time_schedule_manifest)\.json", Path(rel).name
        ):
            return True
    else:
        if rel == ".aitc-start.lock":
            return False
        if rel == _CURRENT or re.fullmatch("server_logs/" + _SERVER, rel):
            return True
        if rel.startswith("logs_data/") and any(re.fullmatch(p, rel.removeprefix("logs_data/")) for p in _LOGS):
            return True
        review = re.fullmatch(rf"experience_reviews/({_WORK})/(.+)", rel)
        if review:
            if review[2] == review[1] + ".tar.gz":
                return False  # 留在旧根，不迁入导出压缩包。
            if review[2] in {"backfill.log", "review.json"}:
                return True
            nested = re.fullmatch(r"(before|candidate)/(.+)", review[2])
            _require(nested, f"未知复核内容 {rel!r}")
            rel = nested[2]
            if re.fullmatch("daily/" + _DAILY, rel):
                return True
        if rel in {_TABLE, _SAMPLES, _ROLLING, _MANIFEST, _CONTROLLER}:
            return True
        if rel in {_TABLE + ".lock", _SAMPLES + ".lock"}:
            return True  # 验证现有锁，绝不迁入。
        if re.fullmatch(rf"experience_pool/runs/{_DAY}\.json|experience_versions/{_VERSION}", rel):
            return True
        if re.fullmatch(r"experience_pool/archive/online_experience_(?:bak_4roads|v1)\.json", rel):
            return True
    raise ValueError(f"未知数据、挂起发布或非默认布局 {rel!r}")


def version_files(version):
    """供安装方在可信副本中对比模板残项，返回版本目录相对路径。"""
    return set(_walk(version, version=True))


def _inventory(version, *, online=False, since=None, retained=None):
    return {f"{name}/{rel}": meta
            for name, root in (("version", version), ("shared", version.parent / "shared"))
            for rel, meta in _walk(root, version=name == "version", online=online,
                                   since=since, retained=retained).items()}


@contextmanager
def _source_file(path, identity, *, append=False):
    def matches(meta):
        current = _identity(meta)
        return current == identity or append and current[:4] == identity[:4] and current[4] > identity[4]

    with _directory(path.parent) as parent:
        def current_matches():
            try:
                return matches(os.stat(path.name, dir_fd=parent, follow_symlinks=False))
            except FileNotFoundError:
                return False

        _require(current_matches(), f"源文件已被替换或删除 {str(path)!r}")
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            _require(matches(os.fstat(fd)), f"源文件已被替换 {str(path)!r}")
            yield stream
            _require(matches(os.fstat(fd)) and current_matches(), f"读取过程中源文件已变化 {str(path)!r}")


def _canonical(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def _object(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs), "JSON 存在重复键")
    return obj


def _json(raw):
    value = json.loads(raw, object_pairs_hook=_object)
    _require(isinstance(value, (dict, list)), "配置或经验不是 JSON 对象或数组")
    return value


def _check_masks(table, masks):
    _require(isinstance(masks, dict), "车道掩码格式错误")
    for point, lanes in masks.items():
        parts = point.split("/")
        road = table.get(parts[0]) if isinstance(table, dict) else None
        times = road.get(parts[1]) if len(parts) == 3 and isinstance(road, dict) else None
        _require(isinstance(times, dict) and parts[2] in times and isinstance(lanes, list)
                 and lanes and all(type(i) is int and 0 <= i < 10 for i in lanes),
                 "车道掩码与经验点不匹配")


def _manifest(read, pool, origin, destination):
    """保留元数据，只改运行时会再次打开的三个路径。before 副本保留原证据。"""
    doc = read(pool + "/" + _MANIFEST)
    _require(isinstance(doc, dict) and type(doc.get("schema_version")) is int and doc["schema_version"] == 1
             and isinstance(doc.get("release_id"), str) and doc["release_id"].strip()
             and doc.get("runtime_path") == str(origin / _TABLE), "运行表来源不符")
    active = read(pool + "/" + _TABLE)
    _require(isinstance(active, dict) and _canonical(active) == doc.get("active_sha256"), "运行表摘要不符")
    samples = read(pool + "/" + _SAMPLES)
    _require(isinstance(samples, dict) and isinstance(samples.get("roads", samples), dict), "样本池结构错误")
    state = samples.get("state", {})
    _require(isinstance(state, dict) and not state.get("pending_publication"), "样本池存在待发布记录")
    masks = state.get("seeded_point_lane_masks", {})
    _require(isinstance(masks, dict), "样本池掩码格式错误")
    if masks:
        _require(state.get("rolling_table") == active, "样本池掩码归属不明")
        _check_masks(active, masks)
    _check_masks(active, doc.get("seeded_point_lane_masks", {}))
    result = dict(doc, runtime_path=str(destination / _TABLE))
    for field, digest in (("version_path", "active_sha256"), ("rollback_version_path", "previous_sha256")):
        path = doc.get(field)
        if field == "rollback_version_path" and not path and doc.get(digest) is None:
            _require(not doc.get("rollback_seeded_point_lane_masks"), "缺少回退快照")
            continue
        _require(isinstance(path, str) and re.fullmatch(_VERSION, Path(path).name), "版本文件名异常")
        relative = "experience_versions/" + Path(path).name
        _require(path == str(origin / relative), "版本清单指向池外")
        result[field] = str(destination / relative)
        row = read(pool + "/" + relative, optional=True)
        if field == "rollback_version_path":
            _require(path != doc["version_path"], "运行和回退快照重合")
            # 首次从空表激活，发布器预填回退路径，但不产生回退快照。
            if doc.get(digest) is None:
                _require(row is None and not doc.get("rollback_seeded_point_lane_masks"), "回退摘要缺失")
                continue
            _check_masks(row or {}, doc.get("rollback_seeded_point_lane_masks", {}))
        _require(isinstance(row, dict) and _canonical(row) == doc.get(digest), "版本或回退快照摘要不符")
    return result


def _experience(read, inventory, old_root, new_root, evidence):
    active = "shared"
    if "shared/" + _CURRENT in inventory:
        work = read("shared/" + _CURRENT, marker=True).strip()
        _require(re.fullmatch(_WORK, work), "在用经验标识无效")
        active = f"shared/experience_reviews/{work}/candidate"
        report = read(f"shared/experience_reviews/{work}/review.json")
        _require(isinstance(report, dict) and report.get("mode") == "prepare"
                 and type(report.get("result")) is int and report["result"] == 0,
                 "在用候选没有成功的复核记录")

    # 包括原池和非活动候选，不能仅重定位当前指针所指的一个表。
    pools = {"shared", active}
    for name in inventory:
        if nested := re.match(rf"(shared/experience_reviews/{_WORK}/(?:candidate|before))/", name):
            pools.add(nested[1])
    replacements = {}
    for pool in sorted(pools):
        origin = old_root / pool
        historical = pool.endswith("/before")
        if historical:
            report = read(pool.removesuffix("/before") + "/review.json")
            source = report.get("source", "") if isinstance(report, dict) else ""
            # before 是不可激活的原始证据。可信副本再次迁根时会保留最初的地址；
            # 只有复核记录能逐文件证明该历史快照才可接受。绝不打开记录中的地址。
            _require(isinstance(source, str) and source.startswith("/") and ".." not in Path(source).parts
                     and any(source.endswith("/" + p) for p in pools if not p.endswith("/before")),
                     "历史复核的来源不明")
            origin = Path(source)
            if not origin.is_relative_to(old_root) or "files" in report:
                prefix = pool.removesuffix("/before") + "/"
                hashes = report.get("files")
                _require(isinstance(hashes, dict), "历史复核的原始摘要缺失")
                for name in inventory:
                    if name.startswith(pool + "/") and not name.endswith(".lock"):
                        evidence[name] = hashes.get(name.removeprefix(prefix))
        doc = _manifest(read, pool, origin, new_root / pool)
        if not historical:
            replacements[pool + "/" + _MANIFEST] = doc
    return active, replacements


def _destination(stage, name):
    path = stage
    for component in Path(name).parts[:-1]:
        path = path / component
        path.mkdir(mode=0o700, exist_ok=True)
    return stage / name


def _append_log(name):
    # 仅限已通过 _managed_file 白名单的日志。经验样本、日更 JSON、时段和配置始终不可浮动。
    return (name in {"version/server.log", "version/AITC.log"}
            or name.startswith("shared/logs_data/") and name.endswith((".txt", ".jsonl")))


def _prefix(stream, size, output=None):
    digest = hashlib.sha256()
    while size:
        chunk = stream.read(min(1024 * 1024, size))
        _require(chunk, "源文件被截短")
        digest.update(chunk)
        size -= len(chunk)
        if output:
            output.write(chunk)
    return digest.hexdigest()


def require_unchanged(before, after, reason, *, online=False):
    """仅列相对文件名，不输出配置内容。追加前缀由调用方逐个另验。"""
    if before == after:
        return
    changes = []
    for name in chain(before, (key for key in after if key not in before)):
        if name in before and name in after and before[name] == after[name]:
            continue
        if online and name in after:
            deferred = name not in before and name.startswith(
                ("shared/logs_data/EXP/", "shared/logs_data/control_snapshots/"))
            if deferred or _append_log(name):
                continue
        action = "新增" if name not in before else "删除" if name not in after else "修改"
        changes.append(f"{action} {name!r}")
        if len(changes) == 8:
            break
    if changes:
        raise ValueError(f"{reason}（最多列 8 项）" + "，".join(changes))


def _snapshot(source_version, target_version, stage, *, online, since):
    old = source_version.parent
    new = target_version.parent
    _require(old.anchor == new.anchor == "/" and ".." not in (*source_version.parts, *target_version.parts)
             and source_version.name == target_version.name and not old.is_relative_to(new)
             and not new.is_relative_to(old), "要求独立安装根的同版迁移")
    if stage is not None:
        with _directory(stage) as fd:
            meta = os.fstat(fd)
            _require(not stage.is_relative_to(old) and not stage.is_relative_to(target_version)
                     and not stage.is_relative_to(new / "shared") and meta.st_uid == os.geteuid()
                     and not meta.st_mode & 0o022 and not os.listdir(fd), "暂存目录必须可信、独立且为空")
    # FileRuntimeOutputStore.write_experience 在同一分钟内用 w 覆写 EXP。
    # 在线准备不把该桶冒充稳定副本；只有停写后的严格全量结果可交接。
    minute = time.strftime("/EXP_%Y-%m-%d-%H-%M.json") if online else None
    retained = []
    entries = _inventory(source_version, online=online, since=since, retained=retained)
    if online:
        entries = {name: meta for name, meta in entries.items()
                   if not (name.startswith("shared/logs_data/EXP/") and name.endswith(minute))}
    for required in REQUIRED:
        _require("version/" + required in entries, f"缺少基础配置 {required}")
    _require("shared/" + _CONTROLLER in entries, "缺少信号机时段快照")
    source, files = {}, {}

    def path(name):
        root, rel = name.split("/", 1)
        return (source_version if root == "version" else old / "shared") / rel

    def read(name, *, optional=False, marker=False):
        if optional and name not in entries:
            return None
        _require(name in entries, f"缺少受管数据 {name!r}")
        with _source_file(path(name), entries[name]) as src:
            raw = src.read()
        return raw.decode() if marker else _json(raw)

    evidence = {}
    pool, manifests = _experience(read, entries, old, new, evidence)
    for name, identity in entries.items():
        with _source_file(path(name), identity, append=online and _append_log(name)) as stream:
            if name.endswith(".lock"):
                fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
                continue
            if (name.startswith("version/" + _SCHEDULE + "/") or name.removeprefix("version/") in _CONFIG
                    or name.endswith("/" + _CONTROLLER)):
                obj = _json(stream.read())
                if name.endswith("/time_schedule_manifest.json"):
                    _require(isinstance(obj, dict) and obj.get("schema_version") == 1
                             and isinstance(obj.get("items"), dict) and all(key.isdigit() for key in obj["items"]),
                             "时段清单不兼容")
                stream.seek(0)
            replacement = None
            if name in manifests:
                replacement = (json.dumps(manifests[name], indent=2, ensure_ascii=False) + "\n").encode()
            output = None
            if stage is not None:
                dest = _destination(stage, name)
                actual = _destination(stage, "original/" + name) if replacement else dest
                output = actual.open("xb")
            try:
                digest = _prefix(stream, identity[4], output)
                if output:
                    _seal(output, identity)
            finally:
                if output:
                    output.close()
        source[name] = digest
        if name in evidence:
            _require(evidence[name] == source[name], "历史复核副本与原始摘要不符")
        files[name] = hashlib.sha256(replacement).hexdigest() if replacement else source[name]
        if stage is not None:
            _verify(actual, source[name])
            if replacement:
                with dest.open("xb") as output:
                    output.write(replacement)
                    _seal(output, identity)
                _verify(dest, files[name])
    after = _inventory(source_version, online=online, since=since)
    result = {"source": source, "files": files, "bytes": sum(entries[name][4] for name in files),
              "pool": pool, "active_sha256": manifests[pool + "/" + _MANIFEST]["active_sha256"]}
    if since is not None:
        result["history_since"] = since.isoformat()
        result["retained_archives"] = retained
    if not online:
        require_unchanged(entries, after, "源目录发生增删改，禁止接管")
        return result

    deferred = after.keys() - entries.keys()
    require_unchanged(entries, after, "在线准备期间发生非追加变更，暂停配置录入后重新准备", online=True)
    prefixes = 0
    for name, meta in entries.items():
        if after.get(name) == meta:
            continue
        with _source_file(path(name), meta, append=True) as stream:
            _require(_prefix(stream, meta[4]) == source[name], f"追加日志的原始前缀发生改变 {name!r}")
        prefixes += 1
    return dict(result, online=True, deferred_files=len(deferred), appended_files=prefixes)


def _seal(output, identity):
    output.flush()
    os.fchmod(output.fileno(), 0o600)
    os.utime(output.fileno(), ns=(identity[5], identity[5]))
    os.fsync(output.fileno())


def _verify(path, expected):
    with path.open("rb") as stream:
        _require(hashlib.file_digest(stream, "sha256").hexdigest() == expected, "暂存数据回读不一致")


def inspect(source_version: Path, target_version: Path, *, online=False, since: date | None = None) -> dict:
    return _snapshot(source_version, target_version, None, online=online, since=since)


def copy_snapshot(source_version: Path, target_version: Path, stage: Path, *, online=False,
                  since: date | None = None) -> dict:
    return _snapshot(source_version, target_version, stage, online=online, since=since)
