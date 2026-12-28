"""部署和启动的首次写入屏障。只依赖系统 Python 标准库，不需要本版虚拟环境。"""
import contextlib
import errno
import fcntl
import struct
import os
from pathlib import Path
import stat
import subprocess
import sys


def process_uid(proc):
    for line in (proc / "status").read_text().splitlines():
        if line.startswith("Uid:"):
            return int(line.split()[2])
    raise ValueError("无法核实服务有效 UID")


def _server_script(args):
    """只认脚本入口。挂载选项、-c 的字符串、其他脚本的数据参数都不是写者。"""
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif arg in (b"-c", b"-m"):
            break
        elif arg in (b"-W", b"-X", b"--check-hash-based-pycs"):
            skip = True
        elif not arg.startswith(b"-"):
            if arg.rsplit(b"/", 1)[-1] == b"Server_AITC.py" and b"=" not in arg.partition(b"/")[0]:
                return Path(os.fsdecode(arg))
            break
    return None


def inspect_writer(parent):
    """只读识别同一实例。看不见工作目录的疑似服务不能当作无进程。"""
    if not process_table_visible():
        raise ValueError("/proc 隐藏进程，无法确认唯一写入者")
    matches = []
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            args = (proc / "cmdline").read_bytes().split(b"\0")[1:]
            script = _server_script(args)
            if script is None:
                continue
            version = (proc / "cwd").readlink()
            entry = (version / script).resolve()
            if version.parent != parent and entry.parent.parent != parent:
                continue
            if entry != version / "Server_AITC.py":
                raise ValueError("服务入口和工作目录不一致")
            matches.append((int(proc.name), version, process_uid(proc)))
        except (FileNotFoundError, ProcessLookupError):
            if proc.exists():
                raise ValueError("无法核实服务进程状态，请检查 /proc")
        except PermissionError:
            raise ValueError("无法核实服务身份，请检查 /proc 可见性") from None
    if len(matches) > 1:
        raise ValueError("检测到多个服务写入者，禁止迁移")
    return matches[0] if matches else None


def _segment_alias(path, info):
    """仅 run_history._Segment 的同实例双链接允许作为版本日志。"""
    if path.name != "server.log" or info.st_nlink != 2:
        return False
    segments = path.parent.parent / "shared/server_logs"
    check_node(segments)
    for segment in segments.iterdir():
        if len(segment.name) != 32 or any(c not in "0123456789abcdef" for c in segment.name):
            continue
        if not stat.S_ISDIR(segment.lstat().st_mode):
            continue
        try:
            peer = (segment / "server.log").lstat()
        except FileNotFoundError:
            continue
        if os.path.samestat(info, peer):
            check_node(segment)
            return os.path.samestat(path.lstat(), peer)
    return False


def _inheritance(path):
    """Linux 默认 ACL 可覆盖 umask。目录的组权限位取 mask，缺省时才取 group_obj。"""
    try:
        data = os.getxattr(path, "system.posix_acl_default", follow_symlinks=False)
    except OSError as exc:
        if exc.errno in (errno.ENODATA, errno.ENOTSUP):
            return
        raise ValueError(f"{path.name} 默认 ACL 不可核实") from exc
    if data[:4] != struct.pack("<I", 2) or (len(data) - 4) % 8:
        raise ValueError(f"{path.name} 默认 ACL 格式未知")
    perms = {tag: bits for tag, bits, _ in struct.iter_unpack("<HHI", data[4:])}
    if not {1, 4, 32} <= perms.keys():
        raise ValueError(f"{path.name} 默认 ACL 缺少必要项")
    if perms[1] != 7 or (perms.get(16, perms[4]) | perms[32]) & 2:
        raise ValueError(f"{path.name} 默认 ACL 会使新建目录属主权限不足或组、其他用户可写，请核实继承规则")


def check_node(path, *, directory=True, optional=False, writable=True):
    try:
        info = path.lstat()
    except FileNotFoundError:
        if optional:
            return
        raise
    kind_ok = stat.S_ISDIR(info.st_mode) if directory else (
        stat.S_ISREG(info.st_mode) and (info.st_nlink == 1 or _segment_alias(path, info)))
    if not kind_ok:
        raise ValueError(f"{path.name} 类型异常，禁止链接")
    if info.st_mode & 0o022:
        raise ValueError(f"请核实 {path.name} 归属，组或其他用户可写，UID={info.st_uid} 模式={stat.S_IMODE(info.st_mode):04o}")
    if info.st_uid != os.geteuid():
        raise ValueError(f"请核实 {path.name} 归属和写入权限，UID={info.st_uid} 模式={stat.S_IMODE(info.st_mode):04o}")
    bits = (os.X_OK if directory else 0) | (os.W_OK if writable else os.R_OK)
    if not os.access(path, bits, effective_ids=True):
        raise ValueError(f"{path.name} 权限不足")
    if directory and writable:
        _inheritance(path)


def describe(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "未建立"
    return f"UID={info.st_uid} 模式={stat.S_IMODE(info.st_mode):04o}"


def process_table_visible():
    # hidepid 可将另一 UID 的整个进程目录隐去，连 PermissionError 都不会产生。
    with Path("/proc/mounts").open() as mounts:
        for entry in mounts:
            fields = entry.split()
            if fields[1:3] == ["/proc", "proc"]:
                return not any(opt.startswith("hidepid=") and opt not in ("hidepid=0", "hidepid=off")
                               for opt in fields[3].split(","))
    return False


def trusted_root(path):
    """路径及其祖先必须可由 root 独占维护。允许 /tmp 下由 root 创建的私有沙箱。"""
    for part in (path, *path.parents):
        info = part.lstat()
        sticky_parent = part != path and stat.S_ISDIR(info.st_mode) and info.st_mode & stat.S_ISVTX
        if (info.st_uid or stat.S_ISLNK(info.st_mode)
                or (info.st_mode & 0o022 and not sticky_parent)):
            raise ValueError("root 禁止使用其他账户可改写的安装路径或解释器")


def _check_install(version):
    check_node(version)
    for name in ("tools", ".venv", ".venv/bin"):
        check_node(version / name, optional=True)
    for name in ("release-info.json", "Server_AITC.py", ".env", ".venv/.aitc-release",
                 ".venv/.aitc-installing", ".aitc-backfill", "tools/daily_export.py", "tools/daily_logs.py",
                 "tools/daily_sources.py", "tools/backfill_experience.py", "tools/update_env.sh", "tools/experience_review.py", "tools/config_upgrade.py"):
        check_node(version / name, directory=False, optional=True, writable=False)
    for name in ("server.log", "AITC.log", ".aitc-config-plan.json", ".aitc-deploy-attempt"):
        check_node(version / name, directory=False, optional=True)
    interpreter = version / ".venv/bin/python"
    if interpreter.is_symlink():
        real = interpreter.resolve(strict=True)
        if real.stat().st_uid != os.geteuid():
            trusted_root(real)
    else:
        check_node(interpreter, directory=False, optional=True, writable=False)
    if os.geteuid() != 0:
        return

    trusted_root(version)
    # 在导入任意随包代码前检查整个 root 版本，包括 wheels 与已建环境。
    # 只接受 venv 自建的 lib64/python 链接，且最终解释器仍须属于可信来源。
    def fail(error):
        raise error
    for folder, dirs, files in os.walk(version, onerror=fail):
        for name in dirs + files:
            path = Path(folder) / name
            info = path.lstat()
            if info.st_uid or (not stat.S_ISLNK(info.st_mode) and info.st_mode & 0o022):
                raise ValueError("版本树含其他账户可修改的材料，禁止 root 加载")
            if stat.S_ISLNK(info.st_mode):
                if not (path == version / ".venv/lib64"
                        or path.parent == version / ".venv/bin" and name.startswith("python")):
                    raise ValueError("root 版本树含未授权链接")
                trusted_root(path.resolve(strict=True))


def check_existing(path, flags):
    """仅验已有文件实际可打开，不创建、不截断、不抢业务锁。"""
    try:
        path.lstat()
    except FileNotFoundError:
        return
    check_node(path, directory=False)
    try:
        fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ValueError(f"{path.parent.name}/{path.name} 无法打开，请核对有效账户与存储权限") from exc
    try:
        if not os.path.samestat(os.fstat(fd), path.lstat()):
            raise ValueError(f"{path.name} 检查期间被替换")
    finally:
        os.close(fd)


def check_migration(version, shared):
    """预检签发与停旧后交接都需要核实的目标。"""
    check_node(version.parent, writable=not shared.exists())
    if shared.exists():
        _inheritance(version.parent)
    check_node(version)
    check_node(shared, optional=True)
    # 守卫早于应用加载。只检查受管配置各层，缺省文件仍由原有迁移逻辑判断。
    for name in ("config", "config/lib", "config/runtime", "config/time_schedule",
                 "config/time_schedule/schedule_json", "datahub", "datahub/runtime"):
        folder = shared / name
        check_node(folder, optional=True)
        if name not in ("datahub", "config/time_schedule") and folder.exists():
            for item in folder.iterdir():
                if item.suffix == ".json":
                    check_node(item, directory=False, optional=True, writable=False)
    for name in ("config_versions", ".aitc-upgrade", "experience_history", "experience_reviews"):
        check_node(shared / name, optional=True)
    # run_history.record 在启动时即追加；目录或历史文件尚未创建属于正常首装。
    check_existing(shared / "experience_history/events.jsonl", os.O_WRONLY | os.O_APPEND)
    _check_live_pool(shared)
    history = shared / "config_versions"
    check_existing(history / ".lock", os.O_RDWR | os.O_APPEND)
    check_existing(history / "events.jsonl", os.O_RDWR | os.O_APPEND)
    for name in ("active.json", "pending.json"):
        check_node(history / name, directory=False, optional=True, writable=False)


_INPUT_KINDS = ("flow", "extend", "queue", "send", "stage", "radar", "heartbeat",
                "boyan", "overflowWarning", "flow_pre", "queue_pre", "online", "shadow",
                "phase_check", "history")


def _log_day():
    from datetime import datetime, timedelta, timezone
    return str(datetime.now(timezone(timedelta(hours=8))).date())


def _check_data(shared):
    for name in ("logs_data", "logs_data/experience_pool", "logs_data/experience_pool/daily",
                 "server_logs", "daily_exports"):
        check_node(shared / name, optional=True)
    # 日更和启动补跑都可能落在已有日期目录，不只复核当前日期。
    daily = shared / "logs_data/experience_pool/daily"
    if daily.exists():
        for folder in daily.iterdir():
            if folder.match("????-??-??"):
                check_node(folder)
    check_existing(shared / "daily_exports/.export.lock", os.O_WRONLY | os.O_APPEND)
    for name in ("export_daily.sh",
                 ".aitc-upgrade/active.json", ".aitc-upgrade/handover.json", ".aitc-upgrade/ready.json"):
        check_node(shared / name, directory=False, optional=True, writable=False)
    day = _log_day()
    for kind in _INPUT_KINDS:
        folder = shared / "logs_data" / kind
        check_node(folder, optional=True)
        name = f"flow_time_allocator_{day}.jsonl" if kind == "shadow" else f"{day}_{kind}.txt"
        check_existing(folder / name, os.O_WRONLY | os.O_APPEND)
    # 旧单点仍按路口写分钟文件，预测器直接重写当日 JSON。只探测，不清空既有文件。
    exp = shared / "logs_data/EXP"
    check_node(exp, optional=True)
    if exp.exists():
        for road in exp.iterdir():
            if road.name.isdecimal():
                check_node(road)
    for kind in ("flow_predictions", "queue_predictions"):
        folder = shared / "logs_data" / kind
        check_node(folder, optional=True)
        check_existing(folder / f"{kind}_{day}.json", os.O_WRONLY)


def _check_live_pool(shared):
    marker = shared / "experience_reviews/current"
    check_node(marker, directory=False, optional=True, writable=False)
    if marker.exists():
        token = marker.read_text().strip()
        if not token or token in (".", "..") or Path(token).name != token:
            raise ValueError("在用经验标识无效")
        work = marker.parent / token
        check_node(work)
        active = work / "candidate"
        check_node(active)
    else:
        active = shared
    check_pool(active)


def check_pool(active):
    """验证选中的池。日更以 a+ 打开两个锁，预检不建锁、不占锁。"""
    for name in ("experience_pool", "experience_pool/runs", "experience_versions"):
        check_node(active / name, optional=True)
    for name in ("online_experience_samples.json.lock", "online_experience.json.lock"):
        check_existing(active / "experience_pool" / name, os.O_RDWR | os.O_APPEND)
    for name in ("experience_pool/online_experience.json", "experience_pool/online_experience_samples.json",
                 "experience_pool/online_experience_rolling.json", "experience_versions/active_manifest.json"):
        check_node(active / name, directory=False, optional=True)


def _active_version(shared):
    if (shared / ".aitc-upgrade/active.json").exists():
        import json
        active = json.loads((shared / ".aitc-upgrade/active.json").read_bytes())
        uid = active.get("service_uid", os.geteuid()) if isinstance(active, dict) else None
        if type(uid) is not int or uid != os.geteuid():
            raise ValueError("最近活动记录与当前服务身份不一致")
        name = active.get("directory")
        if not name or not isinstance(name, str) or Path(name).name != name or name in (".", ".."):
            raise ValueError("无法核实最近活动版本目录")
        return name


def verify_service(version, writer):
    shared = version.parent / "shared"
    if writer:
        origin = writer[1]
        check_node(origin)
        check_node(origin / "Server_AITC.py", directory=False, writable=False)
        if origin != version:
            _check_install(origin)
    name = _active_version(shared)
    if name:
        origin = version.parent / name
        if origin != version and (not writer or writer[1] != origin):
            _check_install(origin)
    _check_install(version)



def check(version, report=False):
    shared = version.parent / "shared"
    if report:
        print(f"操作者 EUID={os.geteuid()}，安装根 {describe(version.parent)}，版本 {describe(version)}，"
              f"shared {describe(shared)}", flush=True)
    writer = inspect_writer(version.parent)
    if report:
        status = f"{writer[1].name} PID={writer[0]} UID={writer[2]}" if writer else "未确认在用实例"
        print(f"服务进程核对：{status}。预检完成前禁止停旧。", flush=True)
    check_node(shared, optional=True)
    if writer and writer[2] != os.geteuid():
        raise ValueError("服务进程 UID 与部署账户不同")
    if version.resolve() != version:
        raise ValueError("版本路径含链接")
    check_migration(version, shared)
    _check_data(shared)
    verify_service(version, writer)
    for lock in (version / ".aitc-maintenance.lock", shared / ".aitc-start.lock"):
        check_node(lock, directory=False, optional=True)
    return writer


@contextlib.contextmanager
def locked(path, *, create=True):
    """不截断、不跟随链接，持锁再核实一次文件身份。"""
    check_node(path, directory=False, optional=True)
    fd = os.open(path, (os.O_CREAT if create else 0) | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        check_node(path, directory=False)
        if not os.path.samestat(os.fstat(fd), path.lstat()):
            raise ValueError("锁文件发生变化")
        yield
    finally:
        os.close(fd)


ATTEMPT = ".aitc-deploy-attempt"


def revoke_local_attempt(version, shared):
    """重做预检前只注销本版的本地因子。调用方持有版本锁或共享启动锁。"""
    path = version / ATTEMPT
    if not path.exists():
        return
    if shared != version.parent / "shared" or version.resolve() != version:
        raise ValueError("无法确认候选版本与实例绑定")
    # 拒绝在不可信 shared 上读写。这里只能注销本账户、本候选目录的许可，
    # 共享根及活动记录的身份仍由随后的完整预检核实，不能反过来阻止撤销。
    check_node(version.parent, writable=False)
    check_node(version, writable=False)
    writer = inspect_writer(version.parent)
    if writer and writer[2] != os.geteuid():
        raise ValueError("服务进程 UID 与部署账户不同")
    check_node(path, directory=False)
    path.unlink()
    _sync_directory(version)


def begin_preflight(version):
    """已核实身份并持有版本锁。环境准备失败也不得沿用上轮许可。"""
    path = version / ATTEMPT
    check_node(path, directory=False, optional=True)
    # 先撤销本版本的旧票据。磁盘满时不能依赖成功创建新临时文件来使旧票据失效。
    path.unlink(missing_ok=True)
    _sync_directory(version)
    ticket = os.urandom(16).hex()
    _write_ticket(path, ticket)
    return ticket


def _write_ticket(path, ticket):
    from tempfile import NamedTemporaryFile

    version = path.parent
    with NamedTemporaryFile("w", dir=version, delete=False) as tmp:
        try:
            tmp.write(ticket)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    _sync_directory(version)


def _sync_directory(version):
    fd = os.open(version, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def writer_key(writer):
    # 来自持锁的实际观测，仅用于发现变化，不能据此授权或指定运行账户。
    return f"{writer[0]}:{writer[2]}:{writer[1].name}" if writer else "idle"


def _installed_python(version):
    marker = version / ".venv/.aitc-release"
    if marker.is_symlink() or not marker.is_file() or marker.read_text().rstrip("\n") != str(version):
        raise ValueError("本版环境未准备完成")
    return ".venv/bin/python"


def _export(action, version, args):
    # 导出不创建部署锁、不准备环境。日包 JSON 首行和部分交付退出码原样透传。
    if action == "daily":
        import json
        active = json.loads((version.parent / "shared/.aitc-upgrade/active.json").read_bytes())
        if not isinstance(active, dict) or active.get("directory") != version.name:
            raise ValueError("日包入口与活动版本不一致")
        python = _installed_python(version)
        os.execv(python, [python, "-I", "-B", "-S", "tools/daily_export.py", *args])
    python = (_installed_python(version) if (version / ".venv").exists()
              else os.environ.get("AITC_PYTHON") or "python3.11")
    os.execvp(python, [python, "-I", "-B", "tools/experience_review.py", "export"])


def launch(action, version, *, writer=None):
    env = os.environ.copy()
    if action == "preflight":
        import json
        ticket = begin_preflight(version)
        shared = version.parent / "shared"
        ready = shared / ".aitc-upgrade/ready.json"
        # 仅撤销本实例已有的切换许可。抢锁失败、身份拒绝不得改变另一版本的记录。
        if ready.exists() or ready.is_symlink():
            with locked(shared / ".aitc-start.lock"):
                if check(version) != writer:
                    raise ValueError("环境准备前写入者发生变化")
                check_node(ready, directory=False)
                _write_ticket(ready, json.dumps({"status": "checking", "permit_id": ticket}))
        env["_AITC_PREFLIGHT_WRITER"] = writer_key(writer)
    root = str(version.parent / "shared/config")
    if os.environ.get("AITC_CONFIG_ROOT") not in (None, "", root):
        raise ValueError("AITC_CONFIG_ROOT 与实例目录不一致")
    if action in ("preflight", "backfill"):
        import shutil
        if not (version / ".venv/.aitc-release").exists():
            interpreter = os.getenv("AITC_PYTHON") or shutil.which("python3.11") or "python3"
            if not shutil.which(interpreter):
                raise ValueError("无法找到可用的 Python 3.11，请核对服务账户解释器")
        subprocess.run(["/bin/bash", "tools/update_env.sh", "--ensure"], check=True)
        if check(version) != writer:
            raise ValueError("环境准备期间写入者发生变化")
    elif action != "start":
        raise ValueError("未知部署操作")
    python = _installed_python(version)
    if action == "backfill":
        # 保持版本互斥至补训完成，配置仍由在用版本决定，不签发切换许可。
        os.nice(15)
        result = subprocess.run([python, "-I", "-B", "-u", "tools/experience_review.py", action],
                                env=dict(env, TZ="Asia/Shanghai"))
        sys.exit(result.returncode)
    subprocess.run([python, "-I", "-B", "tools/experience_review.py", action],
                   env=dict(env, AITC_CONFIG_ROOT=root), check=True)


def _lock_state(info):
    """读取本命名空间锁快照，不创建文件、不短暂占锁。"""
    try:
        with Path("/proc/locks").open() as locks:
            for row in locks:
                fields = row.split()
                if len(fields) < 6 or fields[1] != "FLOCK":
                    continue
                major, minor, inode = fields[5].split(":")
                if (os.makedev(int(major, 16), int(minor, 16)), int(inode)) == (info.st_dev, info.st_ino):
                    return "已观察到占锁"
    except (OSError, ValueError):
        return "占锁未知"
    return "当前可见范围未见占锁"


def diagnose(version):
    """受信的独立守卫只读核对。检查结果不能作为切换许可。"""
    root = version.parent
    print(f"EUID={os.geteuid()}，仅做只读诊断，禁止停旧。请按原服务身份复核属主、ACL、写入方与占锁状态。")
    denied = set()
    for ancestor in reversed(root.parents):
        meta = ancestor.lstat()
        if (not stat.S_ISDIR(meta.st_mode) or meta.st_uid not in (0, os.geteuid())
                or (meta.st_mode & 0o022 and not meta.st_mode & stat.S_ISVTX)):
            print("上级路径不可信，禁止向下探测", ancestor.name, describe(ancestor))
            return 1

    def show(path, kind="目录"):
        if any(parent in denied for parent in path.parents):
            return
        label = path.relative_to(root)
        try:
            info = path.lstat()
            attrs = f"UID={info.st_uid} GID={info.st_gid} 模式={stat.S_IMODE(info.st_mode):04o}"
            if kind == "锁" and stat.S_ISREG(info.st_mode):
                attrs += " " + _lock_state(info)
            print(label, attrs, kind, end=" ")
            if kind == "目录":
                check_node(path, writable=path != root)
                if path == root:
                    _inheritance(path)
            elif kind == "只读":
                check_node(path, directory=False, writable=False)
            else:
                check_existing(path, os.O_RDWR if path.name in (".lock", "events.jsonl") else os.O_WRONLY | os.O_APPEND)
            print("通过")
        except FileNotFoundError:
            print(label, "未创建")
        except (ValueError, OSError) as exc:
            denied.add(path)
            reason = str(exc) if isinstance(exc, ValueError) else (
                "无权限" if isinstance(exc, PermissionError) else f"未知，系统错误 {exc.errno}")
            print("拒绝", reason)

    shared = root / "shared"
    show(root)
    show(version)
    show(shared)
    if root in denied:
        return 1
    for name in ("tools", ".venv", ".venv/bin"):
        show(version / name)
    show(version / ".aitc-maintenance.lock", "锁")
    for name in (".aitc-upgrade", "config", "config/lib", "config_versions", "experience_pool",
                 "experience_history", "experience_versions", "experience_reviews", "daily_exports", "logs_data", "server_logs"):
        show(shared / name)
    for name in _INPUT_KINDS:
        show(shared / "logs_data" / name)
    for name in (".aitc-start.lock", "config_versions/.lock", "daily_exports/.export.lock"):
        show(shared / name, "锁")
    show(shared / "config_versions/events.jsonl", "追加")
    show(shared / "experience_history/events.jsonl", "追加")
    show(shared / ".aitc-upgrade/active.json", "只读")
    if denied:
        print("只核实上述冲突，勿改活动文件、锁或递归改权。禁止停旧。")
        return 1
    # 仅运行系统库中的守卫。既不加载环境，也不执行候选解释器。
    check(version, report=True)
    print("当前可见路径检查通过，未验证 Python 3.11 和完整预检，禁止停旧。")
    return 0



def main(action):
    os.umask(0o077)
    version = Path.cwd()
    try:
        if action == "inspect":
            sys.exit(diagnose(version))
        with contextlib.ExitStack() as stack:
            lock = version / ".aitc-maintenance.lock"
            retry = action == "preflight" and (version / ATTEMPT).exists()
            if retry:
                # 只打开已存在的锁。并发抢锁失败或身份不符不得撤销他人的许可。
                check_node(version.parent, writable=False)
                check_node(version, writable=False)
                stack.enter_context(locked(lock, create=False))
                revoke_local_attempt(version, version.parent / "shared")
            exporting = action in ("daily", "export")
            writer = check(version, report=not exporting)
            if os.geteuid() == 0 and not (exporting and (version / ".venv").exists()):
                # SUDO_UID 仅代表调用来源。它不能授予加载其他用户脚本或解释器的权限。
                import shutil
                base = os.getenv("AITC_PYTHON") or shutil.which("python3.11") or shutil.which("python3")
                if not base or not Path(base).is_absolute():
                    raise ValueError("root 需要可核实的绝对解释器路径")
                trusted_root(Path(base).parent)
                trusted_root(Path(base).resolve(strict=True))
                os.environ.update(AITC_PYTHON=base, PATH="/usr/sbin:/usr/bin:/sbin:/bin")
            if exporting:
                return _export(action, version, sys.argv[2:])
            if not retry:
                stack.enter_context(locked(lock))
            if writer != check(version):
                raise ValueError("服务身份发生变化")
            launch(action, version, writer=writer)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else "请检查锁、环境、目录权限及上方错误"
        try:
            online = inspect_writer(version.parent)
        except (OSError, ValueError):
            online = None
        if online and online[1] != version:
            advice = "部署未完成，请勿停止旧服务"
        else:
            advice = "请勿停旧或重复启动，请核查实际写入者与交接状态"
        sys.exit(f"操作未完成，{reason}。{advice}。")


if __name__ == "__main__":
    main(sys.argv[1])
