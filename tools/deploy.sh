#!/usr/bin/env bash
set -euo pipefail
[[ $# == 0 ]] || { echo "用法：bash tools/deploy.sh"; exit 2; }
trap 'echo "入口检查未通过，禁止停旧，请核实服务身份和交接状态" >&2' ERR
cd -P -- "$(/usr/bin/dirname -- "${BASH_SOURCE[0]}")/.."
# root 在加载随包代码之前检查来源，不能通过可修改的版本自行授权。
if (( EUID == 0 )); then
  for path in "$PWD" tools "tools/${0##*/}" tools/deployment_guard.py; do
    if [[ -L $path || ! -O $path ]] || (( 8#$(/usr/bin/stat -c %a -- "$path") & 022 )); then
      echo "EUID=0，版本来源不可信，禁止停旧，请核实安装路径与归属" >&2
      exit 1
    fi
  done
fi
exec /usr/bin/python3 -I -B -S tools/deployment_guard.py preflight
