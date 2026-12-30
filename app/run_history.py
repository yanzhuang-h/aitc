"""只记录实例实际加载的版本，不经由发送或控制接口补采历史。"""
import hashlib
import json
import logging
import logging.handlers
import os
from pathlib import Path
import shutil
import stat
import tempfile
import time
from uuid import uuid4

from app import paths, config_store

_FLAGS = (
    "AITC_FLOW_ALLOCATOR_PILOT_MODE", "AITC_FLOW_ALLOCATOR_PILOT_ROADS",
    "AITC_FLOW_ALLOCATOR_SHADOW_ENABLED", "AITC_FLOW_ALLOCATOR_SHADOW_ROADS",
    "AITC_CONFIG_SYNC_TASKS", "AITC_ENABLE_CONFIG_SYNC",
    "AITC_ENABLE_PREDICTION_SCHEDULER", "AITC_CONTROL_SNAPSHOT_ENABLED", "AITC_DECISION_INTERVAL_SECONDS",
    "AITC_EXPERIENCE_POOL_ENABLED", "AITC_GREEN_WAVE_SHADOW_ENABLED",
)
_run = None
_experience = None


def boot_id():
    run = _run
    return run["boot_id"] if run else None


def _run_dir():
    return paths.DATA_ROOT / "server_logs" / _run["boot_id"]


class _Segment(logging.handlers.TimedRotatingFileHandler):
    def rotate(self, source, dest):
        # 先断开本启动段创建的别名。若在 rename 后、新段 _open 前退出，
        # 旧日志仍完整留在 shared，但版本目录不能遗留指向归档的硬链接。
        alias = paths.PROJECT_ROOT / "server.log"
        try:
            link = alias.lstat()
            current = os.lstat(source)
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISREG(link.st_mode) and link.st_nlink == 2 and os.path.samestat(link, current):
                alias.unlink()
        super().rotate(source, dest)

    def _open(self):
        # 每个启动段用独立物理日志。旧命令仍可从版本目录读取同一 inode。
        stream = super()._open()
        active = paths.PROJECT_ROOT / "server.log"
        try:
            if active.is_symlink():
                raise ValueError("不接管已有日志链接")
            if active.exists() and active.stat().st_nlink == 1:
                backup = active.with_name("server.log.before-" + uuid4().hex)
                # 移走旧的单链原件，避免 replace 新别名前中断留下无法确认的双链接。
                active.rename(backup)
            alias = active.with_name(".server-" + uuid4().hex)
            os.link(self.baseFilename, alias)
            os.replace(alias, active)
        except (OSError, ValueError) as exc:
            logging.getLogger(__name__).warning("server_log_alias_unavailable %s", type(exc).__name__)
        return stream


def log_handler():
    global _run
    if paths.CONFIG_ROOT:
        try:
            info = json.loads((paths.PROJECT_ROOT / "release-info.json").read_bytes())
            _run = dict(boot_id=uuid4().hex, started_ns=time.time_ns(), stopped_ns=None,
                        release={k: info[k] for k in ("version", "commit")})
            _run_dir().mkdir(parents=True, mode=0o700)
            return _Segment(_run_dir() / "server.log", when="midnight", backupCount=7, encoding="utf-8")
        except (OSError, ValueError, KeyError, TypeError):
            _run = None
            logging.getLogger(__name__).exception("run_history_unavailable")
    return logging.handlers.TimedRotatingFileHandler(
        "server.log", when="midnight", backupCount=7, encoding="utf-8")


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


def _archive_experience(table_path, manifest_path):
    pool = table_path.parent.parent
    base = paths.DATA_ROOT / "experience_history"
    if not pool.is_relative_to(paths.DATA_ROOT) or manifest_path != pool / "experience_versions/active_manifest.json":
        raise ValueError("经验路径分流")
    if Path(str(manifest_path) + ".pending").exists():
        raise ValueError("经验正在发布")
    raw = manifest_path.read_bytes()
    manifest = json.loads(raw)
    table = table_path.read_bytes()
    canonical = json.dumps(json.loads(table), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    if _hash(canonical) != manifest["active_sha256"]:
        raise ValueError("活动经验指纹不符")
    files = {"experience_pool/online_experience.json": table,
             "experience_versions/active_manifest.json": raw}
    for key in ("version_path", "rollback_version_path"):
        if not manifest.get(key):
            continue
        path = Path(manifest[key])
        if path.parent != manifest_path.parent or not path.name.startswith("experience_") or path.suffix != ".json" or path.is_symlink():
            raise ValueError("经验版本路径异常")
        if key == "rollback_version_path" and not manifest.get("previous_sha256") and not path.exists():
            continue
        files[str(path.relative_to(pool))] = path.read_bytes()
    if manifest_path.read_bytes() != raw or table_path.read_bytes() != table:
        raise ValueError("采集期间经验变化")
    hashes = {k: _hash(v) for k, v in files.items()}
    key = _hash(json.dumps(hashes, sort_keys=True).encode())
    base.mkdir(parents=True, exist_ok=True)
    if not (base / key).exists():
        stage = Path(tempfile.mkdtemp(dir=base))
        try:
            for name, data in files.items():
                config_store._atomic(stage / "files" / name, data)
            config_store._atomic(stage / "manifest.json", json.dumps(hashes).encode())
            stage.rename(base / key)
        finally:
            if stage.exists():
                shutil.rmtree(stage)
    return key


def published(table_path, manifest_path):
    global _experience
    if _run is None:
        return
    at = time.time_ns()
    _experience = None
    try:
        _experience = _archive_experience(Path(table_path).resolve(), Path(manifest_path).resolve())
    except (OSError, ValueError, TypeError, KeyError):
        logging.getLogger(__name__).warning("experience_history_gap at_ns=%s", at)
    try:
        events = paths.DATA_ROOT / "experience_history/events.jsonl"
        events.parent.mkdir(parents=True, exist_ok=True)
        with events.open("ab") as out:
            event = dict(boot_id=_run["boot_id"], at_ns=at, id=_experience)
            out.write(json.dumps(event).encode() + b"\n")
            out.flush()
            os.fsync(out.fileno())
    except OSError:
        logging.getLogger(__name__).warning("experience_event_gap at_ns=%s", at)


def experience_id():
    return _experience


def record(*, stopped=False):
    if _run is None:
        return
    try:
        if stopped:
            _run.update(stopped_ns=time.time_ns())
        else:
            from app.config import ExperienceReleaseSettings
            from lib.data_ANS.experience_reader import runtime_experience_path
            table = runtime_experience_path()
            published(table, ExperienceReleaseSettings().active_manifest_path)
            _run.update(pool=str(table.parent.parent.relative_to(paths.DATA_ROOT)),
                        flags={k: os.environ[k] for k in _FLAGS if k in os.environ},
                        config_id=config_store.current_id(), experience_id=_experience)
        config_store._atomic(_run_dir() / "run.json", json.dumps(_run).encode())
    except (OSError, ValueError, TypeError, KeyError):
        logging.getLogger(__name__).exception("run_history_gap")
