"""在现有部署锁内完成配置预演、停旧后的最终复核与回切副本准备。"""

import argparse
from datetime import datetime, timezone
import hashlib
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import shutil
import sys
import time
from tempfile import mkdtemp, NamedTemporaryFile

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from app import config_store

STATE = ".aitc-upgrade"
ACTIVE = "active.json"
PLAN = ".aitc-config-plan.json"
COMPAT = ".aitc-compat.json"
SINGLE = {
    "AITC_ROAD_INFO_PATH": "lib/road_info.json",
    "AITC_GREEN_WAVE_CORRIDORS_PATH": "lib/green_wave_corridors.json",
    "AITC_INTERSECTION_RESULT_CONFIG_PATH": "intersection_result_config.json",
}
BASELINES = ("lib/plan_id_overrides.json", "lib/offline_experience.json")


def _now():
    return datetime.now(timezone.utc).isoformat()


def _regular(path):
    if not path.is_symlink():
        path.stat()
    if path.resolve() != path or path.is_symlink() or not path.is_file():
        raise ValueError(f"需要独立普通文件，路径不得含链接：{path}")
    return path


def _read(path):
    return json.loads(_regular(path).read_bytes())


def _write(path, data):
    if path.is_symlink() or path.parent.resolve() != path.parent:
        raise ValueError(f"禁止向链接路径写入：{path}")
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(handle.name, path)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _save(path, data):
    _write(path, (json.dumps(data, ensure_ascii=False, sort_keys=True) + "\n").encode())


def _release(version):
    info = _read(version / "release-info.json")
    if not info.get("version") or not info.get("commit"):
        raise ValueError(f"缺少版本或提交信息：{version}")
    return {k: info[k] for k in ("version", "commit")}


def _env(version):
    from app.config import _strip_inline_comment
    result = {}
    for raw in _regular(version / ".env").read_text(encoding="utf-8").splitlines():
        key, sep, value = raw.strip().partition("=")
        if sep and not key.startswith("#"):
            result.setdefault(key.strip(), _strip_inline_comment(value))
    return result


def _root(version, env, shared):
    if (shared != version.parent / "shared"
            or config_store.data_root_path(version, env.get("AITC_DATA_ROOT", "")) != shared):
        raise ValueError(f"{version.name} 数据根与本实例不一致")
    root = config_store.checked_path(version / env.get("AITC_CONFIG_ROOT", ""), "AITC_CONFIG_ROOT")
    if root not in (version, shared / "config"):
        raise ValueError(f"实例配置根异常：{root}")
    return root


def _overrides(version, root, env):
    result = {}
    for key, name in SINGLE.items():
        if value := env.get(key, "").strip():
            path = config_store.checked_path(version / value, key)
            if root != version and path != root / name:
                raise ValueError(f"{key} 与共享配置冲突")
            result[name] = str(_regular(path))
    return result


def running(parent):
    """只关联同一安装目录下的服务。以实际 argv、cwd 和环境判别，不能从版本号排序。"""
    from tools.deployment_guard import inspect_writer
    record = inspect_writer(parent)
    if not record:
        return None
    pid, version, uid = record
    if uid != os.geteuid():
        raise ValueError("无法确认跨账户写入者")
    env = _env(version)
    for pair in (Path("/proc") / str(pid) / "environ").read_bytes().split(b"\0"):
        key, sep, value = os.fsdecode(pair).partition("=")
        if sep and (key.startswith("AITC_") or key == "NACOS_CONTROLLER_NAMESPACE"):
            env[key] = value
    if inspect_writer(parent) != record:
        raise ValueError("服务进程已经变化")
    return pid, version, env


def _inventory(root, overrides=None):
    if root.resolve() != root or not root.is_dir():
        raise ValueError(f"配置目录异常：{root}")
    overrides = overrides or {}
    result = {}
    schedule = root / config_store.SCHEDULE
    if schedule.resolve() != schedule or (schedule.exists() and not schedule.is_dir()):
        raise ValueError(f"时段目录异常：{schedule}")
    names = [*config_store.FILES, *sorted(str(p.relative_to(root)) for p in schedule.glob("*.json"))]
    for name in names:
        path = Path(overrides.get(name, root / name))
        if path.resolve() != path or path.is_symlink():
            raise ValueError(f"配置路径含链接：{name}")
        if not path.exists() and name not in config_store.REQUIRED and name not in BASELINES:
            continue
        raw = _regular(path).read_bytes()
        try:
            obj = json.loads(raw)
        except ValueError:
            raise ValueError(f"配置 JSON 无法读取：{name}") from None
        if not isinstance(obj, (dict, list)):
            raise ValueError(f"配置结构不兼容：{name}")
        if name == f"{config_store.SCHEDULE}/time_schedule_manifest.json":
            if not isinstance(obj, dict) or obj.get("schema_version") != 1 or not isinstance(obj.get("items"), dict):
                raise ValueError("时段清单结构不兼容")
            # HTTP 可独立删除工作日或周末表，不能由旧清单把已删文件补回来。
            if not all(road.isdigit() for road in obj["items"]):
                raise ValueError("时段清单路口编号无效")
        result[name] = hashlib.sha256(raw).hexdigest()
    return result


def _copy(root, dest, files, overrides):
    for name in files:
        src = _regular(Path(overrides.get(name, root / name)))
        out = dest / name
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, out)


def _stable(root, state, overrides):
    with_exception = None
    for _ in range(3):
        try:
            files = _inventory(root, overrides)
            stage = Path(mkdtemp(prefix="copy-", dir=state))
            _copy(root, stage, files, overrides)
            if files == _inventory(stage) == _inventory(root, overrides):
                config_store.validate(stage)
                return stage, files
        except FileNotFoundError as exc:
            with_exception = exc
    raise ValueError("预演期间配置持续变化或缺项，请重试") from with_exception


def _changes(before, after):
    return {k: {"before": before.get(k), "after": after.get(k)}
            for k in sorted(before.keys() | after.keys()) if before.get(k) != after.get(k)}


def _active(shared):
    path = shared / STATE / ACTIVE
    return _read(path) if path.exists() or path.is_symlink() else None


def init_platform(version, shared):
    """仅用于全新独立父目录。空配置不复制北京路口、时段、经验或协调种子。"""
    if (version.resolve() != version or shared != version.parent / "shared"
            or shared.exists() or shared.is_symlink() or running(version.parent)
            or any(p != version and (p / "release-info.json").exists() for p in version.parent.iterdir())):
        raise ValueError("纯平台首装需要全新的独立安装目录")
    _release(version)
    config_store.validate_platform_paths(shared, {**_env(version), **os.environ}, cwd=version)
    stage = Path(mkdtemp(prefix=".platform-", dir=version.parent))
    root = stage / "config"
    seed = {"lib/floating_value.json": [], "lib/green_wave_corridors.json": {"version": 1, "corridors": {}},
            config_store.INSTANCE: config_store.PLATFORM_INSTANCE}
    for name in (*config_store.REQUIRED, *BASELINES, config_store.INSTANCE):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        _save(path, seed.get(name, {}))
    config_store.snapshot(root, stage, "install:platform")
    stage.rename(shared)


def _source(version, shared):
    live = running(version.parent)
    active = _active(shared)
    dest = shared / "config"
    pure = config_store.platform_only(dest, shared)
    if live:
        pid, origin, env = live
        root = _root(origin, env, shared)
        if active and (origin.name != active["directory"] or active["release"] != _release(origin)):
            if not (origin / COMPAT).is_file() or _read(origin / COMPAT)["active"] != active:
                raise ValueError("运行进程与最近成功启动的版本冲突")
    elif active:
        pending = shared / STATE / "legacy.json"
        if pending.exists() and _read(pending)["active"] == active:
            raise ValueError("已生成旧版回切副本，请核实实际写入者，不能猜选在用目录")
        origin = shared.parent / active["directory"]
        if origin.parent != shared.parent or _release(origin) != active["release"]:
            raise ValueError("最近成功启动的版本身份不符")
        pid, root, env = None, dest, {}
    else:
        older = [p for p in version.parent.iterdir()
                 if p != version and p != shared and (p / "release-info.json").exists()]
        allowed = {STATE, ".aitc-start.lock"}
        if pure:
            allowed.update(("config", "config_versions"))
        unexpected = [p for p in shared.iterdir() if p.name not in allowed]
        if older or unexpected:
            raise ValueError("未查到唯一在用版本，已有部署不能按空环境初始化。请先确认无其他写入者且尚未交接，由现场负责人恢复可信旧实例")
        pid, origin, root, env = None, version, dest if pure else version, {}
    if pure and root != dest:
        raise ValueError("纯平台实例禁止继承旧布局")
    from tools import experience_review as review
    pool = review._source(shared)
    if active and active.get("experience_root") != str(pool):
        raise ValueError("在用经验标记与最近活动版本不一致")
    if live:
        # 1221 与当前启动器均在切到候选池时显式传入这五个路径。
        for key, expected in review._paths(pool).items():
            value = env.get(key, "").strip()
            if (not value and pool != shared) or (value and config_store.checked_path(origin / value, key) != expected):
                raise ValueError(f"写入者实际经验路径与在用池不一致：{key}")
    namespace = env.get("NACOS_CONTROLLER_NAMESPACE", _env(origin).get("NACOS_CONTROLLER_NAMESPACE", ""))
    return dict(pid=pid, directory=origin.name, release=_release(origin),
                controller_scope=_scope(namespace),
                source=str(root), source_identity=_identity(root), live_pool=_identity(pool),
                overrides=_overrides(origin, root, env))


def _scope(value):
    value = value.strip()
    return hashlib.sha256(value.encode()).hexdigest() if value else None


def _check_scope(version, plan):
    # 丢失专用命名空间时，新版仍能监听，但不再同步信号机的两张时段表。
    expected = plan.get("controller_scope")
    if expected:
        key = "NACOS_CONTROLLER_NAMESPACE"
        current = os.environ.get(key, _env(version).get(key, ""))
        if _scope(current) != expected:
            raise ValueError("新旧 Nacos 信号机命名空间不一致，请核对发布配置，禁止切换")


def _verify_base(root, version):
    # 不用旧目录永久遮蔽新基准，也不自动覆盖现场维护值。
    pure = config_store.platform_only(root)
    for name in BASELINES:
        # 纯平台随包基准为空对象，其余安装保留逐项核对。
        if _read(root / name) != ({} if pure else _read(version / name)):
            raise ValueError(f"随包基准存在差异，需先核实转换方案：{name}")


def _state(shared):
    if shared.resolve() != shared:
        raise ValueError("shared 不允许使用链接")
    state = shared / STATE
    if state.is_symlink():
        raise ValueError("配置迁移目录不允许使用链接")
    from tools.deployment_guard import check_node
    check_node(shared)
    check_node(state, optional=True)
    state.mkdir(mode=0o700, exist_ok=True)
    check_node(state)
    return state


def _platform_guard(version, shared):
    if config_store.platform_only(shared / "config", shared):
        config_store.validate_platform_paths(shared, {**_env(version), **os.environ}, cwd=version)


READY = "ready.json"


def _identity(directory):
    if directory.resolve() != directory or not directory.is_dir():
        raise ValueError("预检身份目录缺失或含链接")
    meta = directory.stat()
    return [str(directory), meta.st_dev, meta.st_ino, meta.st_uid]


def _binding(version, shared, origin):
    key = "NACOS_CONTROLLER_NAMESPACE"
    return dict(uid=os.geteuid(), instance=_identity(shared), version=_identity(version),
                origin=_identity(origin), scope=_scope(os.environ.get(key, _env(version).get(key, ""))))


def _journal(shared):
    path = shared / STATE / "handover.json"
    return _read(path) if path.exists() or path.is_symlink() else None


def _committed(event, active):
    if not active or event.get("status") != "listening":
        return False
    if "commit" in event:
        return event["commit"] == active
    # 旧版按这六项登记活动记录。仅 listening 并不证明最后一步已经成功。
    keys = ("directory", "release", "pid", "at", "snapshot", "experience_root")
    return all(key in active and event.get(key) == active[key] for key in keys)


def _recovering(shared, plan):
    event = _journal(shared)
    return (event is not None and not _committed(event, _active(shared))
            and bool(plan.get("permit_id")) and event.get("permit_id") == plan["permit_id"]
            and event.get("permit") == plan)


def _prepared(version, shared):
    """同一版本最近一次部署，且由本实例写入的完整预检回执。"""
    from tools.deployment_guard import ATTEMPT, check_node

    try:
        for path in (version / PLAN, version / ATTEMPT, shared / STATE / READY):
            check_node(path, directory=False, optional=True, writable=False)
        raw = _regular(version / PLAN).read_bytes()
        ready = _read(shared / STATE / READY)
        ticket = _regular(version / ATTEMPT).read_text()
    except FileNotFoundError:
        return None
    if (ready.get("permit_id") != ticket or ready.get("sha256") != hashlib.sha256(raw).hexdigest()):
        return None
    plan = json.loads(raw)
    if not ticket or plan.get("permit_id") != ticket:
        raise ValueError("预检许可与部署批次不一致")
    return plan


def _restart(version, shared, active, event):
    """只从已登记的活动版本和当前共享配置重启，不能用候选目录模板补回删项。"""
    dest = shared / "config"
    last = event.get("permit") if event else None
    binding = _binding(version, shared, version)
    if last:
        expected = dict(last["binding"], origin=last["binding"]["version"])
        if binding != expected:
            raise ValueError("活动实例、版本、运行账户或命名空间变化，禁止直接重启")
    config_id = _identity(dest)
    pool_id = _identity(Path(active["experience_root"]))
    if event and event.get("installed_identity", config_id) != config_id:
        raise ValueError("活动配置目录身份变化，禁止直接重启")
    if last and last["selected_identity"] != pool_id:
        raise ValueError("活动经验目录身份变化，禁止直接重启")
    files = event["files"] if event else _inventory(dest)
    return dict(pid=None, source=str(dest), directory=version.name, release=active["release"],
                overrides={}, active=active, before=files, target=files, backup=str(dest),
                controller_scope=binding["scope"], binding=binding, release_target=active["release"],
                source_identity=config_id, live_pool=pool_id, selected_identity=pool_id,
                permit_id=os.urandom(16).hex(), selected_pool=active["experience_root"], restart=True)


def start_plan(version, shared):
    """持启动锁。交接中断优先，未交接候选仅认完整许可，已登记版本可独立重启。"""
    active, event = _active(shared), _journal(shared)
    if event is not None and not _committed(event, active):
        plan = event.get("permit")
        if not plan or not _recovering(shared, plan) or event.get("directory") != version.name:
            raise ValueError("存在未完成交接，请核实原交接版本和唯一写入者，禁止覆盖")
    else:
        plan = _prepared(version, shared)
        if not plan or plan["active"] != active:
            if not active or active["directory"] != version.name or active["release"] != _release(version):
                raise ValueError("没有本轮完整预检许可，禁止手建、复制计划。请核查实际写入者与交接状态")
            plan = _restart(version, shared, active, event)
    origin = version.parent / plan["directory"]
    if (plan["active"] != active or plan["release_target"] != _release(version)
            or origin.parent != version.parent or _release(origin) != plan["release"]):
        raise ValueError("活动版本、候选版本或预检来源已变，禁止切换")
    _check_scope(version, plan)
    if plan["binding"] != _binding(version, shared, origin):
        raise ValueError("预检实例、版本目录、运行账户或命名空间不一致")
    cfg = shared / "config"
    if _root(version, os.environ, shared) != cfg:
        raise ValueError("启动配置路径与预检不一致")
    _overrides(version, cfg, os.environ)
    if plan["source_identity"] != _identity(Path(plan["source"])):
        raise ValueError("配置来源目录身份变化，禁止切换")
    if not plan.get("restart"):
        backup = Path(plan["backup"])
        if backup.parent != shared / STATE or _inventory(backup) != plan["before"]:
            raise ValueError("预检副本变更，禁止切换")
    if event is not None and not _committed(event, active):
        _undo_uncommitted(shared, event)
    return plan


def preflight(version, shared, *, expected_writer=None):
    from tools import deployment_guard, experience_review as review

    deployment_guard.revoke_local_attempt(version, shared)
    deployment_guard.check_migration(version, shared)
    state = _state(shared)
    # 直接调用预检也需撤销旧许可。环境准备入口另在创建虚拟环境前撤销一次。
    ticket = deployment_guard.begin_preflight(version)
    deployment_guard.check_node(state / READY, directory=False, optional=True)
    _save(state / READY, {"status": "checking", "permit_id": ticket})
    active, event = _active(shared), _journal(shared)
    if event is not None and not _committed(event, active):
        raise ValueError("存在未完成交接，请核实原交接版本和唯一写入者，禁止重新预检")
    cfg = shared / "config"
    if _root(version, os.environ, shared) != cfg:
        raise ValueError("目标版本配置路径与本实例不一致")
    _overrides(version, cfg, os.environ)
    _platform_guard(version, shared)
    source = _source(version, shared)
    _check_scope(version, source)
    root = Path(source["source"])
    origin = version.parent / source["directory"]
    writer = (source["pid"], origin, os.geteuid()) if source["pid"] else None
    if expected_writer is not None and expected_writer != deployment_guard.writer_key(writer):
        raise ValueError("配置预检时写入者与启动锁内不一致")
    binding, release = _binding(version, shared, origin), _release(version)
    _launcher_contents(shared / "export_daily.sh")
    if cfg.is_symlink() or (shared / "config_versions").is_symlink():
        raise ValueError("共享配置及历史不得使用链接")
    if (shared / "config_versions/pending.json").exists() and root == cfg and not source["pid"]:
        # 预检不写在用配置。只在停旧、持锁的 start 交接点恢复上个事务。
        raise ValueError("存在中断的配置写入，须按最近成功版本的启动计划恢复")
    required = sum(Path(source["overrides"].get(name, root / name)).stat().st_size
                   for name in config_store.REQUIRED)
    if shutil.disk_usage(shared).free < required * 4:
        raise ValueError("磁盘空间不足，无法保留迁移副本及配置历史")
    stage, files = _stable(root, state, source["overrides"])
    if shutil.disk_usage(shared).free < sum((stage / name).stat().st_size for name in files) * 3:
        raise ValueError("磁盘空间不足，无法保留副本及历史")
    _verify_base(stage, version)
    target = files if root == cfg else (_inventory(cfg) if cfg.exists() else None)
    if root != cfg and target is not None and target != files:
        if not (origin / COMPAT).exists() or _read(origin / COMPAT)["base"] != target:
            raise ValueError(f"源和共享目标冲突：{sorted(_changes(target, files))}")
    selected = review._target(version, shared, config_root=stage)
    if (_source(version, shared) != source or _active(shared) != active or _journal(shared) != event
            or _binding(version, shared, origin) != binding or _release(version) != release
            or _inventory(stage) != files or _regular(version / deployment_guard.ATTEMPT).read_text() != ticket):
        raise ValueError("预检期间实例、版本、写入者或副本变化，禁止切换")
    # 跨布局时不能由旧版关闭共享目录的写事务。避免停旧后才发现授权和历史不一致。
    if root != cfg and (shared / "config_versions/pending.json").exists():
        raise ValueError("共享配置有未闭合事务，禁止跨布局接续")
    config_store.checked_publication(shared)
    plan = dict(**source, target=target, before=files, backup=str(stage), prepared_at=_now(),
                release_target=release, active=active, binding=binding, permit_id=ticket,
                selected_pool=str(selected), selected_identity=_identity(selected))
    # 候选单独存在不生效。最后原子写入本实例唯一回执，跨版本、跨实例复制计划均无效。
    deployment_guard.check_migration(version, shared)
    _save(version / PLAN, plan)
    raw = _regular(version / PLAN).read_bytes()
    if json.loads(raw) != plan:
        raise ValueError("预检计划落盘复核失败")
    deployment_guard.check_migration(version, shared)
    try:
        _save(state / READY, {"permit_id": ticket, "sha256": hashlib.sha256(raw).hexdigest()})
        deployment_guard.check_migration(version, shared)
    except (ValueError, OSError):
        # replace 之后目录同步也可能失败，不能让这次报错变成许可。
        deployment_guard.begin_preflight(version)
        raise
    return stage


def _bound_interrupted_runs(shared):
    # 已在启动锁内证实旧进程退出。只能确定结束上界，不能把发现时刻伪造为停机时刻。
    folder = shared / "server_logs"
    if not folder.exists():
        return
    if folder.resolve() != folder:
        raise ValueError("运行段目录含链接")
    at = time.time_ns()
    for path in folder.glob("*/run.json"):
        marker = path.with_name("stop_bound.json")
        if marker.exists():
            continue
        try:
            record = _read(path)
        except (OSError, ValueError):
            print("无法核实历史启动段，导出时需标注缺口", path.parent.name)
            continue
        if isinstance(record, dict) and record.get("stopped_ns") is None:
            _save(marker, {"not_running_by_ns": at})


def checkpoint(shared, event, step, **fields):
    """先写意图，后做操作。只持久化阶段、身份与已有的配置指纹。"""
    event.update(fields, step=step)
    _save(shared / STATE / "handover.json", event)


def _undo_uncommitted(shared, event):
    """调用方已在启动锁内核验交接身份。绝不还原配置、经验数据或在用进程。"""
    from tools import experience_review as review

    if _committed(event, _active(shared)):
        return
    if running(shared.parent):
        raise ValueError("仍有服务写入者，不能撤销未提交的启动标记")
    if event.get("switch_pool"):
        old, new = Path(event["old_pool"]), Path(event["experience_root"])
        current = review._source(shared)
        if current not in (old, new):
            raise ValueError("经验选择另有变更，保留现状，请核实交接记录")
        if current != old:
            marker = shared / review.ACTIVE
            if old == shared:
                _regular(marker).unlink()
            else:
                if review._review(shared, old.parent.name) / "candidate" != old:
                    raise ValueError("原经验目录不一致，禁止恢复标记")
                review._validate(old)
                _write(marker, (old.parent.name + "\n").encode())
    launcher = shared / "export_daily.sh"
    if event.get("new_launcher"):
        contents = _launcher_contents(launcher)
        if event.get("replace_legacy"):
            # 写入意图落盘后、原子替换前中断时，可信旧入口仍在原位。
            if contents == _LAUNCHER:
                _write(launcher, _LEGACY_LAUNCHER)
            elif contents is None:
                raise ValueError("旧日包入口已缺失，需人工核对")
        elif contents == _LAUNCHER:
            launcher.unlink()
        elif contents is not None:
            raise ValueError("日包入口另有变更，保留现状")


def _handover_root(root, dest, plan, previous):
    """一旦配置完成交接，旧布局只能用于核实原始修订，不能覆盖共享配置。"""
    if root == dest or not previous:
        return root
    if _inventory(root, plan["overrides"]) != previous.get("origin_files", previous["files"]):
        raise ValueError("交接中断后旧配置又有变化，保留双方，禁止覆盖")
    if previous.get("installed"):
        if not dest.is_dir() or dest.resolve() != dest:
            raise ValueError("已交接的共享配置缺失，禁止从旧目录回填")
        return dest
    return root


def handover(version, shared):
    """仅在原启动互斥锁内、两端口预检通过后调用。停旧后的源目录才是最终修订。"""
    if running(version.parent):
        raise ValueError("仍有在用服务，禁止启动第二个写入进程")
    from tools.deployment_guard import check_migration
    check_migration(version, shared)
    plan = start_plan(version, shared)
    _platform_guard(version, shared)
    _bound_interrupted_runs(shared)
    state = _state(shared)
    active = _active(shared)
    dest = shared / "config"
    if plan["active"] != active:
        raise ValueError("活动版本已变，禁止切换")
    root = Path(plan["source"])
    origin = version.parent / plan["directory"]
    if (state / "legacy.json").exists():
        rollback = _read(state / "legacy.json")
        if rollback["active"] == active and rollback["directory"] != origin.name:
            raise ValueError("旧版回切后须在其运行期间重新部署预检，防止丢失后续写入")
    if origin.parent != shared.parent or root not in (origin, dest) or _release(origin) != plan["release"]:
        raise ValueError("预检来源不再可信")
    previous = _journal(shared) if _recovering(shared, plan) else {}
    root = _handover_root(root, dest, plan, previous)
    if (shared / "config_versions/pending.json").exists():
        if root != dest:
            raise ValueError("共享配置有未闭合事务，禁止跨布局接续")
        config_store.recover(root, shared)
    config_store.checked_publication(shared)
    config_store.platform_only(dest, shared)
    stage, files = _stable(root, state, {} if root == dest else plan["overrides"])
    if previous.get("installed") and previous["installed_identity"] != _identity(dest):
        raise ValueError("中断后共享配置目录身份变化，禁止覆盖")
    if previous.get("installed") and (previous.get("snapshot") or previous["files"] != files):
        # 新进程启动后可能已收到 HTTP/Nacos 的更新。只认本实例已提交的配置版本。
        record = _read(shared / "config_versions/active.json")
        if files != {key: value for key, value in record["files"].items()
                     if key not in config_store.RUNTIME_FILES}:
            raise ValueError("中断后共享配置与已提交版本不符，保留原件，禁止覆盖")
    if files.get(config_store.INSTANCE) != plan["before"].get(config_store.INSTANCE):
        raise ValueError("预检后实例标识变更")
    _verify_base(stage, version)
    from tools import experience_review as review
    if _identity(review._source(shared)) != plan["live_pool"]:
        raise ValueError("经验选择与预检前的在用池不一致，禁止切换")
    selected = review._target(version, shared, config_root=stage)
    if str(selected) != plan["selected_pool"] or _identity(selected) != plan["selected_identity"]:
        raise ValueError("经验选择与预检或活动版本不一致，禁止切换")
    changes = _changes(plan["before"], files)
    journal = state / "handover.json"
    if dest.is_symlink():
        raise ValueError("禁止替换配置链接")
    target = _inventory(dest) if dest.exists() else None
    event = dict(directory=version.name, release=_release(version), backup=plan["backup"],
                 permit_id=plan["permit_id"], permit=plan,
                 source=str(root), stage=str(stage), files=files, changes=changes, started_at=_now())
    event["origin_files"] = previous.get("origin_files", files)
    if previous.get("saved"):
        event["saved"] = previous["saved"]
    check_migration(version, shared)
    if root != dest and target != files:
        recovering = (previous.get("status") == "prepared" and previous.get("files") == files
                      and previous.get("directory") == version.name and target is None
                      and previous.get("saved") and _inventory(Path(previous["saved"])) == plan["target"])
        if target != plan["target"] and not recovering:
            raise ValueError("停旧后共享目录发生无法解释的变化，已保留原件")
        saved = state / (stage.name + "-previous")
        event["saved"] = previous["saved"] if recovering else (str(saved) if target is not None else None)
        checkpoint(shared, event, "replace_config", status="prepared")
        if target is not None:
            dest.rename(saved)
        stage.rename(dest)
    if _inventory(dest) != files:
        raise ValueError("切换复核失败，保留所有来源和副本")
    event["installed_identity"] = _identity(dest)
    checkpoint(shared, event, "snapshot", status="starting", installed=True)
    source = "install" if root == version and not active and not plan["pid"] else "upgrade:handover"
    check_migration(version, shared)
    event["snapshot"] = config_store.snapshot(dest, shared, source, deleted=plan["before"].keys() - files.keys())
    checkpoint(shared, event, "review")
    print(f"启动前核对 {len(files)} 项，预检后新增、修改或删除 {len(changes)} 项，记录 {journal}")
    return event


_LEGACY_LAUNCHER = b"""#!/usr/bin/env bash
# AITC managed daily exporter
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
state=.aitc-upgrade/active.json
[[ -f "$state" && ! -L "$state" ]] || { echo 'AITC exporter unavailable' >&2; exit 1; }
release=$(python3 -I -B -c 'import json,sys; print(json.load(open(sys.argv[1]))["directory"])' "$state")
[[ "$release" != . && "$release" != .. && "$release" =~ ^[a-zA-Z0-9._-]+$ ]] || exit 1
dir="../$release"
[[ ! -L "$dir" && ! -L "$dir/tools" && -f "$dir/tools/export_daily.sh" && ! -L "$dir/tools/export_daily.sh" ]] || exit 1
exec bash "$dir/tools/export_daily.sh" "$@"
"""


# shared 固定入口在首次分派前不能导入版本代码或加载 .venv。
_LAUNCHER = """#!/usr/bin/env bash
set -euo pipefail
unset CDPATH BASH_ENV
cd -P -- "$(/usr/bin/dirname -- "${BASH_SOURCE[0]}")"
exec /usr/bin/python3 -I -B -S - "$@" <<'PY'
import json, os, re, stat, sys
from pathlib import Path

def trusted(path, *, file=False, ancestor=False):
    info = path.lstat()
    allowed = (0, uid) if ancestor else (uid,)
    valid = stat.S_ISREG(info.st_mode) and info.st_nlink == 1 if file else stat.S_ISDIR(info.st_mode)
    sticky = ancestor and info.st_mode & stat.S_ISVTX
    if not valid or info.st_uid not in allowed or (info.st_mode & 0o022 and not sticky):
        sys.exit(f"日包入口不可信：{path} UID={info.st_uid} 模式={stat.S_IMODE(info.st_mode):04o}")

uid = os.geteuid()
shared = Path.cwd()
try:
    for path in reversed(shared.parent.parents):
        trusted(path, ancestor=True)
    trusted(shared.parent)
    trusted(shared)
    trusted(shared / "export_daily.sh", file=True)
    state = shared / ".aitc-upgrade"
    trusted(state)
    trusted(state / "active.json", file=True)
    active = json.loads((state / "active.json").read_bytes())
    name = active.get("directory") if isinstance(active, dict) else None
    if not isinstance(name, str) or not re.fullmatch("[A-Za-z0-9._-]+", name) or name in (".", ".."):
        sys.exit("活动版本目录无效")
    owner = active.get("service_uid", uid)
    if type(owner) is not int or owner != uid:
        sys.exit("日包导出账户与活动版本服务身份不一致")
    version = shared.parent / name
    trusted(version)
    trusted(version / "tools")
    entry = version / "tools/export_daily.sh"
    trusted(entry, file=True)
    os.execv("/bin/bash", ["/bin/bash", str(entry), *sys.argv[1:]])
except (ValueError, OSError):
    sys.exit("日包入口无法核实，请检查活动版本与目录权限")
PY
""".encode()


def _launcher_contents(launcher):
    from tools.deployment_guard import check_node
    if not (launcher.exists() or launcher.is_symlink()):
        return None
    check_node(launcher, directory=False, writable=False)
    contents = _regular(launcher).read_bytes()
    if contents not in (_LAUNCHER, _LEGACY_LAUNCHER):
        raise ValueError("固定导出入口已有其他内容，已保留")
    return contents


def check_child(version, shared, pid, pool, settings, *, event=None):
    from tools import experience_review as review
    actual = running(version.parent)
    if not actual or actual[:2] != (pid, version) or _root(version, actual[2], shared) != shared / "config":
        raise ValueError("子进程路径或有效配置与预期不一致")
    if pool != shared and any(actual[2].get(k) != str(v) for k, v in review._paths(pool).items()):
        raise ValueError("子进程使用的经验池与预期不一致")
    config_store.validate(shared / "config")
    # 只读直连已校验归属的本机监听口，不用系统代理，不跟随重定向。
    host = "127.0.0.1" if settings.http_host in ("", "0.0.0.0") else settings.http_host
    for name in ("road_info", "cross_info"):
        if event is not None:
            checkpoint(shared, event, name)
        path = shared / "config" / "lib" / f"{name}.json"
        for _ in range(3):
            before = _read(path)
            connection = HTTPConnection(host, settings.http_port, timeout=5)
            try:
                connection.request("GET", f"/{name}?full=true")
                response = connection.getresponse()
                result = json.loads(response.read())
                if response.status != 200 or not isinstance(result, dict) or result.get("status") != "success":
                    raise ValueError(f"{name} 业务只读检查失败")
            except (HTTPException, ValueError) as exc:
                raise ValueError(f"{name} 业务只读检查失败") from exc
            finally:
                connection.close()
            if result.get("items") in (before, _read(path)):
                break
        else:
            raise ValueError(f"{name} 业务回读和落盘不一致，禁止标记启动成功")


def finish(version, shared, event, pid, pool):
    from tools import experience_review as review

    state = shared / STATE
    if str(pool) != event["permit"]["selected_pool"]:
        raise ValueError("活动登记经验池与本次许可不一致")
    prior = review._source(shared)
    if "old_pool" in event and str(prior) != event["old_pool"]:
        raise ValueError("启动期间在用经验池变化，禁止覆盖")
    if (version / "tools/export_daily.sh").is_file():
        launcher = shared / "export_daily.sh"
        contents = _launcher_contents(launcher)
        if contents != _LAUNCHER:
            checkpoint(shared, event, "export_daily", new_launcher=True, replace_legacy=contents is not None)
            _write(launcher, _LAUNCHER)
    if "old_pool" in event and prior != pool:
        checkpoint(shared, event, "experience_current", switch_pool=True)
        _write(shared / review.ACTIVE, (pool.parent.name + "\n").encode())
        if review._source(shared) != pool:
            raise ValueError("切换后经验池标记复核失败")
    event.update(pid=pid, at=_now(), experience_root=str(pool))
    commit = {k: event[k] for k in ("directory", "release", "pid", "at", "snapshot", "experience_root")}
    commit["service_uid"] = os.geteuid()
    # 监听不代表交接成功。active 与本次 commit 完全一致是唯一提交点。
    checkpoint(shared, event, "active", status="listening", commit=commit)
    _save(state / (Path(event["stage"]).name + ".json"), event)
    _save(state / ACTIVE, commit)


def _legacy_sync_guard(env, root, shared, files):
    """旧版首次轮询没有本地冲突检测。仅当上次成功同步的落盘证据仍吻合时允许回切。"""
    if not env.get("NACOS_PASSWORD") or env.get("AITC_ENABLE_CONFIG_SYNC", "").lower() in ("0", "false", "no", "off"):
        return
    tasks = {"floating_value": "lib/floating_value.json",
             "intersection_result": "intersection_result_config.json",
             "road_state": "lib/road_state.json",
             "time_schedule": f"{config_store.SCHEDULE}/time_schedule_manifest.json"}
    names = {n.strip() for n in env.get("AITC_CONFIG_SYNC_TASKS", "").split(",") if n.strip()}
    if env.get("NACOS_CONTROLLER_NAMESPACE") or "controller_timetable" in names:
        tasks["controller_timetable"] = config_store.CONTROLLER
    sync = "nacos_sync_state.json"
    state = _read(root / sync) if sync in files else {}
    for name in sorted(names or tasks):
        record = state.get(name.replace("_", "-"), {})
        known = record.get("files", {})
        if name not in tasks or not record.get("revision") or not known.get(tasks[name]):
            raise ValueError(f"无法证明旧版 Nacos 首轮同步无损，已阻止回切 {name}")
        for key, digest in known.items():
            current = files.get(key)
            if key == config_store.CONTROLLER:
                current = hashlib.sha256(_regular(shared / key).read_bytes()).hexdigest()
            if current != digest:
                raise ValueError(f"本地配置与最后 Nacos 同步不一致，已阻止回切 {key}")


def _check_legacy_pool(manifest, sample):
    # 1221 已支持样本池内的车道来源标记，但运行算法不读取新发布清单里的掩码。
    if (manifest.get("seeded_point_lane_masks") or manifest.get("rollback_seeded_point_lane_masks")
            or sample.get("pending_publication")):
        raise ValueError("旧版不支持已发布的车道掩码或有待发布记录，已阻止降级")
    masks = sample.get("seeded_point_lane_masks", {})
    if masks != {}:
        from lib.data_ANS.experience_release import _canonical_hash, _validated_masks
        table = sample.get("rolling_table")
        if not isinstance(table, dict) or _canonical_hash(table) != manifest.get("active_sha256"):
            raise ValueError("样本池车道掩码与活动经验不匹配，已阻止降级")
        _validated_masks(table, masks)


def legacy_copy(version, shared, old):
    """停旧后准备隔离的旧布局。保留随包部署工具、独立环境及池选择逻辑，不启动服务。"""
    from tools import experience_review as review

    if config_store.platform_only(shared / "config", shared):
        raise ValueError("旧布局不支持纯平台实例")
    if old.parent != version.parent or old == version or old.resolve() != old:
        raise ValueError("旧版本必须是同一实例的独立目录")
    active = _active(shared)
    if not active or active["directory"] != version.name or active["release"] != _release(version):
        raise ValueError("请从已确认的当前版本执行回切预演")
    event = _journal(shared)
    if event and not _committed(event, active):
        raise ValueError("交接尚未完成，不能从上次活动记录生成旧版副本")
    if running(version.parent):
        raise ValueError("服务仍在运行，不能冻结回切副本")
    if (shared / "config_versions/pending.json").exists():
        raise ValueError("共享配置有未闭合事务，不能冻结旧布局副本")
    if config_store.checked_publication(shared) is not None:
        raise ValueError("旧版无法执行平台接管和撤销，禁止有损回退")
    old_info = _release(old)
    if old_info["commit"] != "38ae026599f8bd91b5d458287850893705fc4ee3":
        raise ValueError("此旧版尚无可验证的兼容规则，已阻止降级")
    old_env, current_env = _env(old), _env(version)
    if _root(old, old_env, shared) != old or _overrides(old, old, old_env):
        raise ValueError("旧版存在路径覆盖，不能安全降级")
    keys = {key for key in old_env.keys() | current_env.keys() if key.startswith(("AITC_", "NACOS_"))}
    if any(old_env.get(k) != current_env.get(k) for k in keys - {"AITC_CONFIG_ROOT"}):
        raise ValueError("新旧环境、Nacos 或保护条件不一致，禁止自动降级")
    for script in ("deploy.sh", "start.sh", "experience_review.py"):
        _regular(old / "tools" / script)
    live = review._source(shared)
    if (live / review.TABLE).exists() or (live / review.MANIFEST).exists():
        with review._read_locks(live):
            review._validate(live)
            manifest = _read(live / review.MANIFEST)
            sample = _read(live / review.SAMPLES).get("state", {})
            _check_legacy_pool(manifest, sample)
    root = shared / "config"
    _verify_base(root, old)
    stage, base = _stable(root, _state(shared), {})
    _legacy_sync_guard(old_env, stage, shared, base)
    copy = Path(mkdtemp(prefix=old.name + "-compat-", dir=old.parent))
    excludes = shutil.ignore_patterns(".venv", "__pycache__", ".aitc-*", "server.log*", "AITC.log",
                                      "logs_data", "experience_pool", "experience_versions")
    def skip(folder, names):
        ignore = set(excludes(folder, names))
        for name in set(names) - ignore:
            path = Path(folder) / name
            rel = str(path.relative_to(old))
            if rel in config_store.FILES or rel == config_store.SCHEDULE:
                ignore.add(name)
            elif path.is_symlink():
                raise ValueError(f"旧版目录存在链接：{rel}")
        return ignore

    shutil.copytree(old, copy, dirs_exist_ok=True, ignore=skip)
    _copy(stage, copy, base, {})
    if _inventory(copy) != base or _release(copy) != old_info or _inventory(root) != base:
        raise ValueError("回切兼容副本校验失败")
    _save(copy / COMPAT, {"base": base, "active": active, "source": str(old), "backup": str(stage)})
    _save(shared / STATE / "legacy.json", {"active": active, "directory": copy.name})
    return copy


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("inspect", "prepare-rollback", "init-platform"))
    parser.add_argument("--legacy", type=Path)
    args = parser.parse_args()
    shared = ROOT.parent / "shared"
    if args.action == "init-platform":
        init_platform(ROOT, shared)
        print("已建立纯平台空实例，未启动服务", shared)
        return
    from tools import deployment_guard
    if args.action == "inspect":
        print(f"检查账户 EUID={os.geteuid()}，安装根 {deployment_guard.describe(ROOT.parent)}，"
              f"版本 {deployment_guard.describe(ROOT)}，shared {deployment_guard.describe(shared)}")
        writer = deployment_guard.inspect_writer(ROOT.parent)
        if writer:
            print("进程候选", writer[0], writer[1].name, "有效 UID", writer[2])
        live = running(ROOT.parent)
        active, event = _active(shared), _journal(shared)
        if live:
            print("唯一运行进程", live[0], live[1].name, "配置根", _root(live[1], live[2], shared))
        else:
            print("未发现服务进程，无可确认的生效配置")
        print("最近登记", (active or {}).get("directory", "无"))
        if event:
            config = shared / "config"
            print("交接", event["directory"], event.get("step", event.get("status", "未知")),
                  "已提交" if _committed(event, active) else "未提交",
                  "子进程", event.get("pid", "未记录"), event.get("child", "以进程核验为准"),
                  "共享配置", ("与交接一致" if _inventory(config) == event["files"] else "已变化")
                  if config.exists() else "缺失")
        else:
            print("无交接记录，请核查预检与原服务，禁止手建计划")
        return
    if not args.legacy:
        parser.error("prepare-rollback 需要 --legacy 指明待回切版本")
    config_store.checked_path(shared, "shared")
    if ".." in args.legacy.parts and args.legacy.parts != ("..", args.legacy.name):
        raise ValueError("旧版本必须是同一实例的独立目录")
    legacy = config_store.checked_path(args.legacy, "旧版目录")
    deployment_guard.check(ROOT)
    with deployment_guard.locked(shared / ".aitc-start.lock"):
        deployment_guard.check(ROOT)
        print("已准备旧布局副本，未启动服务", legacy_copy(ROOT, shared, legacy))


if __name__ == "__main__":
    os.umask(0o077)
    try:
        main()
    except (OSError, ValueError, KeyError) as exc:
        sys.exit(f"升级检查失败：{exc}")
