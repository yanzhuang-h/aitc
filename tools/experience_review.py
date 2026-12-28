"""版本目录的可选隔离补训、环境预检、启动和独立导出。只有 start 启动服务。"""

import argparse
from contextlib import contextmanager, ExitStack
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
import fcntl
from hashlib import file_digest
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import time
import sys
import tarfile
from tempfile import mkdtemp, NamedTemporaryFile

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from lib.data_ANS.experience_release import _canonical_hash

TABLE = Path("experience_pool/online_experience.json")
SAMPLES = TABLE.with_name("online_experience_samples.json")
ROLLING = TABLE.with_name("online_experience_rolling.json")
MANIFEST = Path("experience_versions/active_manifest.json")
TIMETABLE = Path("datahub/runtime/controller_timetable.json")
CONFIG = ("lib/cross_info.json", "lib/road_info.json", "lib/plan_id_overrides.json")
REPORT = "review.json"
PENDING = ".aitc-backfill"
ACTIVE = Path("experience_reviews/current")


def _today():
    return datetime.now(ZoneInfo("Asia/Shanghai")).date()


def _history(shared, today):
    # 只记录已停写的来源日。当天仍在持续追加，迟到记录交给日更逻辑复查。
    result = {}
    logs = shared / "logs_data"
    for kind in ("flow", "extend", "queue"):
        for path in sorted((logs / kind).glob(f"????-??-??_{kind}.txt")):
            try:
                day = date.fromisoformat(path.name[:10])
            except ValueError:
                continue
            if day < today and path.is_file():
                stat = path.stat()
                result[str(path.relative_to(logs))] = [stat.st_ino, stat.st_size, stat.st_mtime_ns]
    return result


def _release(version):
    path = version / "release-info.json"
    return _read(path)["commit"] if path.is_file() else None


def _read(path):
    return json.loads(path.read_bytes())


def _save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _sha(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


@contextmanager
def _read_locks(live):
    # 依照日更的加锁顺序。只在复制/复核时持锁，绝不为只读操作创建生产锁文件。
    with ExitStack() as locks:
        for path in (SAMPLES, TABLE):
            handle = locks.enter_context(Path(str(live / path) + ".lock").open("rb"))
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("经验池正在更新，请在日更结束后重试") from None
        yield


def _files(root, *, original=None):
    """只收集经验数据、对应的版本和日记录，排除任意目录扫描、原始报文及凭据。"""
    yield TABLE
    yield SAMPLES
    yield MANIFEST
    if (root / ROLLING).is_file():
        yield ROLLING
    for item in sorted((root / "experience_pool/runs").glob("????-??-??.json")):
        if date.fromisoformat(item.stem).isoformat() == item.stem:
            yield item.relative_to(root)
    manifest = _read(root / MANIFEST)
    for field in ("version_path", "rollback_version_path"):
        value = manifest.get(field)
        if value:
            path = Path(value)
            if path.parent != (original or root) / MANIFEST.parent or not path.name.startswith("experience_") or path.suffix != ".json":
                raise ValueError(f"版本清单 {field} 与当前经验目录不符")
            relative = MANIFEST.parent / path.name
            # 首次从空表发布时清单仍预填回滚路径，但发布器没有写旧版快照。
            if field == "rollback_version_path" and not manifest.get("previous_sha256") and not (root / relative).exists():
                continue
            yield relative


def _validate(root):
    if (root / MANIFEST.with_suffix(".json.pending")).exists():
        raise ValueError("存在待完成的经验发布，请先核实当前版本")
    manifest = _read(root / MANIFEST)
    if Path(manifest.get("runtime_path", "")).resolve() != root / TABLE:
        raise ValueError("清单运行表路径不符，请核实正在使用的 shared 和经验目录")
    active = _canonical_hash(_read(root / TABLE))
    if active != manifest.get("active_sha256"):
        raise ValueError("运行表与活动清单指纹不一致")
    if not manifest.get("version_path"):
        raise ValueError("活动清单缺少版本快照")
    for key, expected in (("version_path", active), ("rollback_version_path", manifest.get("previous_sha256"))):
        if not expected:
            continue
        path = Path(manifest.get(key) or "")
        if path.resolve() != path or path.parent != root / MANIFEST.parent or _canonical_hash(_read(path)) != expected:
            raise ValueError(f"版本快照与活动清单指纹不一致：{key}")
    return active


def _copy(source, dest, relative):
    src = source / relative
    if src.resolve() != src or not src.is_file():
        raise ValueError(f"缺少普通文件或路径含链接：{relative}")
    out = dest / relative
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, out)


def _snapshot(live, shared, before, *, collect_only=False):
    with _read_locks(live):
        _validate(live)
        for path in _files(live):
            _copy(live, before, path)
        if not collect_only or (shared / TIMETABLE).is_file():
            _copy(shared, before, TIMETABLE)


def _seed(before, candidate):
    shutil.copytree(before, candidate)
    # 原清单留作证据。副本必须改用候选路径，即使本次没有新增经验点。
    manifest = _read(candidate / MANIFEST)
    manifest["runtime_path"] = str(candidate / TABLE)
    for key in ("version_path", "rollback_version_path"):
        if manifest.get(key):
            manifest[key] = str(candidate / MANIFEST.parent / Path(manifest[key]).name)
    _save(candidate / MANIFEST, manifest)
    _validate(candidate)


def _paths(candidate):
    return {
        "AITC_EXPERIENCE_RUNTIME_TABLE": candidate / TABLE,
        "AITC_EXPERIENCE_POOL_STATE_DIR": candidate / TABLE.parent,
        "AITC_EXPERIENCE_VERSIONS_DIR": candidate / MANIFEST.parent,
        "AITC_EXPERIENCE_MANIFEST": candidate / MANIFEST,
        "AITC_FLOW_ALLOCATOR_SHADOW_TABLE": candidate / TABLE,
    }


def _config_root(version, shared):
    # 独立补训及导出即使在部署前调用，也要绑定实际配置。
    if os.environ.get("AITC_CONFIG_ROOT"):
        return Path(os.environ["AITC_CONFIG_ROOT"]).resolve()
    if (shared / "config").exists() or (shared / ".aitc-upgrade").exists() or (
        (version / "release-info.json").is_file() and _read(version / "release-info.json").get("version")
    ):
        from tools import config_upgrade
        source = config_upgrade._source(version, shared)
        if source["overrides"]:
            raise ValueError("在用版本有独立路径覆盖，需按实际配置复核补训")
        return Path(source["source"])
    return version


def _config_files(root):
    paths = {key: root / key for key in CONFIG}
    override = os.environ.get("AITC_ROAD_INFO_PATH", "").strip()
    if override:
        paths["lib/road_info.json"] = Path(override).resolve()
    return paths


def _run(version, shared, candidate, log):
    # 保留真实流量的文件身份与修改时间。日更的原始输入检查和去重由同一入口负责。
    root = _config_root(version, shared)
    env = dict(
        PATH=os.defpath, HOME=str(candidate), TZ="Asia/Shanghai",
        AITC_DATA_ROOT=str(candidate), AITC_RUNTIME_OUTPUT_DIR=str(shared / "logs_data"),
        **{key: str(value) for key, value in _paths(candidate).items()},
        AITC_EXPERIENCE_POOL_ARTIFACT_DIR=str(candidate / "daily"),
        AITC_EXPERIENCE_CROSS_INFO=str(root / "lib/cross_info.json"),
        AITC_ROAD_INFO_PATH=str(_config_files(root)["lib/road_info.json"]),
        AITC_LLM_ENABLED="0", AITC_ENABLE_CONFIG_SYNC="0",
    )
    if root != version:
        env["AITC_CONFIG_ROOT"] = str(root)
    command = [sys.executable, "-B", "-u", "tools/backfill_experience.py",
               "--auto", "--roads", "tongzhou", "--apply"]
    with log.open("w", encoding="utf-8") as output:
        with subprocess.Popen(command, env=env, cwd=version, stdout=subprocess.PIPE, text=True) as proc:
            for line in proc.stdout:
                output.write(line)
                output.flush()
                print(line, end="", flush=True)
            return proc.wait()


def _fingerprints(root, *, original=None):
    paths = list(_files(root, original=original))
    if (root / TIMETABLE).is_file():
        paths.append(TIMETABLE)
    return {str(path): _sha(root / path) for path in paths}


def _pack(work, report):
    """不递归打包工作目录，只收本轮白名单内文件，最后才让完整压缩包可见。"""
    _save(work / REPORT, report)
    archive = work / (work.name + ".tar.gz")
    tmp = archive.with_suffix(".tmp")
    with tarfile.open(tmp, "w:gz", compresslevel=3) as tar:
        for name in [REPORT, *report["files"]]:
            path = work / name
            if not path.is_file() or path.resolve() != path:
                raise ValueError(f"回传材料不是独立普通文件：{name}")
            tar.add(path, arcname=name, recursive=False)
    tmp.replace(archive)
    print(f"请回传 {archive}", flush=True)
    return archive


def prepare(version, shared, live, *, collect_only=False):
    reviews = shared / "experience_reviews"
    reviews.mkdir(mode=0o700, exist_ok=True)
    if reviews.is_symlink():
        raise ValueError("请使用独立的经验复核目录")
    work = Path(mkdtemp(prefix=version.name + "-", dir=reviews))
    print(f"本次工作目录 {work}", flush=True)
    before, candidate = work / "before", work / "candidate"
    _snapshot(live, shared, before, collect_only=collect_only)
    today = _today()
    report = dict(version=version.name, commit=_release(version), date=today.isoformat(), source=str(live),
                  config={key: _sha(path) for key, path in _config_files(_config_root(version, shared)).items()},
                  files={"before/" + k: v for k, v in _fingerprints(before, original=live).items()})
    if collect_only:
        report["mode"] = "collect"
        if not (before / TIMETABLE).is_file():
            report["missing"] = [str(TIMETABLE)]
            print("现场未找到时段表快照，已在清单标明，继续导出经验池。")
        _pack(work, report)
        return 0
    _seed(before, candidate)
    log = work / "backfill.log"
    report["history"] = _history(shared, today)
    code = _run(version, shared, candidate, log)
    if not code:
        try:
            _validate(candidate)
            if _read(candidate / SAMPLES).get("state", {}).get("pending_publication"):
                raise ValueError("样本池有待发布记录")
            _fresh_history(report, shared, candidate)
        except (ValueError, OSError) as error:
            code = 1
            report["blocked"] = str(error)
            print(f"暂不切换：{error}", flush=True)
    report.update(mode="prepare", result=code)
    report["files"]["backfill.log"] = _sha(log)
    report["files"].update({"candidate/" + k: v for k, v in _fingerprints(candidate).items()})
    original, updated = _read(before / MANIFEST), _read(candidate / MANIFEST)
    report["table_changed"] = original["active_sha256"] != updated["active_sha256"]
    report["lane_masks_changed"] = (original.get("seeded_point_lane_masks", {})
                                    != updated.get("seeded_point_lane_masks", {}))
    _save(work / REPORT, report)
    if not code:
        check(version, shared, work)
        _write_marker(version / PENDING, work.name)
        print("补训完成，已为本版本准备好经验，旧服务仍使用原池。")
    else:
        print(f"补训未通过（退出码 {code}），未选择本次结果，原池保持不变。")
    return code


def _review(shared, name):
    path = shared / "experience_reviews" / name
    if not name or Path(name).name != name or path.resolve() != path or not (path / REPORT).is_file():
        raise ValueError("复核任务编号无效")
    return path


def _fresh_history(report, shared, candidate):
    today = _today()
    cutoff = date.fromisoformat(report["date"])
    if cutoff > today:
        raise ValueError("补训日期晚于系统时间")
    yesterday = cutoff - timedelta(days=1)
    if any(f"{k}/{yesterday}_{k}.txt" not in report["history"] for k in ("flow", "extend")) or not (
        candidate / "experience_pool/runs" / f"{yesterday}.json"
    ).is_file():
        raise ValueError("缺少补训截止日的成对来源或处理记录，请核实日志截止日")
    if report["history"] != _history(shared, cutoff):
        raise ValueError("历史日志已变化，需复核补档")


def check(version, shared, work, *, config_root=None):
    """复核源池和候选。跨午夜时只复核已处理的来源日，后续日期仍由原日更接续。"""
    report = _read(work / REPORT)
    if report["version"] != version.name or report["mode"] != "prepare" or report["result"] != 0:
        raise ValueError("不是该版本已完成的补训任务，需核对结果")
    active = Path(report["source"])
    if active != _source(shared):
        raise ValueError("在用经验池已切换，请重新补训")
    candidate = work / "candidate"
    _fresh_history(report, shared, candidate)
    if _release(version) != report["commit"]:
        raise ValueError("版本提交已变化")
    expected = report["files"]
    paths = _config_files(config_root or _config_root(version, shared))
    if any(_sha(path) != report["config"][key] for key, path in paths.items()):
        raise ValueError("版本或路口配置已变化，请重新补跑")
    if _sha(shared / TIMETABLE) != expected["before/" + str(TIMETABLE)]:
        raise ValueError("时段快照已变化，请重新补跑")
    if _fingerprints(candidate) != {k.removeprefix("candidate/"): v for k, v in expected.items()
                                    if k.startswith("candidate/")}:
        raise ValueError("候选文件已变化，请重新补训")
    _validate(candidate)
    with _read_locks(active):
        _validate(active)
        current = {"before/" + str(path): _sha(active / path) for path in _files(active)}
        if current != {k: v for k, v in expected.items()
                       if k.startswith("before/") and k != "before/" + str(TIMETABLE)}:
            raise ValueError("旧版经验或日记录有更新，需从最新副本重跑")
    return candidate


def _write_marker(path, name):
    with NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as temp:
        temp.write(name + "\n")
    Path(temp.name).replace(path)


def _source(shared):
    """首版沿用原池，后续普通升级继承上次实际启动选中的池。"""
    current = shared / ACTIVE
    if current.is_symlink():
        raise ValueError("在用经验池标记不得为链接")
    if not current.exists():
        return shared
    candidate = _review(shared, current.read_text().strip()) / "candidate"
    if candidate.resolve() != candidate or not (candidate / MANIFEST).is_file():
        raise ValueError("在用经验目录缺少清单，请核对 shared")
    return candidate


def _target(version, shared, *, config_root=None):
    pending = version / PENDING
    live = _source(shared)
    # 沿用已有经验同样需要完整的活动发布。允许尚无任何经验的首装。
    if (live / MANIFEST).exists() or (live / MANIFEST.with_suffix(".json.pending")).exists():
        _validate(live)
    if pending.is_symlink():
        raise ValueError("待用池标记不得为链接")
    if not pending.exists():
        return live
    work = _review(shared, pending.read_text().strip())
    if work / "candidate" == live:
        return live
    # 待选候选池还没有成为 current，必须在读取候选和签发许可前单独核查。
    from tools import deployment_guard
    deployment_guard.check_node(work)
    deployment_guard.check_node(work / "candidate")
    deployment_guard.check_pool(work / "candidate")
    return check(version, shared, work, config_root=config_root)


def _ports_free(settings):
    # 旧服务由运维停止。启动决策线程前确认两个监听口均可用。
    with ExitStack() as sockets:
        for name in ("http", "tcp"):
            port = getattr(settings, f"{name}_port")
            sock = sockets.enter_context(socket.socket())
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((getattr(settings, f"{name}_host"), port))
            except OSError as exc:
                raise ValueError(f"{name.upper()} 端口 {port} 不可用，请核实旧服务已停止") from exc


def _wait_listening(proc, settings):
    """只认当前子进程实际监听的端口，避免把旧服务或短暂存活当成启动成功。"""
    root = Path("/proc") / str(proc.pid)
    deadline = time.monotonic() + 90
    while proc.poll() is None:
        try:
            listeners = {}
            for row in (root / "net/tcp").read_text().splitlines()[1:]:
                fields = row.split()
                if fields[3] == "0A":  # Linux TCP_LISTEN
                    listeners[f"socket:[{fields[9]}]"] = int(fields[1].split(":")[1], 16)
            ports = {listeners.get(os.readlink(fd)) for fd in (root / "fd").iterdir()}
            if {settings.http_port, settings.tcp_port} <= ports and proc.poll() is None:
                return
        except FileNotFoundError:
            pass  # 进程启动时文件描述符可能恰好被关闭
        if time.monotonic() >= deadline:
            raise ValueError("新版 90 秒内未完成监听，请检查 AITC.log 和 server.log")
        time.sleep(0.3)
    raise ValueError(f"服务已退出（{proc.returncode}），请查看 AITC.log 和 server.log")


def _launch(version, shared, target, settings, *, upgrade=None):
    _ports_free(settings)
    event = upgrade.handover(version, shared) if upgrade else None
    proc = None
    try:
        if upgrade:
            if _target(version, shared) != target:
                raise ValueError("交接期间经验选择发生变化")
            upgrade.checkpoint(shared, event, "open_log", old_pool=str(_source(shared)),
                               experience_root=str(target))
        env = os.environ.copy()
        # 父进程的 -I 不会传给服务。保留版本目录导入与业务变量，隔离旧解释器/包搜索路径。
        for name in ("PYTHONHOME", "PYTHONPATH", "PYTHONUSERBASE", "PYTHONPYCACHEPREFIX"):
            env.pop(name, None)
        if target != shared:
            env.update({key: str(path) for key, path in _paths(target).items()})
        log_path = version / "AITC.log"
        if log_path.is_symlink() or (log_path.exists() and not log_path.is_file()):
            raise ValueError("启动日志必须是普通文件")
        with log_path.open("ab") as log:
            if upgrade:
                upgrade.checkpoint(shared, event, "spawn")
            proc = subprocess.Popen(
                [sys.executable, "-s", "Server_AITC.py"], cwd=version, env=env,
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            if upgrade and proc.poll() is None:
                upgrade.checkpoint(shared, event, "listen", pid=proc.pid)
        _wait_listening(proc, settings)
        if upgrade:
            upgrade.check_child(version, shared, proc.pid, target, settings, event=event)
            if proc.poll() is not None:
                raise ValueError("新版在业务复核后已退出，禁止登记活动版本")
            upgrade.finish(version, shared, event, proc.pid, target)
        elif target != _source(shared):
            _write_marker(shared / ACTIVE, target.parent.name)
    except BaseException as exc:
        # 包括 Ctrl-C。active 原子替换后的目录同步仍可能报错，不能误停已登记服务。
        if upgrade and event.get("commit") and upgrade._committed(event, upgrade._active(shared)):
            raise RuntimeError("活动记录已写入，未停止进程。请核实唯一写入者、监听及磁盘状态") from exc
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired as timeout:
                raise RuntimeError(f"本次子进程 {proc.pid} 未确认退出，禁止重启或回退") from timeout
        if upgrade:
            upgrade._undo_uncommitted(shared, event)
            upgrade.checkpoint(shared, event, event["step"], status="failed",
                               switch_pool=False, new_launcher=False, reason=type(exc).__name__,
                               child="exited" if proc is not None else "not_started")
        raise
    (version / PENDING).unlink(missing_ok=True)
    print(f"新版已监听 HTTP 和 TCP，PID {proc.pid}。数据接收与下发请查 server.log。")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("backfill", "export", "preflight", "start"))
    action = parser.parse_args(argv).action
    expected_writer = os.environ.pop("_AITC_PREFLIGHT_WRITER", None)
    os.umask(0o077)
    shared = ROOT.parent / "shared"
    upgrade = None
    from tools import deployment_guard
    if action in ("backfill", "export"):
        deployment_guard.check(ROOT)
    elif os.environ.get("AITC_CONFIG_ROOT"):
        from tools import config_upgrade as upgrade
        deployment_guard.check(ROOT)
        if shared.is_symlink():
            raise ValueError("shared 不得使用链接")
        if action == "preflight":
            shared.mkdir(mode=0o700, exist_ok=True)
    shared = shared.resolve(strict=True)
    if action == "export":
        return prepare(ROOT, shared, _source(shared), collect_only=True)
    if action == "backfill":
        # 重试失败或进程中断时不误选上一次成功的结果。
        (ROOT / PENDING).unlink(missing_ok=True)
        return prepare(ROOT, shared, _source(shared))

    from app import config_store
    from app.config import RuntimeSettings

    if any(key in os.environ for key in _paths(shared)):
        raise ValueError("存在外部经验路径覆盖，请核对环境")
    settings = RuntimeSettings.from_environment(core_only=True).validate_core()
    for key, path in _paths(shared).items():
        if os.environ.get(key) and (ROOT / os.environ[key]).resolve() != path:
            raise ValueError(f"版本 .env 指定了其他经验路径，请核对 {key}")
    if config_store.data_root_path(ROOT, os.environ.get("AITC_DATA_ROOT", "")) != shared:
        raise ValueError("版本 .env 的 AITC_DATA_ROOT 与 shared 位置不一致")
    if not (ROOT / "Server_AITC.py").is_file():
        raise ValueError("版本缺少 Server_AITC.py")
    deployment_guard.check(ROOT)
    with deployment_guard.locked(shared / ".aitc-start.lock"):
        writer = deployment_guard.check(ROOT)
        if upgrade and action == "preflight":
            observed = deployment_guard.writer_key(writer)
            if expected_writer is not None and observed != expected_writer:
                raise ValueError("启动锁内写入者与环境准备前不一致")
            upgrade.preflight(ROOT, shared, expected_writer=observed)
            plan = upgrade._prepared(ROOT, shared)
            if not plan:
                raise ValueError("完整预检许可未落地，禁止切换")
            if plan["pid"]:
                print(f"环境部署完成，预检通过。在用版本 {plan['directory']} PID={plan['pid']} "
                      f"UID={plan['binding']['uid']}。请按原流程停止该服务后执行 bash tools/start.sh。")
            else:
                print("环境部署完成，预检通过。没有在用服务，核实交接状态后执行 bash tools/start.sh。")
            return 0
        target = (Path(upgrade.start_plan(ROOT, shared)["selected_pool"])
                  if upgrade else _target(ROOT, shared))
        print("本次使用补训结果" if target != _source(shared) else "沿用在用经验池", target / TABLE)
        if action == "start":
            _launch(ROOT, shared, target, settings, upgrade=upgrade)
        else:
            print("仅完成经验核验，未完成配置预检，禁止停旧。")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        sys.exit(f"未完成，请核对：{error}")
