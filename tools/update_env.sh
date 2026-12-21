#!/bin/bash
# 在解压后的版本目录中安装离线依赖。无参数沿用运维指定的环境，
# --isolated 仅创建或复用本版本的 .venv，不操作服务。
set -euo pipefail

PYTHON="${AITC_PYTHON:-python3}"
python_flags=()
if [[ $# == 1 && $1 == --ensure ]]; then
  cd "$(dirname "${BASH_SOURCE[0]}")/.."
  if [[ ! -L .venv && -x .venv/bin/python && -f .venv/.aitc-release && $(<.venv/.aitc-release) == "$(pwd -P)" ]]; then
    echo "复用已验证的本版环境"
    exit 0
  fi
  set -- --isolated
fi
if [[ $# == 1 && $1 == --isolated ]]; then
  python_flags=(-I)
  if [[ -z ${AITC_PYTHON:-} ]] && command -v python3.11 >/dev/null; then
    PYTHON=python3.11
  fi
  if [[ $PYTHON == */* && $PYTHON != /* ]]; then
    PYTHON="$PWD/$PYTHON"
  fi
  # 同时隔离 venv 引导 pip 和后续安装，避免继承用户/全局配置和外部安装位置。
  unset "${!PIP_@}" PYTHONHOME PYTHONPATH PYTHONUSERBASE VIRTUAL_ENV
  export PIP_CONFIG_FILE=/dev/null
elif [[ $# != 0 ]]; then
  echo "用法: bash tools/update_env.sh [--isolated|--ensure]" >&2
  exit 2
fi

PKG_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "$PKG_DIR"

echo "== 1/3 检查运行环境 =="
"$PYTHON" "${python_flags[@]}" -V
"$PYTHON" "${python_flags[@]}" - "$@" <<'PY'
import re
import sys
from pathlib import Path

if sys.version_info[:2] != (3, 11):
    raise SystemExit("需要 Python 3.11，当前 %s" % sys.version.split()[0])

wheels = Path("offline_wheels")
requirements = wheels / "requirements.txt"
if not requirements.is_file():
    raise SystemExit("[失败] 当前目录缺少 offline_wheels/requirements.txt")
if "--isolated" in sys.argv:
    if wheels.is_symlink() or any(p.is_symlink() for p in wheels.iterdir()):
        raise SystemExit("[失败] offline_wheels 不得使用符号链接")
    from importlib.metadata import distributions

    paths = [str(p) for p in wheels.glob("*.whl")]
    if not paths:
        raise SystemExit("[失败] offline_wheels 中没有 wheel")
    # --no-index 仍允许清单或 wheel 声明的 URL，以及额外的 --find-links。
    for dist in distributions(path=paths):
        if any("@" in spec for spec in dist.requires or ()):
            raise SystemExit(f"[失败] {dist.name} 含直接引用，无法保证离线安装")
    for n, line in enumerate(requirements.read_text(encoding="utf-8").splitlines(), 1):
        spec = line.partition("#")[0].strip()
        if spec and (spec.endswith(".whl") or not re.fullmatch(r"\w[\w.,+!<=>~*\[\]\s-]*", spec)
                     or re.search(r"\s-", spec)):
            raise SystemExit(f"[失败] 离线依赖清单第 {n} 行仅允许包名和版本约束")
PY

echo "== 2/3 安装离线依赖 =="
install=(install --no-index --find-links offline_wheels -r offline_wheels/requirements.txt)
if [[ ${1:-} == --isolated ]]; then
  # 不接管已有的开发环境或其他版本的共享环境，允许本版本失败后原地重试。
  pending=.venv/.aitc-installing
  marker=.venv/.aitc-release
  if [[ ! -e .venv && ! -L .venv ]]; then
    mkdir .venv
    printf '%s\n' "$PKG_DIR" > "$pending"
  elif [[ ! -L .venv && -f $marker && $(<"$marker") == "$PKG_DIR" ]]; then
    mv "$marker" "$pending"
  elif [[ -L .venv || ! -f $pending || $(<"$pending") != "$PKG_DIR" ]]; then
    echo "[失败] 已有 .venv 不属于此版本，已保留原环境" >&2
    exit 1
  fi
  "$PYTHON" -I -m venv .venv
  PYTHON="$PKG_DIR/.venv/bin/python"
  "$PYTHON" -I -m pip --isolated --require-virtualenv --disable-pip-version-check --no-cache-dir \
    "${install[@]}" --only-binary=:all:
elif ! "$PYTHON" -m pip "${install[@]}"; then
  echo "  [重试] 使用 --break-system-packages"
  "$PYTHON" -m pip "${install[@]}" --break-system-packages
fi
"$PYTHON" "${python_flags[@]}" -m pip check

echo "== 3/3 验证导入 =="
"$PYTHON" "${python_flags[@]}" - <<'PY'
import apscheduler
import chinese_calendar
from mcp.server.mcpserver import MCPServer
import numpy
import pydantic

print("依赖导入正常")
PY

if [[ ${1:-} == --isolated ]]; then
  mv "$pending" "$marker"
  echo "版本独立环境已验证: $PYTHON"
else
  echo "环境更新完成。服务启停请由运维按原流程执行。"
fi
