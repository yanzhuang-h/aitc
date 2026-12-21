#!/usr/bin/env bash
set -euo pipefail
[[ $# == 0 ]] || { echo "用法：bash tools/start.sh"; exit 2; }
cd "$(dirname "${BASH_SOURCE[0]}")/.."
umask 077
# 由运维停旧后运行，不查杀其他进程。
exec 9>.aitc-maintenance.lock
flock -n 9 || { echo "本版本补训或部署尚未结束，请勿启动"; exit 1; }
[[ -f .venv/.aitc-release && ! -L .venv && $(<.venv/.aitc-release) == "$(pwd -P)" ]] || { echo "请先执行 bash tools/deploy.sh"; exit 1; }
exec .venv/bin/python -I -B tools/experience_review.py start
