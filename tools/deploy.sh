#!/usr/bin/env bash
set -euo pipefail
[[ $# == 0 ]] || { echo "用法：bash tools/deploy.sh"; exit 2; }
cd "$(dirname "${BASH_SOURCE[0]}")/.."
umask 077
# 只准备版本环境，补训和启停由独立命令完成。
exec 9>.aitc-maintenance.lock
flock -n 9 || { echo "本版本补训或部署尚未结束，请先等它完成"; exit 1; }
bash tools/update_env.sh --ensure
exec .venv/bin/python -I -B tools/experience_review.py preflight
