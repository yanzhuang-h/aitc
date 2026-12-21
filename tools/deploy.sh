#!/usr/bin/env bash
# 单 ZIP 维护入口。补训、取证和上线前复核均不启动服务。
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
umask 077
case "${1:-}" in
  prepare|collect|check|select) ;;
  *) echo "用法：bash tools/deploy.sh prepare|collect [--from-review 旧编号] 或 check|select 复核编号"; exit 2 ;;
esac
exec 9>.aitc-maintenance.lock
flock -n 9 || { echo "本版本已有维护任务，请查看进度"; exit 1; }
if [[ ! -x .venv/bin/python || ! -f .venv/.aitc-release ]]; then
  bash tools/update_env.sh --isolated
fi
[[ ! -L .venv && $(<.venv/.aitc-release) == "$(pwd -P)" ]] || { echo '版本环境不匹配'; exit 2; }
export TZ=Asia/Shanghai
exec nice -n 15 .venv/bin/python -I -B -u tools/experience_review.py "$@"
