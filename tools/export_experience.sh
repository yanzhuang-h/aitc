#!/usr/bin/env bash
set -euo pipefail
[[ $# == 0 ]] || { echo "用法：bash tools/export_experience.sh"; exit 2; }
cd "$(dirname "${BASH_SOURCE[0]}")/.."
umask 077
# 只导出在用经验，不安装依赖，也不触发补训。
python="${AITC_PYTHON:-python3.11}"
if [[ -x .venv/bin/python ]]; then python=.venv/bin/python; fi
exec "$python" -I -B tools/experience_review.py export
