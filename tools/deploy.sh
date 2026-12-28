#!/usr/bin/env bash
set -euo pipefail
[[ $# == 0 ]] || { echo "用法：bash tools/deploy.sh"; exit 2; }
trap 'echo "入口检查未通过，禁止停旧，请核实服务身份和交接状态" >&2' ERR
unset CDPATH
cd -P -- "$(/usr/bin/dirname -- "${BASH_SOURCE[0]}")/.."
# root 在加载随包代码之前检查来源，不能通过可修改的版本自行授权。
if (( EUID == 0 )); then
  # 混合归属的旧布局先指出共享根风险，拒绝加载未经独立信任的解释器和随包模块。
  # 候选目录已有预检因子时先验证安装路径，再由受信守卫持锁注销本版旧因子。
  if [[ ! -e .aitc-deploy-attempt && -d ../shared && ! -L ../shared ]] && (( 8#$(/usr/bin/stat -c %a ../shared) & 022 )); then
    echo "EUID=0，安装根 $(/usr/bin/stat -c '%u:%g %a' ..)，版本 $(/usr/bin/stat -c '%u:%g %a' .)，shared $(/usr/bin/stat -c '%u:%g %a' ../shared) 组或其他用户可写。禁止停旧，请核实实际写入者与交接状态" >&2
    exit 1
  fi
  parent=$PWD
  while [[ $parent != / ]]; do
    parent=${parent%/*}
    [[ -n $parent ]] || break
    if [[ ! -O $parent ]] || { [[ ! -k $parent ]] && (( 8#$(/usr/bin/stat -c %a -- "$parent") & 022 )); }; then
      echo "EUID=0，安装路径可被其他账户更换，禁止加载，禁止停旧，请核实受信来源" >&2
      exit 1
    fi
  done
  for path in "$PWD" tools "tools/${0##*/}" tools/deployment_guard.py; do
    if [[ -L $path || ! -O $path ]] || (( 8#$(/usr/bin/stat -c %a -- "$path") & 022 )); then
      echo "EUID=0，版本来源不可信，禁止停旧，请核实安装路径与归属" >&2
      exit 1
    fi
  done
fi
exec /usr/bin/python3 -I -B -S tools/deployment_guard.py preflight
