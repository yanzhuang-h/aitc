"""GitHub 与测试机统一的源码编译检查。仅在仓库根目录执行。"""
import compileall
from pathlib import Path
import sys

REQUIRED = ("app", "datahub", "control", "agents", "models", "safety", "runtime", "infra")
MIGRATING = ("core", "agent", "qwen", "model", "contracts", "evaluation", "deployment")


def compile_sources(root):
    ok = True
    for name in REQUIRED + MIGRATING:
        path = root / name
        if name in MIGRATING and not path.exists() and not path.is_symlink():
            continue
        if path.is_symlink() or not path.is_dir():
            print(f"无效的编译目录: {name}", file=sys.stderr)
            ok = False
        elif not compileall.compile_dir(str(path), quiet=1):
            ok = False
    return ok


if __name__ == "__main__":
    raise SystemExit(0 if compile_sources(Path.cwd()) else 1)
