#!/usr/bin/env bash
set -euo pipefail
[[ $# == 0 ]] || { echo "用法：bash tools/backfill.sh"; exit 2; }
cd "$(dirname "${BASH_SOURCE[0]}")/.."
umask 077
# 独立运行。可在旧服务在线期间按需补训，不切换运行表。
exec 9>.aitc-maintenance.lock
flock -n 9 || { echo "本版本已有操作在进行"; exit 1; }
bash tools/update_env.sh --ensure
export TZ=Asia/Shanghai
exec nice -n 15 .venv/bin/python -I -B -u tools/experience_review.py backfill
