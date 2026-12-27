#!/usr/bin/env bash
# 仅供受托开发机启动。公开 CI 不访问测试机。分支由开发者按仓库流程先推送。
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
branch=$(git symbolic-ref --short HEAD)
sha=$(git rev-parse HEAD)
base=$(git ls-remote origin refs/heads/main | cut -f1)
[[ $base =~ ^[a-f0-9]{40}$ && $branch != main && -z $(git status --porcelain) ]]
git merge-base --is-ancestor "$base" "$sha"
[[ $sha == "$(git ls-remote origin "refs/heads/$branch" | cut -f1)" ]] || {
  echo '分支未推送或 GitHub SHA 已改变' >&2; exit 1;
}
url=$(git remote get-url aitc-test)
[[ "$url" =~ ^ssh://([a-zA-Z0-9][a-zA-Z0-9.-]*)/srv/aitc-test/origin.git$ ]] || {
  echo '请使用已有测试机 SSH 别名及 aitc-test Git 源' >&2; exit 1;
}
host=${BASH_REMATCH[1]}
git push aitc-test "HEAD:refs/aitc/verify/$sha"
[[ $sha == "$(git ls-remote aitc-test "refs/aitc/verify/$sha" | cut -f1)" ]]
ssh -T -o ServerAliveInterval=30 -o ServerAliveCountMax=4 "$host" "bash -se -- $sha $base" <<'REMOTE'
set -euo pipefail
sha=$1 base=$2
repo=/srv/aitc-test/origin.git
cd /srv/aitc-test/dev
[[ $sha == "$(git --git-dir="$repo" rev-parse "refs/aitc/verify/$sha")" ]]
# 优先使用测试机统一指定的解释器，只有一个隔离环境时可自动选择。
if [[ -x venv/bin/python ]]; then
  py=$PWD/venv/bin/python
else
  envs=("$PWD"/envs/*/bin/python)
  [[ ${#envs[@]} == 1 && -x ${envs[0]} ]] || { echo "隔离 Python 环境不唯一或缺失"; exit 1; }
  py=${envs[0]}
fi
dir=$(mktemp -d "$PWD/verify-${sha:0:12}-XXXXXXXX")
chmod 711 "$dir"
install -m 700 -d -o aitc-lab-dev -g aitc-lab-dev "$dir/out"
printf 'base=%s head=%s output=%s\n' "$base" "$sha" "$dir/out"
printf '%s\n' "$sha" >"$dir/sha"
systemd-run --quiet --wait --pipe --collect --uid=aitc-lab-dev \
  -p PrivateNetwork=yes -p TemporaryFileSystem=/tmp:mode=1777,size=4G -p NoNewPrivileges=yes \
  -p ProtectSystem=strict -p ProtectHome=true -p ReadWritePaths="$dir/out" \
  -p MemoryMax=4G -p CPUQuota=200% -p RuntimeMaxSec=900 \
  /usr/bin/env -i HOME="$dir/out" PATH="$(dirname "$py"):/usr/bin:/bin" \
  LANG=C.UTF-8 TZ=Asia/Shanghai OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 PYTHONHASHSEED=37 \
  /bin/bash -se -- "$sha" "$base" "$repo" <<'ISOLATED'
set -euo pipefail
umask 077
sha=$1 base=$2 repo=$3
cd /tmp
git init -q code
cd code
git fetch --upload-pack='git -c safe.directory=/srv/aitc-test/origin.git upload-pack' -q --no-tags "file://$repo" "refs/aitc/verify/$sha"
git checkout --quiet --detach "$sha"
[[ $(git rev-parse HEAD) == "$sha" && ! -e .env ]]
git merge-base --is-ancestor "$base" HEAD
python -V
export AITC_DATA_ROOT=/tmp/candidate AITC_DIAGNOSTIC_LOG_DIR=/tmp/candidate-logs
export AITC_OPS_CI_FILE="$HOME/ops-ci.json" AITC_OPS_CI_SHA=$sha
python -m tools.ops_eval_ci "$AITC_OPS_CI_FILE"
python -m tools.tongzhou_ci --init --base "$base" --output "$HOME/tongzhou.json"
python -m pip check
python -m tools.compile_sources
python -m tools.tongzhou_ci --base "$base" --output "$HOME/tongzhou.json" >"$HOME/ci.log" 2>&1 || {
  tail -20 "$HOME/ci.log"; exit 1;
}
python -m tools.tongzhou_ci --verify --base "$base" --output "$HOME/tongzhou.json"
unset AITC_OPS_CI_FILE
# 分开导出两份已提交版本，固定夹具。旧版也运行它自己的决策和回送链路。
for version in "$base" "$sha"; do
  mkdir "/tmp/$version"
  git archive "$version" | tar -xf - -C "/tmp/$version"
  (
    cd "/tmp/$version"
    export AITC_DATA_ROOT=/tmp/state-$version AITC_DIAGNOSTIC_LOG_DIR=/tmp/logs-$version
    sha256sum lib/{cross_info,road_info,plan_id_overrides,road_state,floating_value,offline_experience}.json \
      lib/experience_pool/online_experience.json lib/green_wave_corridors.json intersection_result_config.json \
      time_schedule/schedule_json/*.json test/fixtures/v2_baseline_tongzhou_config.json >"$HOME/$version.inputs"
    if [[ $version == "$sha" ]]; then
      cmp "$HOME/$base.inputs" "$HOME/$sha.inputs" || { echo '基准配置、时段或经验材料变化，不能以不同输入证明等价'; exit 1; }
    fi
    args=()
    if [[ $version == "$sha" ]]; then args+=("$HOME/$base.json"); fi
    python -B -m test.test_road_migration "${args[@]}" >"$HOME/$version.json"
  )
done
python - "$base" "$sha" <<'PY'
import hashlib, json, sys
from pathlib import Path
home = Path.home()
evidence = {}
for rev in sys.argv[1:]:
    raw = (home / f"{rev}.json").read_bytes()
    run = json.loads(raw)
    manifest = (home / (rev + ".inputs")).read_bytes()
    evidence[rev] = dict(sha256=hashlib.sha256(raw).hexdigest(), batches=len(run),
        config_and_experience_sha256=hashlib.sha256(manifest).hexdigest(),
        inputs=[x["source"] for x in run], rows=[len(x["rows"]) for x in run],
        receipts=[sum(len(r["ids"]) for r in x["receipts"]) for x in run])
result = dict(base=sys.argv[1], head=sys.argv[2], evidence=evidence,
              environment="isolated synthetic", comparison="passed")
(home / "comparison.json").write_text(json.dumps(result, indent=2))
print("控制对照通过", result["head"], evidence[sys.argv[2]]["receipts"])
PY
ISOLATED
REMOTE
[[ $sha == "$(git ls-remote origin "refs/heads/$branch" | cut -f1)" && \
   $base == "$(git ls-remote origin refs/heads/main | cut -f1)" ]] || {
  echo '基点或分支已前进，请使用最新 SHA 重验'; exit 1;
}
