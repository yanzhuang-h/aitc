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
FILES = REQUIRED + (
    "lib/plan_id_overrides.json", "lib/offline_experience.json", "lib/code_config.json",
    "lib/online_intersection_config.json", "nacos_sync_state.json",
)
SCHEDULE = "time_schedule/schedule_json"
CONTROLLER = "datahub/runtime/controller_timetable.json"
_local = threading.local()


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


def _paths(root, data_root):
    schedule = root / SCHEDULE
    for name in (*FILES, SCHEDULE, CONTROLLER):
        path = (data_root if name == CONTROLLER else root) / name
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


def validate(root):
    root = Path(root)
    for name in REQUIRED:
        path = root / name
        if path.resolve() != path.absolute():
            raise ValueError(f"配置路径包含链接 {name}")
        try:
            value = json.loads(path.read_bytes())
        except (OSError, ValueError) as exc:
            raise ValueError(f"必要配置不可读 {name}") from exc
        if not isinstance(value, list if name == "lib/floating_value.json" else dict):
            raise ValueError(f"配置结构异常 {name}")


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


def _capture(root, data_root):
    validate(root)
    contents = {name: path.read_bytes() for name, path in _paths(root, data_root)}
    hashes = {name: _digest(data) for name, data in contents.items()}
    key = _digest(json.dumps(hashes, sort_keys=True).encode())
    return key, hashes, contents


def _previous(history):
    pointer = history / "active.json"
    return json.loads(pointer.read_bytes()) if pointer.exists() else {}


def _record(history, capture, source, *, force=False):
    version, hashes, contents = capture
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
                if previous.get(name) == hashes[name] and old.is_file() and _digest(old.read_bytes()) == hashes[name]:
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
    changes = sorted(k for k in previous.keys() | hashes.keys() if previous.get(k) != hashes.get(k))
    sources = prior.get("sources", {})
    sources.update(dict.fromkeys(changes, source))
    event = dict(schema=1, id=version, previous=prior.get("id"), at_ns=time.time_ns(),
                 source=source, changed=changes, deleted=sorted(previous.keys() - hashes.keys()),
                 pid=os.getpid())
    with (history / "events.jsonl").open("ab") as out:
        out.write(json.dumps(event).encode() + b"\n")
        out.flush()
        os.fsync(out.fileno())
    _atomic(history / "active.json", json.dumps(dict(event, files=hashes, sources=sources)).encode())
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


def snapshot(root, data_root, source):
    root, data_root = Path(root).absolute(), Path(data_root).absolute()
    history = data_root / "config_versions"
    with _lock(history, True):
        if (history / "pending.json").exists():
            raise RuntimeError("配置写入未闭合，请先恢复")
        return _record(history, _capture(root, data_root), source, force=True)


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
        path = (data_root if name == CONTROLLER else root) / name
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
            _restore(Path(root), Path(data_root), history, _previous(history)["id"])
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
            _record(history, _capture(root, data_root), source)
        except BaseException:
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


def http_changes():
    return {k for k, v in _previous(_history()).get("sources", {}).items() if v.startswith("http")}
