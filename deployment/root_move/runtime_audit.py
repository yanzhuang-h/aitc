"""只读比对 05D 格式的专用 Python 与 helper 交付树。从树外的可信副本运行。"""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys

if __package__:
    from . import materials as m
else:
    if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):
        raise SystemExit("需用独立可信解释器 -I -B -S")
    if os.geteuid() != 0 or os.getegid() != 0 or len(sys.argv) != 3:
        raise SystemExit("请用 root 指定交付树和独立核准摘要")
    target_root = Path(sys.argv[1]).resolve()
    if any(Path(src).resolve().is_relative_to(target_root) for src in (sys.executable, __file__)):
        raise SystemExit("请从交付树外的可信解释器和工具副本运行检查")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from root_move import materials as m


def audit(root, pin):
    m.require(re.fullmatch("[a-f0-9]{64}", pin), "缺少独立核准的交付树摘要")
    m.trusted(root)
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        target = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), line.split()[4]))
        m.require(target == root or not target.is_relative_to(root), "交付树内存在独立挂载")
    device = root.stat().st_dev
    python = root / "runtime/python"
    stdlib = python / "lib/python3.11"
    entries = []
    caches = 0

    def visit(path):
        nonlocal caches
        info = path.lstat()
        rel = path.relative_to(root)
        mode = info.st_mode
        folder = stat.S_ISDIR(mode)
        m.require(info.st_dev == device and (info.st_uid, info.st_gid) == (os.geteuid(), os.getegid()),
                  f"原件属主或分区异常 {str(rel)!r}")
        if stat.S_ISLNK(mode):
            link = os.readlink(path)
            m.require("__pycache__" not in rel.parts and not os.path.isabs(link)
                      and path.resolve(strict=True).is_relative_to(python), f"交付链接异常 {str(rel)!r}")
            value = link
        else:
            m._node(path, folder)
            if "__pycache__" in rel.parts:
                m.require(path.is_relative_to(stdlib) and rel.parts.count("__pycache__") == 1
                          and stat.S_IMODE(mode) == (0o700 if folder else 0o600)
                          and (path.name if folder else path.parent.name) == "__pycache__",
                          f"未核准缓存位置或权限 {str(rel)!r}")
                if not folder:
                    match = re.fullmatch(r"(.+)\.cpython-311(?:\.opt-[12])?\.pyc", path.name)
                    m.require(match and 0 < info.st_size <= 32 << 20, f"缓存文件异常 {str(rel)!r}")
                    m._node(path.parent.parent / (match[1] + ".py"), False)
                caches += 1
            else:
                value = "-" if folder else m.digest(path)
        if "__pycache__" not in rel.parts:
            entries.append([str(rel), mode, value])
        if folder:
            for child in path.iterdir():
                visit(child)

    for name in ("helper", "runtime"):
        m.trusted(root / name)
        visit(root / name)
    actual = hashlib.sha256(json.dumps(sorted(entries)).encode()).hexdigest()
    m.require(actual == pin, "交付树原件变化，不能归因于缓存，保留现场待核")
    # 符合路径及权限的缓存也不能授权运行。原位保留，交付方另行核准干净副本。
    return dict(state="cache_only" if caches else "clean", cache_entries=caches, may_stop=False)


if __name__ == "__main__":
    try:
        result = audit(Path(sys.argv[1]), sys.argv[2])
        print(json.dumps(result))
        sys.exit(int(bool(result["cache_entries"])))
    except (OSError, ValueError, RuntimeError) as exc:
        sys.exit(str(exc))
