"""一次性跨根迁移在检查、停写、最终同步及启动后复用的只读检查。

只读取系统与受管元数据。检查结果是观测，不能代替切换互斥锁，也不能授权按历史 PID 停进程。
"""

from __future__ import annotations

from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import stat
import subprocess
import time

from . import materials


_PROC = Path("/proc")
_TASKS = tuple(Path(p) for p in (
    "/etc/crontab", "/etc/anacrontab", "/etc/cron.d", "/var/spool/cron",
    "/etc/cron.hourly", "/etc/cron.daily", "/etc/cron.weekly", "/etc/cron.monthly",
    "/etc/systemd/system", "/run/systemd/system", "/run/systemd/transient",
    "/etc/systemd/user", "/etc/init.d", "/etc/rc.local", "/etc/supervisor",
    "/etc/supervisord.conf", "/etc/supervisord.d", "/etc/monit",
))
_TASK_NAMES = {"deploy.sh", "start.sh", "backfill.sh", "experience_review.py", "backfill_experience.py",
               "config_upgrade.py", "deployment_guard.py", "migrate_state.py", "export_experience.sh"}


def _read(path, limit=2**20):
    # 旧树可由其他用户写入。拒绝链接、FIFO 和超大记录，绝不从数据目录导入或执行。
    if path.resolve(strict=True) != path:
        raise ValueError("核验路径含链接")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as f:
        if Path(os.readlink(f"/proc/self/fd/{f.fileno()}")) != path:
            raise ValueError("核验路径已变更")
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise ValueError("核验记录不是普通文件")
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError("核验记录过大")
    return data


def _present(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    if path.resolve(strict=True) != path:
        raise ValueError("受管记录含链接")
    return True


def _pool(shared):
    current = shared / "experience_reviews/current"
    if not _present(current):
        return shared
    name = _read(current, 256).decode().strip()
    if not name or name in {".", ".."} or Path(name).name != name:
        raise ValueError("经验池选择越界")
    pool = current.parent / name / "candidate"
    if not _present(pool / "experience_versions/active_manifest.json"):
        raise ValueError("在用经验池缺少清单")
    return pool


def check_handoff(root: Path) -> None:
    """只在迁根交接点检查；1228.1 的部署预检和启动之间保留原包事务控制。"""
    shared = root / "shared"
    if not _present(shared):
        return
    if not shared.is_dir():
        raise ValueError("共享目录不是目录")
    state = shared / ".aitc-upgrade"
    pool = _pool(shared)
    for item in (shared / "config_versions/pending.json", state / "pending.json",
                 pool / "experience_versions/active_manifest.json.pending"):
        if _present(item):
            raise ValueError("配置或在用经验存在未完成事务")
    if not _present(state):
        return
    active, event, ready = (
        json.loads(_read(state / name, 16 << 20)) if _present(state / name) else None
        for name in ("active.json", "handover.json", "ready.json")
    )
    if (not isinstance(active, dict) or not isinstance(event, dict) or event.get("status") != "listening"
            or event.get("commit") != active or not active.get("directory") or not active.get("release")
            or active.get("experience_root") != str(pool) or active.get("service_uid") != 0
            or not active.get("pid") or not active.get("snapshot") or not active.get("at")):
        raise ValueError("上次配置交接缺少匹配的提交证据")
    if ready is not None and (not isinstance(ready, dict) or not ready.get("permit_id")
                              or ready["permit_id"] != event.get("permit_id") or not ready.get("sha256")):
        raise ValueError("存在其他尚未提交的升级预检")


def _visibility():
    proc = [r.split() for r in (_PROC / "mounts").read_text().splitlines() if r.split()[1:3] == ["/proc", "proc"]]
    if (len(proc) != 1 or len(proc[0]) < 4
            or any(s.startswith("hidepid") and s not in ("hidepid=0", "hidepid=off") for s in proc[0][3].split(","))):
        raise ValueError("/proc 可见性不足")
    for entry, pid in (("1", 1), ("self", os.getpid())):
        status = (_PROC / entry / "status").read_bytes().splitlines()
        fields = {r.partition(b":")[0]: r.partition(b":")[2].split() for r in status}
        if fields.get(b"Pid") != [str(pid).encode()] or fields.get(b"NSpid") != fields[b"Pid"]:
            raise ValueError("/proc PID 命名空间不一致")


def _check_tasks(roots):
    # 不执行任何任务或旧树脚本。没有守护器的隔离命名空间中，系统目录允许不存在。
    keys = [os.fsencode(p).lower() for p in roots] + [b"server_aitc", b"aitc-v3.", b"aitc-start", b"aitc.service"]

    def review(data):
        for line in data.lower().splitlines():
            if not line.lstrip().startswith(b"#") and any(k in line for k in keys):
                raise ValueError("发现关联的守护、自动拉起或定时任务")

    def visit(entry):
        try:
            mode = entry.lstat().st_mode
        except FileNotFoundError:
            return
        if stat.S_ISDIR(mode):
            for child in entry.iterdir():
                visit(child)
        elif stat.S_ISLNK(mode):
            target = entry.resolve(strict=True)
            if target != Path("/dev/null"):
                review(_read(target))
        else:
            review(_read(entry))

    for path in _TASKS:
        visit(path)
    if (_PROC / "1/comm").read_bytes().strip() == b"systemd":
        # 同时核对已加载的运行态定义，避免只看磁盘漏掉临时或未 reload 的自动启动项。
        result = subprocess.run(
            ["/usr/bin/systemctl", "--system", "--no-pager", "--no-ask-password", "show",
             "--property=Id,ExecStart,ExecStartPre,ExecStartPost,WorkingDirectory,Triggers",
             "*.service", "*.timer", "*.path", "*.socket"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=15, check=False, cwd="/", env={"PATH": "/usr/bin:/bin", "LANG": "C"})
        if result.returncode or b"Id=" not in result.stdout:
            raise ValueError("无法核实服务守护状态")
        review(result.stdout)


def _listeners(ports):
    ports_by_inode = {}
    for net in ("tcp", "tcp6"):
        with (_PROC / "net" / net).open() as table:
            if "local_address" not in table.readline():
                raise ValueError("无法核实 TCP 监听")
            for line in table:
                parts = line.split()
                if len(parts) < 10:
                    raise ValueError("TCP 状态不完整")
                port = int(parts[1].rsplit(":", 1)[-1], 16)
                if parts[3] == "0A" and port in ports:
                    inode = int(parts[9])
                    if not inode or port in ports_by_inode.values() or inode in ports_by_inode:
                        raise ValueError("端口存在重复或未知监听")
                    ports_by_inode[inode] = port
    return ports_by_inode


def _identity(proc):
    # /proc/PID/stat 的进程名可含空格、右括号，字段 22 是自系统启动以来的启动时间。
    row = (proc / "stat").read_bytes()
    fields = row.rpartition(b") ")[2].split()
    if len(fields) < 20 or row.split(maxsplit=1)[0] != proc.name.encode():
        raise ValueError("进程启动身份不完整")
    return int(fields[19]), fields[0], int(fields[6])


def _fds(proc, roots, server, sockets):
    held = set()
    for fd in (proc / "fd").iterdir():
        try:
            name = os.readlink(fd)
            if name.startswith("socket:[") and name.endswith("]"):
                held.add(int(name[8:-1]))
                continue
            path = Path(name.removesuffix(" (deleted)"))
            if not any(path.is_relative_to(root) for root in roots):
                continue
            text = (proc / "fdinfo" / fd.name).read_text()
            flags = [line for line in text.splitlines() if line.startswith("flags:")]
            if len(flags) != 1:
                raise ValueError("无法核实开放文件模式")
            if (int(flags[0].split(":", 1)[1], 8) & os.O_ACCMODE
                    or any(line.startswith("lock:") for line in text.splitlines())):
                if not server or not path.is_relative_to(server.parent):
                    raise ValueError("存在额外写入句柄")
        except FileNotFoundError:
            if not fd.is_symlink():
                continue
            raise
    # MAP_SHARED 即使关闭了原文件描述符，仍能借助内存映射修改受管文件。
    with (proc / "maps").open("rb") as mappings:
        for line in mappings:
            fields = line.rstrip(b"\n").split(None, 5)
            if len(fields) == 6 and fields[1][1:2] == b"w" and fields[1][3:4] == b"s":
                path = Path(os.fsdecode(fields[-1]).removesuffix(" (deleted)"))
                if (any(path.is_relative_to(root) for root in roots)
                        and (not server or not path.is_relative_to(server.parent))):
                    raise ValueError("存在额外共享映射写入者")
    return held.intersection(sockets)


def _entry(argv):
    args = iter(argv[1:])
    for arg in args:
        if arg in ("-X", "-W", "--check-hash-based-pycs"):
            next(args, None)
        elif arg in ("-m", "-c"):
            return None
        elif not arg.startswith("-"):
            return Path(arg)
    return None


def _runtime(proc, version, env, ports):
    shared = version.parent / "shared"
    pool = _pool(shared)
    environ = {}
    for line in (proc / "environ").read_bytes().split(b"\0"):
        name, sep, raw = line.partition(b"=")
        if name.startswith((b"AITC_", b"NACOS_", b"_AITC_")):
            key = name.decode()
            if not sep or key in environ:
                raise ValueError("运行环境变量冲突")
            environ[key] = os.fsdecode(raw)
    # 只比较覆盖项。程序启动后加载的 .env 不一定出现在 procfs。
    effective = {**env, **environ}
    if any(str(port) != effective.get(key, str(port)) for key, port in zip(("AITC_HTTP_PORT", "AITC_TCP_PORT"), ports)):
        raise ValueError("实际监听端口设置与本次核验不一致")
    paths = {
        "AITC_DATA_ROOT": shared, "AITC_EXPERIENCE_VERSIONS_DIR": pool / "experience_versions",
        "AITC_EXPERIENCE_MANIFEST": pool / "experience_versions/active_manifest.json",
        "AITC_EXPERIENCE_RUNTIME_TABLE": pool / "experience_pool/online_experience.json",
        "AITC_EXPERIENCE_POOL_STATE_DIR": pool / "experience_pool",
        "AITC_FLOW_ALLOCATOR_SHADOW_TABLE": pool / "experience_pool/online_experience.json",
    }
    if version.name in (materials.NEXT, *materials.REPAIRED):
        paths["AITC_CONFIG_ROOT"] = shared / "config"
    required = {"AITC_DATA_ROOT", "AITC_EXPERIENCE_VERSIONS_DIR"}
    if version.name in materials.REPAIRED:
        required.add("AITC_CONFIG_ROOT")
    if pool != shared:
        required.update(k for k in paths if "EXPERIENCE_" in k or k.endswith("SHADOW_TABLE"))
    for key, path in paths.items():
        if key in required or key in effective:
            raw = effective.get(key, "")
            if not raw or os.path.abspath(version / raw) != str(path) or (version / raw).resolve() != path:
                raise ValueError("运行配置根或在用经验路径不一致")
    for key, value in effective.items():
        if key in paths:
            continue
        if key == "AITC_PYTHON":
            if not Path(value).is_absolute() or Path(value).resolve(strict=True) != (proc / "exe").readlink():
                raise ValueError("部署解释器覆盖不一致")
        elif key.startswith(("AITC_", "NACOS_", "_AITC_")):
            if (key.endswith(("_ROOT", "_PATH", "_DIR", "_TABLE", "_MANIFEST", "_CROSS_INFO")) and key.startswith("AITC_")
                    or key not in env or env[key] != value):
                raise ValueError("发现未经核对的运行环境覆盖")
    return str(pool)


def _observe(proc, roots, online, env, ports, sockets):
    start, state, flags = _identity(proc)
    if state == b"Z" or flags & 0x00200000:  # PF_KTHREAD
        return None
    args = (proc / "cmdline").read_bytes().rstrip(b"\0")
    if not args:
        raise ValueError("可疑进程参数不可见")
    argv = [os.fsdecode(v) for v in args.split(b"\0")]
    script = _entry(argv)
    service = script and script.name == "Server_AITC.py"
    task = script and script.name in _TASK_NAMES
    cwd = (proc / "cwd").readlink()
    relevant = any(cwd.is_relative_to(r) for r in roots)
    if service or task:
        entry = cwd / script
        relevant = relevant or any(entry.is_relative_to(r) or entry.resolve().is_relative_to(r) for r in roots)
        if not relevant:
            for line in (proc / "environ").read_bytes().split(b"\0"):
                key, _, raw = line.partition(b"=")
                if key in (b"AITC_DATA_ROOT", b"AITC_CONFIG_ROOT", b"AITC_EXPERIENCE_POOL_STATE_DIR") and raw:
                    path = (cwd / os.fsdecode(raw)).resolve()
                    if any(path.is_relative_to(r) for r in roots):
                        raise ValueError("存在其他安装根指向受管路径")
    if relevant and task:
        raise ValueError("存在部署、补训或导出任务")
    if any(x in ("-m", "-c") for x in argv[1:3]) and any(
            word in value for word in ("Server_AITC", "tools.experience_review", "tools.backfill", "tools/start.sh")
            for value in argv[1:]) and (relevant or any(os.fsencode(r) in args for r in roots)):
        raise ValueError("存在其他启动或维护进程")
    own_service = bool(service and relevant)
    held = _fds(proc, roots, cwd if own_service else None, sockets)
    if not own_service:
        if held:
            raise ValueError("监听端口被其他进程占用")
        return None
    if (not online or cwd != online or start <= 0 or not cwd.is_absolute()
            or cwd.resolve(strict=True) != online or (cwd / script).resolve(strict=True) != cwd / "Server_AITC.py"):
        raise ValueError("发现其他根、其他版本或工作目录不符的服务")
    uid = [line.split()[1:] for line in (proc / "status").read_bytes().splitlines() if line.startswith(b"Uid:")]
    if uid != [[b"0"] * 4]:
        raise ValueError("服务运行账户不符合 root 部署要求")
    if held != set(sockets) or set(sockets.values()) != set(ports):
        raise ValueError("该服务未独占两个监听端口")
    if ((proc / "ns/net").readlink() != (_PROC / "self/ns/net").readlink()
            or (proc / "ns/mnt").readlink() != (_PROC / "self/ns/mnt").readlink()):
        raise ValueError("服务挂载或网络命名空间不一致")
    interpreter = cwd / ".venv/bin/python"
    if (os.path.abspath(cwd / argv[0]) != str(interpreter)
            or interpreter.resolve(strict=True) != (proc / "exe").readlink()
            or _read(cwd / ".venv/.aitc-release", 4096).decode().strip() != str(cwd)):
        raise ValueError("服务启动解释器或版本绑定不一致")
    if ((_PROC / "1/comm").read_bytes().strip() == b"systemd"
            and b".service" in (proc / "cgroup").read_bytes()):
        raise ValueError("检测到服务单元托管，无法排除自动拉起")
    pool = _runtime(proc, cwd, env, ports)
    if _identity(proc)[0] != start or (proc / "cwd").readlink() != cwd:
        raise ValueError("检查中服务进程发生变化")
    return dict(pid=int(proc.name), uid=0, start_time=start, cwd=str(cwd),
                http_port=ports[0], tcp_port=ports[1], experience_root=pool)


def _scan(roots, online, env, ports):
    sockets = _listeners(ports)
    if not online and sockets:
        raise ValueError("两个端口尚未释放，禁止切换")
    writer = None
    for proc in _PROC.iterdir():
        if not proc.name.isdecimal() or int(proc.name) == os.getpid():
            continue
        try:
            found = _observe(proc, roots, online, env, ports, sockets)
        except (FileNotFoundError, ProcessLookupError):
            try:
                proc.stat()
            except (FileNotFoundError, ProcessLookupError):
                continue
            raise ValueError("有进程不可核实，禁止假定停写") from None
        except PermissionError:
            raise ValueError("进程可见性不足，无法核实单一写入者") from None
        if found:
            if writer:
                raise ValueError("存在多个写入者")
            writer = found
    if online and not writer:
        raise ValueError("未找到应运行的唯一原实例")
    if _listeners(ports) != sockets:
        raise ValueError("检查中监听发生变化")
    return writer


def inspect_instance(old: Path, new: Path, *, online: Path | None, expected_env: dict[str, str],
                     http_port: int = 8088, tcp_port: int = 65432) -> dict | None:
    """两根为绝对安装路径。online 为预期版本目录，None 表示必须两边均无实例。"""
    roots = (old, new)
    ports = http_port, tcp_port
    if (not all(root.is_absolute() and root != Path("/") for root in roots)
            or old.is_relative_to(new) or new.is_relative_to(old)
            or (online is not None and online.parent not in roots)
            or len(set(ports)) != 2 or not all(type(p) is int and 0 < p < 65536 for p in ports)):
        raise ValueError("两根、版本或端口范围无效")
    _visibility()
    _check_tasks(roots)
    before = _scan(roots, online, expected_env, ports)
    if before != _scan(roots, online, expected_env, ports):
        raise ValueError("跨根实例身份在核验期间变化")
    return before


def probe_http(port, timeout=12):
    """按需单次采样，不读取接口配置，不跟随重定向，不重试。"""
    elapsed = {}
    conn = HTTPConnection("127.0.0.1", port, timeout=timeout)
    conn.auto_open = False
    step = "connect"
    started = time.monotonic()

    def mark():
        nonlocal started
        now = time.monotonic()
        elapsed[step] = round(now - started, 3)
        started = now

    try:
        conn.connect()
        mark()
        step = "request"
        conn.request("GET", "/health", headers={"Connection": "close"})
        mark()
        step = "headers"
        with conn.getresponse() as response:
            mark()
            step = "body"
            size = response.length
            received = len(response.read(4097))
            bounded = received <= 4096 and size in (None, received)
            mark()
            return dict(outcome="http_200" if response.status == 200 and bounded else "check_response",
                        status=response.status, seconds=elapsed)
    except (OSError, HTTPException) as exc:
        mark()
        return dict(outcome="timeout" if isinstance(exc, TimeoutError) else "failed",
                    error=type(exc).__name__, at=step, seconds=elapsed)
    finally:
        conn.close()


def wait_exit(writer, timeout=20):
    """仅观察已交接的进程身份，不发信号。退出后还需独立核实无写入者。"""
    pid, start = writer["pid"], writer["start_time"]
    materials.require(type(pid) is int and pid > 0 and type(start) is int and start > 0, "进程身份无效")
    began = time.monotonic()
    while True:
        try:
            original = _identity(_PROC / str(pid))[0] == start
        except FileNotFoundError:
            outcome = "exited"
            break
        if not original:
            outcome = "pid_reused"
            break
        remaining = timeout - (time.monotonic() - began)
        if remaining <= 0:
            outcome = "still_present"
            break
        time.sleep(min(0.25, remaining))
    return dict(outcome=outcome, seconds=round(time.monotonic() - began, 3))
