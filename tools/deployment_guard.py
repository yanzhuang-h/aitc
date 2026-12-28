"""部署和启动的首次写入屏障。只依赖系统 Python 标准库，不需要本版虚拟环境。"""
import contextlib
import fcntl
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


def inspect_writer(parent):
    """只读识别同一实例。看不见工作目录的疑似服务不能当作无进程。"""
    matches = []
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            args = (proc / "cmdline").read_bytes().split(b"\0")[1:]
            scripts = [Path(os.fsdecode(arg)) for arg in args if arg.rsplit(b"/", 1)[-1] == b"Server_AITC.py"]
            if not scripts:
                continue
            version = (proc / "cwd").readlink()
            if version.parent != parent:
                continue
            if not any((version / arg).resolve() == version / "Server_AITC.py" for arg in scripts):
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


def check_node(path, *, directory=True, optional=False, writable=True):
    try:
        info = path.lstat()
    except FileNotFoundError:
        if optional:
            return
        raise
    kind_ok = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not kind_ok:
        raise ValueError(f"{path.name} 类型异常，禁止链接")
    if info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError(f"请核实 {path.name} 归属和写入权限，UID={info.st_uid} 模式={stat.S_IMODE(info.st_mode):04o}")
    bits = (os.X_OK if directory else 0) | (os.W_OK if writable else os.R_OK)
    if not os.access(path, bits, effective_ids=True):
        raise ValueError(f"{path.name} 权限不足")


def describe(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "未建立"
    return f"UID={info.st_uid} 模式={stat.S_IMODE(info.st_mode):04o}"


def check(version, report=False):
    shared = version.parent / "shared"
    if report:
        print(f"操作者 EUID={os.geteuid()}，安装根 {describe(version.parent)}，版本 {describe(version)}，"
              f"shared {describe(shared)}", flush=True)
    writer = inspect_writer(version.parent)
    if report:
        status = f"{writer[1].name} PID={writer[0]} UID={writer[2]}" if writer else "未确认在用实例"
        print(f"服务进程核对：{status}。预检完成前禁止停旧。", flush=True)
    if writer and writer[2] != os.geteuid():
        raise ValueError("服务进程 UID 与部署账户不同")
    if version.resolve() != version:
        raise ValueError("版本路径含链接")
    check_node(version.parent, writable=not shared.exists())
    check_node(version)
    check_node(shared, optional=True)
    check_node(version / ".venv", optional=True)
    check_node(shared / ".aitc-upgrade", optional=True)
    for lock in (version / ".aitc-maintenance.lock", shared / ".aitc-start.lock"):
        check_node(lock, directory=False, optional=True)
    return writer


@contextlib.contextmanager
def locked(path):
    """不截断、不跟随链接，持锁再核实一次文件身份。"""
    check_node(path, directory=False, optional=True)
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        check_node(path, directory=False)
        if not os.path.samestat(os.fstat(fd), path.lstat()):
            raise ValueError("锁文件发生变化")
        yield
    finally:
        os.close(fd)


def launch(action, version):
    root = str(version.parent / "shared/config")
    if os.environ.get("AITC_CONFIG_ROOT") not in (None, "", root):
        raise ValueError("AITC_CONFIG_ROOT 与实例目录不一致")
    if action == "preflight":
        # P3: begin
        subprocess.run(["/bin/bash", "tools/update_env.sh", "--ensure"], check=True)
        check(version)
    elif action == "start":
        marker = version / ".venv/.aitc-release"
        if marker.is_symlink() or not marker.is_file() or marker.read_text().rstrip("\n") != str(version):
            raise ValueError("本版环境未准备完成")
    else:
        raise ValueError("未知部署操作")
    subprocess.run([".venv/bin/python", "-I", "-B", "tools/experience_review.py", action],
                   env=dict(os.environ, AITC_CONFIG_ROOT=root), check=True)


def main(action):
    os.umask(0o077)
    version = Path.cwd()
    try:
        writer = check(version, report=True)
        with locked(version / ".aitc-maintenance.lock"):
            if writer != check(version):
                raise ValueError("服务身份发生变化")
            launch(action, version)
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
