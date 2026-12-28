"""按实例保存配置修订。运行进程只用一个根，旧布局不创建状态文件。"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time

REQUIRED = (
    "lib/cross_info.json", "lib/road_info.json", "intersection_result_config.json",
    "lib/green_wave_corridors.json", "lib/floating_value.json", "lib/road_state.json",
)
INSTANCE = "runtime/instance.json"
PLATFORM_INSTANCE = {"schema": 1, "mode": "platform_only"}
FILES = REQUIRED + (
    INSTANCE,
    "lib/plan_id_overrides.json", "lib/offline_experience.json", "lib/code_config.json",
    "lib/online_intersection_config.json", "nacos_sync_state.json",
)
SCHEDULE = "time_schedule/schedule_json"
CONTROLLER = "datahub/runtime/controller_timetable.json"
PUBLICATION = "datahub/runtime/control_scope.json"
RUNTIME_FILES = (CONTROLLER, PUBLICATION)
_local = threading.local()


def checked_path(path, label):
    """先核查原始路径各级，避免链接被后面的 .. 抵消，再按字面消除上级目录。"""
    raw = Path(path).absolute()
    for component in reversed((raw, *raw.parents)):
        if component.is_symlink():
            raise ValueError(f"{label} 路径含链接")
    return Path(os.path.abspath(raw))


def data_root_path(base, value):
    """交付版唯一允许的上级相对路径是同级 shared。独立宿主可显式指定数据根。"""
    path = Path(value)
    if ".." in path.parts and path != Path("../shared"):
        raise ValueError("AITC_DATA_ROOT 的上级相对路径只允许 ../shared")
    return checked_path(base / path, "AITC_DATA_ROOT")


def root_path():
    value = os.environ.get("AITC_CONFIG_ROOT", "").strip()
    if not value:
        return None
    root = Path(value).absolute()
    if root.resolve() != root:
        raise ValueError("AITC_CONFIG_ROOT 含链接或上级目录")
    return root


def config_path(relative, legacy):
    root = root_path()
    return root / relative if root else Path(legacy)


def platform_only(root, data_root=None):
    """默认沿用旧安装。部署后用已提交的首装配置身份防止掉档或跨实例加载。"""
    path = Path(root) / INSTANCE if root is not None else None
    if path and path.resolve() != path.absolute():
        raise ValueError("实例标识路径含链接")
    digest = None
    if path and path.exists():
        if not path.is_file():
            raise ValueError("实例标识不是普通文件")
        raw = path.read_bytes()
        value = json.loads(raw)
        if value != PLATFORM_INSTANCE or type(value["schema"]) is not int:
            raise ValueError("未知实例类型，禁止启动")
        digest = _digest(raw)
    if data_root is not None:
        data_root = Path(data_root).absolute()
        pointer = data_root / "config_versions/active.json"
        if pointer.resolve() != pointer:
            raise ValueError("配置历史路径含链接")
        active = _previous(pointer.parent)
        if "files" in active and active["files"].get(INSTANCE) != digest:
            raise ValueError("实例标识丢失或改变，禁止切换")
        if digest and path.parent.parent.absolute() != data_root / "config":
            # 只读日包将原配置快照和独立运行目录分开，按已校验的分段 ID 绑定。
            if not active.get("id") or path.parent.parent.parts[-3:] != ("config_versions", active["id"], "files"):
                raise ValueError("实例配置和数据根不匹配")
    return digest is not None


def validate_platform_paths(shared, env, *, cwd=None, runtime_paths=()):
    """纯平台在线安装的启动边界。归档回放走独立分段目录和已核查的历史快照。"""
    cwd = Path.cwd() if cwd is None else cwd

    def check(key, value, expected=None):
        path = checked_path(cwd / value, key)
        if not path.is_relative_to(shared) or (expected is not None and path != expected):
            raise ValueError(f"{key} 指向实例之外或与本实例不符")

    pinned = {
        "AITC_DATA_ROOT": shared, "AITC_CONFIG_ROOT": shared / "config",
        "AITC_ROAD_INFO_PATH": shared / "config/lib/road_info.json",
        "AITC_GREEN_WAVE_CORRIDORS_PATH": shared / "config/lib/green_wave_corridors.json",
        "AITC_INTERSECTION_RESULT_CONFIG_PATH": shared / "config/intersection_result_config.json",
        "AITC_EXPERIENCE_CROSS_INFO": shared / "config/lib/cross_info.json",
        "AITC_FLOW_ALLOCATOR_SHADOW_CROSS_INFO": shared / "config/lib/cross_info.json",
    }
    paths = {
        "AITC_RUNTIME_DATA_DIR", "AITC_RUNTIME_OUTPUT_DIR", "AITC_PREDICTION_DATA_DIR",
        "AITC_CONTROL_SNAPSHOT_DIR", "AITC_GREEN_WAVE_SHADOW_PATH", "AITC_APPROVED_FINE_TURN_PATH",
        "AITC_EXPERIENCE_VERSIONS_DIR", "AITC_EXPERIENCE_MANIFEST", "AITC_EXPERIENCE_RUNTIME_TABLE",
        "AITC_EXPERIENCE_POOL_STATE_DIR", "AITC_EXPERIENCE_POOL_ARTIFACT_DIR",
        "AITC_FLOW_ALLOCATOR_SHADOW_TABLE", "AITC_FLOW_ALLOCATOR_SHADOW_LOG_DIR",
        "AITC_DIAGNOSTIC_LOG_DIR", "AITC_ARCHIVE_INDEX_DIR", "AITC_FLOW_INDEX_DIR",
        "AITC_OPS_MEMORY_DIR", "AITC_OPS_EVAL_DIR",
    }
    # 当前只有隔离宿主提供本实例授权，不能沿用随包的同步开关和历史日更名单。
    for key in ("AITC_ENABLE_CONFIG_SYNC", "AITC_EXPERIENCE_POOL_ENABLED"):
        if env.get(key, "0").strip().lower() not in {"0", "false", "no", "off"}:
            raise ValueError(f"纯平台隔离验证禁止启用 {key}")
    for key in ("AITC_EXPERIENCE_POOL_ROADS", "AITC_EXPERIENCE_TABLE_UPDATE_ROADS"):
        if env.get(key, "").strip():
            raise ValueError(f"纯平台禁止继承历史经验名单 {key}")
    # pydantic-settings 还会读取小写同名变量，不能只核准其中一份。
    for key, value in env.items():
        name = key.upper()
        if name in pinned or name in paths:
            check(key, value, pinned.get(name))
    for name in ("datahub/runtime", "experience_pool/online_experience.json", "experience_pool/runs",
                 "experience_versions/active_manifest.json", "logs_data/experience_pool/daily",
                 "logs_data/flow", "logs_data/extend", "logs_data/queue", "logs_data/send",
                 "logs_data/shadow", "logs_data/control_snapshots", "server_logs"):
        check(name, shared / name)
    for path in runtime_paths:
        if path is not None:
            check("运行目录", path)


def _paths(root, data_root):
    schedule = root / SCHEDULE
    for name in (*FILES, SCHEDULE, *RUNTIME_FILES):
        path = (data_root if name in RUNTIME_FILES else root) / name
        if path.resolve() != path.absolute():
            raise ValueError(f"配置路径包含链接 {name}")
        if name == SCHEDULE:
            continue
        if path.exists():
            if not path.is_file():
                raise ValueError(f"非普通配置文件 {name}")
            yield name, path
    if schedule.exists() and not schedule.is_dir():
        raise ValueError("时段目录异常")
    for path in sorted(schedule.glob("*.json")):
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"时段文件异常 {path.name}")
        yield str(path.relative_to(root)), path


def _validate_required(name, data):
    try:
        value = json.loads(data)
    except ValueError as exc:
        raise ValueError(f"必要配置不可读 {name}") from exc
    if not isinstance(value, list if name == "lib/floating_value.json" else dict):
        raise ValueError(f"配置结构异常 {name}")


def validate(root):
    root = Path(root)
    platform_only(root)
    for name in REQUIRED:
        path = root / name
        if path.resolve() != path.absolute():
            raise ValueError(f"配置路径包含链接 {name}")
        try:
            _validate_required(name, path.read_bytes())
        except OSError as exc:
            raise ValueError(f"必要配置不可读 {name}") from exc


def _atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temp).unlink(missing_ok=True)


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def file_signature(path):
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _capture(root, data_root, *, before=None):
    # 仅在同一次独占事务内复用未变化的原件。新事务仍重新核验磁盘数据。
    if before is None:
        platform_only(root, data_root)
    contents, hashes, signatures = {}, {}, {}
    for name, path in _paths(root, data_root):
        signature = file_signature(path)
        signatures[name] = signature
        if before and before[3].get(name) == signature:
            contents[name], hashes[name] = before[2][name], before[1][name]
            continue
        data = path.read_bytes()
        if file_signature(path) != signature:
            raise ValueError(f"读取时配置已改变 {name}")
        if name in REQUIRED:
            _validate_required(name, data)
        contents[name], hashes[name] = data, _digest(data)
    # 写锁持有期间首份快照已与已提交指针对照。事务不允许更换、增删实例身份。
    if before is not None and before[1].get(INSTANCE) != hashes.get(INSTANCE):
        raise ValueError("同一事务不能变更实例标识")
    missing = set(REQUIRED) - contents.keys()
    if missing:
        raise ValueError(f"必要配置不可读 {sorted(missing)}")
    key = _digest(json.dumps(hashes, sort_keys=True).encode())
    return key, hashes, contents, signatures


def _previous(history):
    pointer = history / "active.json"
    return json.loads(pointer.read_bytes()) if pointer.exists() else {}


def _truncate_events(history, offset):
    """仅丢弃指针未确认的尾部，不能以补零掩盖历史短缺。"""
    events = history / "events.jsonl"
    if offset is None or (not events.exists() and offset == 0):
        return
    with events.open("r+b") as out:
        size = out.seek(0, os.SEEK_END)
        if size < offset:
            raise ValueError("配置事件缺失，拒绝继续写入")
        if size > offset:
            out.truncate(offset)
            out.flush()
            os.fsync(out.fileno())


def _record(history, capture, source, *, force=False, deleted=()):
    version, hashes, contents, _ = capture
    deleted = set(deleted)
    for name in deleted:
        path = Path(name)
        if name in hashes or (name not in FILES and not (
            str(path.parent) == SCHEDULE and path.suffix == ".json" and str(path) == name
        )):
            raise ValueError(f"无效配置删除记录 {name}")
    prior = _previous(history)
    previous = prior.get("files", {})
    if not force and prior.get("id") == version:
        return version
    dest = history / version
    if not dest.exists():
        stage = Path(tempfile.mkdtemp(dir=history))
        try:
            for name, data in contents.items():
                path = stage / "files" / name
                old = history / prior.get("id", "") / "files" / name
                if previous.get(name) == hashes[name] and old.is_file() and old.read_bytes() == data:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    os.link(old, path)
                else:
                    _atomic(path, data)
            _atomic(stage / "manifest.json", json.dumps(hashes, sort_keys=True).encode())
            os.rename(stage, dest)
        finally:
            if stage.exists():
                shutil.rmtree(stage)
    elif any(_digest((dest / "files" / name).read_bytes()) != sha for name, sha in hashes.items()):
        raise ValueError("已有配置快照损坏")
    deleted.update(previous.keys() - hashes.keys())
    changes = sorted(deleted | {k for k in hashes if previous.get(k) != hashes[k]})
    sources = dict(prior.get("sources", {}))
    sources.update(dict.fromkeys(changes, source))
    event = dict(schema=1, id=version, previous=prior.get("id"), at_ns=time.time_ns(),
                 source=source, changed=changes, deleted=sorted(deleted), pid=os.getpid())
    # active 是唯一提交点。保存已提交尾偏移，便于进程在事件落盘后被中断时恢复。
    events = history / "events.jsonl"
    pointer = history / "active.json"
    old = pointer.read_bytes() if prior else None
    offset = prior.get("events_end", events.stat().st_size if events.exists() else 0)
    _truncate_events(history, offset)
    try:
        with events.open("ab") as out:
            out.write(json.dumps(event).encode() + b"\n")
            out.flush()
            os.fsync(out.fileno())
            active = dict(event, files=hashes, sources=sources, events_end=out.tell())
        _atomic(pointer, json.dumps(active).encode())
    except BaseException:
        # os.replace 成功后的目录 fsync 也可能失败。先恢复指针，再撤掉未提交事件。
        try:
            if old is None:
                pointer.unlink(missing_ok=True)
            elif pointer.read_bytes() != old:
                _atomic(pointer, old)
        finally:
            if (pointer.read_bytes() if pointer.exists() else None) == old:
                _truncate_events(history, offset)
        raise
    return version


def _history():
    from app.paths import DATA_ROOT
    return DATA_ROOT.absolute() / "config_versions"


def http_changed(relative):
    return _previous(_history()).get("sources", {}).get(str(relative), "").startswith("http")


@contextlib.contextmanager
def _lock(history, write):
    import fcntl
    held = getattr(_local, "held", None)
    if held:
        if held[0] != history or (write and not held[1]):
            raise RuntimeError("配置锁不能跨实例或从读锁升级")
        yield
        return
    history.mkdir(parents=True, exist_ok=True)
    with (history / ".lock").open("a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        _local.held = (history, write)
        try:
            yield
        finally:
            _local.held = None


def snapshot(root, data_root, source, *, deleted=()):
    root, data_root = Path(root).absolute(), Path(data_root).absolute()
    history = data_root / "config_versions"
    with _lock(history, True):
        if (history / "pending.json").exists():
            raise RuntimeError("配置写入未闭合，请先恢复")
        return _record(history, _capture(root, data_root), source, force=True, deleted=deleted)


@contextlib.contextmanager
def read_lock():
    if not os.environ.get("AITC_CONFIG_ROOT", "").strip():
        yield
        return
    history = _history()
    with _lock(history, False):
        if not _local.held[1] and (history / "pending.json").exists():
            raise RuntimeError("配置写入未闭合")
        yield


def current_id():
    if not os.environ.get("AITC_CONFIG_ROOT", "").strip():
        return None
    return _previous(_history()).get("id")


def _restore(root, data_root, history, version):
    folder = history / version
    hashes = json.loads((folder / "manifest.json").read_bytes())
    contents = {name: (folder / "files" / name).read_bytes() for name in hashes}
    if _digest(json.dumps(hashes, sort_keys=True).encode()) != version or any(
        _digest(data) != hashes[name] for name, data in contents.items()
    ):
        raise ValueError("恢复快照校验失败")
    current = dict(_paths(root, data_root))
    for name, data in contents.items():
        path = (data_root if name in RUNTIME_FILES else root) / name
        if name not in current or current[name].read_bytes() != data:
            _atomic(path, data)
    for name in current.keys() - hashes.keys():
        current[name].unlink()


def recover(root, data_root):
    """只在独占启动交接点恢复中断的写入。active 更新后的事务已经提交。"""
    history = Path(data_root) / "config_versions"
    with _lock(history, True):
        pending = history / "pending.json"
        if pending.exists():
            active = _previous(history)
            _truncate_events(history, active.get("events_end"))
            _restore(Path(root), Path(data_root), history, active["id"])
            pending.unlink()


@contextlib.contextmanager
def transaction(source):
    root = root_path()
    if root is None or getattr(_local, "writing", False):
        yield
        return
    history = _history()
    data_root = history.parent
    with _lock(history, True):
        journal = history / "pending.json"
        if journal.exists():
            raise RuntimeError("上次写入未闭合，禁止覆盖")
        before = _capture(root, data_root)
        previous = _previous(history)
        if previous and previous["id"] != before[0]:
            raise ValueError("配置与已确认版本不符，拒绝覆盖")
        version = _record(history, before, "initial")
        _atomic(journal, json.dumps({"before": version, "source": source}).encode())
        phase = sys.modules.get("phase_check")
        bounds = getattr(phase, "intersection_result_config", None)
        _local.writing = True
        try:
            yield
            _record(history, _capture(root, data_root, before=before), source)
        except BaseException:
            # 恢复指针也失败时保留 pending，禁止在新指针下回写旧数据。
            if _previous(history).get("id") != version:
                raise
            if bounds is not None:
                with phase._config_lock:
                    phase.intersection_result_config = bounds
            _restore(root, data_root, history, version)
            journal.unlink()
            raise
        else:
            journal.unlink()
        finally:
            _local.writing = False


def mutation(source, dry_run):
    return read_lock() if dry_run else transaction(source)


def last_sources():
    return _previous(_history()).get("sources", {})


def http_changes():
    return {k for k, v in last_sources().items() if v.startswith("http")}


# 受信接管发布只在启用配置历史的独立实例里持久化。与控制器双表共用同一修订、事务和恢复。
def checked_publication(data_root):
    history = Path(data_root) / "config_versions"
    pointer = _previous(history)
    expected = pointer.get("files", {}).get(PUBLICATION)
    path = Path(data_root) / PUBLICATION
    if path.resolve() != path.absolute():
        raise ValueError("平台授权路径异常")
    if expected is None and not path.exists():
        return None
    if not expected or not path.is_file():
        raise ValueError("平台授权与版本记录不一致")
    data = path.read_bytes()
    if _digest(data) != expected:
        raise ValueError("平台授权与版本记录不一致")
    record = json.loads(data)
    if not isinstance(record, dict) or record.get("schema") != 1 or not isinstance(record.get("publication"), dict):
        raise ValueError("平台授权记录格式错误")
    return record["publication"]


def save_publication(record):
    if root_path() is None:
        return
    with transaction("platform.publication"):
        root = _history().parent
        current = checked_publication(root)
        if current is not None:
            if current == record:
                return
            if current["revision"] >= record["revision"]:
                raise ValueError("平台授权修订回退或冲突")
        payload = dict(schema=1, accepted_ns=time.time_ns(), publication=record)
        _atomic(root / PUBLICATION, json.dumps(payload, sort_keys=True, allow_nan=False).encode())


def publication_lock():
    """锁内提交已准备好的修订，写盘失败时不激活未经确认的接管范围。"""
    return _lock(_history(), True)
