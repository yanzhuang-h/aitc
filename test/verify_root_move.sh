#!/usr/bin/env bash
# 仅供受托开发机在 verify_control 同 SHA 核验后手动发起。禁止在现场运行。
# 参数依次为模式、测试机无特权账号、独立 Python 3.11 目录、经核定的离线 wheel 目录。
set -euo pipefail
# 四参数为 1228.1 历史对照。五参数只接受受保护的双原件目录。编译候选须六参数，目录内另需同次离线解析的 wheels.sha256。
[[ $# == 4 || $# == 5 || $# == 6 ]] || { echo 'usage: verify_root_move.sh clean|full|direct|blocked|retry|recovery LAB_USER PYTHON_DIR WHEEL_DIR [PAIR_DIR | BUILD_TAR SHA256]' >&2; exit 2; }
case "$1" in full|direct|clean|blocked|retry|recovery) ;; *) exit 2 ;; esac
[[ $1 != direct || $# != 4 ]] || { echo "direct 仅接受双原件或隔离编译候选" >&2; exit 2; }
[[ $2 =~ ^[a-z_][a-z0-9_-]*$ ]]
for path in "$3" "$4"; do
  [[ $path =~ ^/(srv|opt)/[a-zA-Z0-9._/-]+$ && $path != *..* && $path != /srv/shared* ]]
done
fix=95a80f2437fff12f38555bb973714644193ff20d
if [[ $# == 5 ]]; then
  [[ $5 =~ ^/srv/aitc-test/dev/release-pair\.[a-zA-Z0-9]{8}$ ]]
elif [[ $# == 6 ]]; then
  [[ $5 =~ ^/srv/aitc-test/dev/permission-build\.[a-zA-Z0-9]{8}/build\.tar$ && $6 =~ ^[a-f0-9]{64}$ ]]
fi
if [[ $# != 4 ]]; then
  [[ $(git ls-remote origin refs/heads/fix/1228-root-only | cut -f1) == "$fix" ]]
fi
sha=$(git rev-parse HEAD)
branch=$(git symbolic-ref --short HEAD)
url=$(git remote get-url aitc-test)
[[ $branch != main && -z $(git status --porcelain) && $sha =~ ^[0-9a-f]{40}$ ]]
[[ $url =~ ^ssh://([a-zA-Z0-9][a-zA-Z0-9.-]*)(/srv/[a-zA-Z0-9._/-]+\.git)$ ]]
host=${BASH_REMATCH[1]}
repo=${BASH_REMATCH[2]}
[[ $repo != *..* ]]
verify_refs() {
  [[ $sha == "$(git ls-remote origin "refs/heads/$branch" | cut -f1)" ]]
  [[ $sha == "$(git ls-remote aitc-test "refs/aitc/verify/$sha" | cut -f1)" ]]
}
verify_refs
ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes -o ServerAliveInterval=30 "$host" \
    "bash -se -- $sha $repo $1 $2 $3 $4 $fix ${5:--} ${6:--}" <<'REMOTE'
set -euo pipefail
sha=$1 repo=$2 mode=$3 account=$4 runtime=$5 wheel=$6
uid=$(id -u "$account")
gid=$(id -g "$account")
[[ $uid -gt 0 && $gid -gt 0 && $sha =~ ^[0-9a-f]{40}$ ]]
g() { git --git-dir="$repo" "$@"; }
[[ $(g rev-parse --verify "refs/aitc/verify/$sha") == "$sha" ]]
for path in "$runtime" "$wheel"; do
  [[ $(realpath -e "$path") == "$path" && -d $path && $path != /srv/shared* ]]
done
[[ -x "$runtime/bin/python3.11" && $wheel != "$runtime" && -z $(find "$wheel" -mindepth 1 -maxdepth 1 -type l -print -quit) ]]
if g ls-tree -r "$sha" -- deployment/root_move test/root_move_rehearsal.py |
    grep -Ev '^100(644|755) blob [a-f0-9]+[[:space:]]+(deployment/root_move/[a-z_0-9]+\.py|test/root_move_rehearsal\.py)$' >/dev/null; then
  echo '迁根工具清单出现未受审核的文件类型' >&2; exit 2
fi
# 只取历史受信提交的源码交付子集。独立去掉压缩材料、测试和未授权的评测输入。
old=38ae026599f8bd91b5d458287850893705fc4ee3
next=88449a9746c1bd576bece1da62aa377cc2571fe4
g merge-base --is-ancestor "$old" "$next"
g merge-base --is-ancestor "$next" "$sha"
fix=$7 compiled=$8 digest=$9
target=$next label=AITC-V3.0.1228.1
if [[ $compiled != - ]]; then
  target=$fix label=AITC-V3.0.9999.71
  [[ $(g rev-parse --verify "refs/aitc/verify/$fix") == "$fix" && $(g rev-parse "$fix^") == "$next" ]]
fi
if [[ $compiled != - && $digest == - ]]; then
  label=AITC-V3.0.1229.0
  dir=$compiled
  [[ $(realpath -e "$dir") == "$dir" && $(stat -c %u:%g:%a "$dir") == 0:0:700 ]]
  for p in "$dir/AITC-V3.0.1221.0.zip" "$dir/$label.zip"; do
    [[ -f $p && ! -L $p && $(stat -c %u:%g:%a:%h "$p") == 0:0:600:1 ]]
  done
  # 上传件的实际摘要交给经审核的 helper 比对固定值，摘要不从上传区配置。
  digest=$(sha256sum "$dir/$label.zip" | cut -d" " -f1)
elif [[ $compiled != - ]]; then
  dir=$(dirname "$compiled")
  [[ $(realpath -e "$dir") == "$dir" && $(stat -c %u:%g:%a "$dir") == 0:0:700 ]]
  for p in "$compiled" "$dir/wheels.sha256"; do
    [[ -f $p && ! -L $p && $(stat -c %u:%g:%a:%h "$p") == 0:0:600:1 ]]
  done
  [[ $(sha256sum "$compiled" | cut -d" " -f1) == "$digest" ]]
  sha256sum "$compiled" "$dir/wheels.sha256"
fi
echo "mode=$mode helper=$sha legacy=$old upgrade=$target expected_target=$label"
version() {
  local ref=$1 folder=$2 item
  local files=(Server_AITC.py Flow_predict.py Queue_predict.py Lambdas.py phase_check.py
    intersection_result_config.json app control datahub infra/__init__.py infra/logging.py infra/send_evidence.py
    offline_tools/__init__.py offline_tools/offline_trainer legacy lib runtime safety time_schedule
    agents models web requirements.txt tools/update_env.sh tools/check_online_learning.py
    tools/deploy.sh tools/start.sh tools/experience_review.py tools/export_experience.sh
    tools/backfill.sh tools/backfill_experience.py)
  for item in contracts core agent deployment evaluation/__init__.py evaluation/core \
              tools/{__init__.py,config_upgrade.py,daily_sources.py,daily_export.py,daily_logs.py,deployment_guard.py,export_daily.sh}; do
    if g cat-file -e "$ref:$item" 2>/dev/null; then files+=("$item"); fi
  done
  if g ls-tree -r --name-only "$ref" -- "${files[@]}" |
      grep -Ev '^time_schedule/schedule_json\.zip$' |
      grep -Ei '(^|/)\.env[^/]*$|blind|holdout|\.(bin|safetensors|gguf|ckpt|pem|key|whl|zip|tar|gz)$' >/dev/null; then
    echo 'Unexpected material type' >&2; exit 2
  fi
  files+=(':(exclude)time_schedule/schedule_json.zip' ':(exclude,glob)**/tests/**')
  g archive --format=tar --prefix="$folder/" "$ref" -- "${files[@]}"
}
inputs() {
  if [[ $label == AITC-V3.0.1229.0 ]]; then
    tar -cf - -C "$dir" AITC-V3.0.1221.0.zip "$label.zip"
  else
    version "$old" AITC-V3.0.1221.0
    if [[ $compiled == - ]]; then
      version "$target" "$label"
    else
      tar -cf - -C "$dir" build.tar wheels.sha256
    fi
  fi
  if [[ $mode == full || ( $mode == retry && $digest == - ) ]]; then version "$sha" development; fi
  g archive --format=tar --prefix=fixture/ "$next" -- test/test_daily_{export,sources,logs}.py
  g archive --format=tar "$sha" -- deployment/root_move test/root_move_rehearsal.py
}
# 应用只在映射 root 下运行。必须同时具备临时服务、私网、独立 PID 和临时根，缺一则失败。
inputs | systemd-run --quiet --wait --pipe --collect --uid="$account" \
  -p PrivateNetwork=yes -p ProtectSystem=strict -p ProtectHome=yes -p NoNewPrivileges=yes \
  -p TemporaryFileSystem=/tmp:mode=1777,size=128M -p TemporaryFileSystem=/srv:ro -p TemporaryFileSystem=/opt:ro \
  -p BindReadOnlyPaths="$runtime:/opt/base-runtime $wheel:/opt/wheels" \
  -p MemoryMax=10G -p CPUQuota=175% -p Nice=12 -p RuntimeMaxSec=2300 \
  /usr/bin/env -i LANG=C.UTF-8 HOME=/tmp PATH=/usr/sbin:/usr/bin:/sbin:/bin \
  /usr/bin/unshare -Urmpfn --mount-proc /bin/bash -ec '
set -euo pipefail
umask 077
uid=$1 gid=$2 mode=$3 sha=$4 digest=$5 old=$6 label=$7 target=$8
[[ $BASHPID == 1 && $EUID == 0 && $(xargs </proc/self/uid_map) == "0 $uid 1" ]]
[[ $(xargs </proc/self/gid_map) == "0 $gid 1" && ! -e /srv/shared ]]
[[ $(findmnt -n -o FSTYPE --mountpoint /tmp) == tmpfs ]]
cd /tmp
mkdir box
mount -t tmpfs -o size=16G,nodev,nosuid,mode=0755 tmpfs box
cd box
[[ $(stat -c %u .) == 0 && $(findmnt -n -o FSTYPE --mountpoint "$PWD") == tmpfs ]]
mkdir -m0755 proc usr dev etc tmp srv var var/tmp run home opt root dev/shm
chmod 1777 tmp var/tmp
mkdir -m0700 srv/aitc srv/aitc/material srv/aitc/helper opt/wheels
mkdir -p etc/cron.d etc/systemd/system var/spool/cron/crontabs
mount --bind /proc proc
for path in usr bin lib lib64 sbin opt/wheels; do
  if [[ -L /$path ]]; then
    ln -s "usr/$path" "$path"
  else
    mkdir -p "$path"
    mount --bind "/$path" "$path"
    [[ ,$(findmnt -n -o OPTIONS --mountpoint "$PWD/$path"), == *,ro,* ]]
  fi
done
for path in null zero random urandom; do
  touch "dev/$path"
  mount --bind "/dev/$path" "dev/$path"
done
ln -s /proc/self/fd dev/fd
ln -s /proc/mounts etc/mtab
ln -s /usr/share/zoneinfo/Asia/Shanghai etc/localtime
echo "root:x:0:0:root:/root:/bin/bash" >etc/passwd
echo "root:x:0:" >etc/group
echo "127.0.0.1 localhost" >etc/hosts
printf "%s\n" "hosts: files" "passwd: files" "group: files" >etc/nsswitch.conf
if [[ -r /etc/ld.so.cache ]]; then cp /etc/ld.so.cache etc/ld.so.cache; fi
cp -R --no-preserve=ownership /opt/base-runtime opt/python
[[ -x opt/python/bin/python3.11 && $(stat -c %u opt/python/bin/python3.11) == 0 ]]
tar -xif - --no-same-owner --no-same-permissions -C srv/aitc/material
if [[ $label == AITC-V3.0.1229.0 ]]; then
  mkdir -m0700 root/originals
  mv srv/aitc/material/{AITC-V3.0.1221.0.zip,"$label.zip"} root/originals/
  [[ $(sha256sum "root/originals/$label.zip" | cut -d" " -f1) == "$digest" ]]
elif [[ $digest != - ]]; then
  mv srv/aitc/material/{build.tar,wheels.sha256} root/
  [[ $(sha256sum root/build.tar | cut -d" " -f1) == "$digest" ]]
  dest=srv/aitc/material/$label
  mkdir "$dest"
  tar -xf root/build.tar --no-same-owner --no-same-permissions -C "$dest"
fi
[[ -z $(find srv/aitc/material -type l -print -quit) ]]
mv srv/aitc/material/deployment/root_move srv/aitc/helper/
mv srv/aitc/material/test/root_move_rehearsal.py root/
mv srv/aitc/material/fixture root/
if [[ $mode == full || ( $mode == retry && $digest == - ) ]]; then mv srv/aitc/material/development root/; fi
touch root/fixture/test/__init__.py
rmdir srv/aitc/material/{deployment,test}
exec /usr/sbin/chroot "$PWD" /usr/bin/env -i HOME=/root PATH=/opt/python/bin:/usr/sbin:/usr/bin:/sbin:/bin \
  TZ=Asia/Shanghai LANG=C.UTF-8 /opt/python/bin/python3.11 -I -B -S -u /root/root_move_rehearsal.py "$uid" "$mode" "$old" "$label" "$target" "$digest" "$sha"
' verify "$uid" "$gid" "$mode" "$sha" "$digest" "$old" "$label" "$target"
[[ $(g rev-parse --verify "refs/aitc/verify/$sha") == "$sha" ]]
REMOTE
verify_refs
