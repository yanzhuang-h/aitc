#!/usr/bin/env bash
set -euo pipefail
[[ $# == 0 ]] || { echo "用法：bash tools/export_experience.sh"; exit 2; }
unset CDPATH BASH_ENV
umask 077
cd -P -- "$(/usr/bin/dirname -- "${BASH_SOURCE[0]}")/.."
# 系统解释器接手前，先核实入口、守卫和 root 所经路径。
if (( EUID == 0 )); then
  parent=$PWD
  while [[ $parent != / ]]; do
    parent=${parent%/*}
    [[ -n $parent ]] || break
    if [[ ! -O $parent ]] || { [[ ! -k $parent ]] && (( 8#$(/usr/bin/stat -c %a -- "$parent") & 022 )); }; then
      echo "安装路径可被其他账户更换，禁止加载，禁止停旧" >&2
      exit 1
    fi
  done
fi
for path in "$PWD" tools "tools/${0##*/}" tools/deployment_guard.py; do
  if [[ -L $path || ! -O $path ]] || (( 8#$(/usr/bin/stat -c %a -- "$path") & 022 )); then
    echo "版本来源不可信，禁止加载，禁止停旧" >&2
    exit 1
  fi
done
exec /usr/bin/python3 -I -B -S tools/deployment_guard.py export
