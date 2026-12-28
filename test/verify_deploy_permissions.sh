#!/usr/bin/env bash
# 仅在受托开发机通过 verify_control 同 SHA 核验后运行。私有 tmpfs 随单元销毁。
set -euo pipefail
sha=$(git rev-parse HEAD)
branch=$(git symbolic-ref --short HEAD)
[[ $branch != main && -z $(git status --porcelain) ]]
[[ $(git remote get-url aitc-test) == ssh://aitc-test-50009/srv/aitc-test/origin.git ]]
[[ $sha == "$(git ls-remote origin "refs/heads/$branch" | cut -f1)" ]]
ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes aitc-test-50009 "bash -se -- $sha" <<'REMOTE'
set -euo pipefail
sha=$1
repo=/srv/aitc-test/origin.git
[[ $sha =~ ^[0-9a-f]{40}$ && $sha == "$(git --git-dir="$repo" rev-parse "refs/aitc/verify/$sha")" ]]
uid=$(id -u aitc-lab-dev)
gid=$(id -g aitc-lab-dev)
# 公开许可只读挂成两个异主普通锁。异主旧目录不可写，以标准库 JSON 命令等待管道输入模拟旧进程。
lock=/usr/share/common-licenses/Apache-2.0
stub=$(/usr/bin/python3 -I -B -S -c 'import json.tool; print(json.tool.__file__)')
for src in "$lock" "$stub"; do
  [[ $uid != 0 && $gid != 0 && -f $src && ! -L $src && $(stat -c %u:%h "$src") == 0:1 ]]
done
cases=(. shared new new/.venv new/.aitc-maintenance.lock shared/.aitc-start.lock shared/.aitc-upgrade
       shared/logs_data shared/experience_pool shared/daily_exports old old/Server_AITC.py group_write)
prefix=/tmp/perm-$BASHPID-$RANDOM
mounts=()
tmp() { mounts+=(-p "TemporaryFileSystem=$1:size=1M,uid=$2,gid=$gid,mode=$3"); }
bind() { mounts+=(-p "BindReadOnlyPaths=$1:$2"); }
for n in "${!cases[@]}"; do
  root=$prefix/$n
  bad=${cases[n]}
  for path in . new old shared; do
    dir=$root/$path
    [[ $path != . ]] || dir=$root
    if [[ $bad == "$path" ]]; then tmp "$dir" 0 0755
    elif [[ $path == shared && $bad == group_write ]]; then tmp "$dir" "$uid" 0770
    else tmp "$dir" "$uid" 0700
    fi
  done
  case "$bad" in
    .|shared|group_write) ;;
    new) tmp "$root/new/tools" "$uid" 0700 ;;
    old|old/Server_AITC.py) bind "$stub" "$root/old/Server_AITC.py" ;;
    *.lock) bind "$lock" "$root/$bad" ;;
    *) tmp "$root/$bad" 0 0755 ;;
  esac
done
body=$(cat <<'ISOLATED'
set -euo pipefail
umask 077
cd /tmp
tar --no-same-owner -xf -
/usr/bin/python3 -I -B -S - "$@" <<'PY'
import hashlib, json, os, shutil, socket, subprocess, sys
from pathlib import Path

sha,prefix,joined=sys.argv[1:]
cases=joined.split(",")
uid=os.geteuid()
assert __debug__ and uid!=0 and 'SUDO_UID' not in os.environ
assert {name for _,name in socket.if_nameindex()}=={'lo'} and not Path('/srv/shared').exists()
def snapshot(root):
    def attrs(p):
        s=p.lstat()
        return (s.st_ino,s.st_uid,s.st_gid,s.st_mode,s.st_ctime_ns,s.st_mtime_ns,
                hashlib.sha256(p.read_bytes()).digest() if p.is_file() else None)
    return {p:attrs(p) for p in [root,*root.rglob('*')]}
for i,bad in enumerate(cases):
    root=Path(prefix)/str(i)
    new,old=root/'new',root/'old'
    target=root/('shared' if bad=='group_write' else bad)
    assert root.is_mount() and (target.stat().st_uid==(uid if bad=='group_write' else 0))
    assert os.access(target,os.R_OK) and os.access(target,os.W_OK)==(bad=='group_write')
    shutil.copytree('tools',new/'tools',dirs_exist_ok=True)
    entry=old/'Server_AITC.py'
    if not entry.exists():
        entry.write_text('import sys\nsys.stdin.read()\n')
    with subprocess.Popen([sys.executable,'-I','-B','-S',entry.name],cwd=old,stdin=subprocess.PIPE,
                          stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL) as proc:
        try:
            before=snapshot(root)
            for cmd in ('deploy','start'):
                p=subprocess.run(['/bin/bash','tools/'+cmd+'.sh'],cwd=new,capture_output=True,text=True,timeout=10)
                out=p.stdout+p.stderr
                assert proc.poll() is None and f'PID={proc.pid} UID={uid}' in out, (bad,cmd,'writer')
                assert p.returncode>0 and '请勿停止旧服务' in out and f'核实 {target.name} 归属' in out, (bad,cmd,'guard')
                assert before==snapshot(root), (bad,cmd,'write')
        finally:
            if proc.poll() is None:
                proc.terminate()
    print(json.dumps(dict(sha=sha,fixture=bad,euid=uid,target_uid=target.stat().st_uid,blocked=2,changed=0)),flush=True)
# 只映射当前非特权 UID。命名空间中的 root 没有宿主 root 权限。
probe='import os; assert os.geteuid()==0; print(open("/proc/self/uid_map").read())'
ok=False
if shutil.which('unshare'):
    p=subprocess.run(['unshare','-Ur','--',sys.executable,'-IBS','-c',probe],capture_output=True,text=True,timeout=8)
    ok=p.returncode==0 and p.stdout.split()==['0',str(uid),'1']
if ok:
    root=Path("/tmp")/"mapped-root"
    new=root/'new'
    shutil.copytree('tools',new/'tools')
    shared=root/'shared'
    shared.mkdir()
    for mode in (0o775,0o777):
        # 只创建测试夹具，不改变挂载进来的目录、锁或文件。
        shared.chmod(mode)
        before=snapshot(root)
        for cmd in ('deploy','start'):
            p=subprocess.run(['unshare','-Ur','--','/bin/bash','tools/'+cmd+'.sh'],cwd=new,
                             capture_output=True,text=True,timeout=10)
            assert p.returncode and 'EUID=0' in p.stderr and '组或其他用户可写' in p.stderr
            assert '禁止停旧' in p.stderr and before==snapshot(root)
print(json.dumps(dict(sha=sha,mapped_root_blocks=4 if ok else None,host_root='not_run',sudo='not_run')))
PY
ISOLATED
)
git --git-dir="$repo" archive "$sha" tools/{start.sh,deploy.sh,deployment_guard.py} |
  systemd-run --quiet --wait --pipe --collect --uid=aitc-lab-dev \
    -p PrivateNetwork=yes -p TemporaryFileSystem=/tmp:mode=1777,size=4M -p TemporaryFileSystem=/srv:ro \
    -p ProtectSystem=strict -p ProtectHome=true -p NoNewPrivileges=yes -p RuntimeMaxSec=150 \
    -p MemoryMax=512M -p CPUQuota=100% "${mounts[@]}" \
    /usr/bin/env -i HOME=/tmp PATH=/usr/bin:/bin LANG=C.UTF-8 /bin/bash -ec "$body" matrix "$sha" "$prefix" "$(IFS=,;echo "${cases[*]}")"
REMOTE
[[ $sha == "$(git ls-remote origin "refs/heads/$branch" | cut -f1)" ]]
