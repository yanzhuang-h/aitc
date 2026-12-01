#!/usr/bin/env python3
"""Operate a Linux timing test host from its deployment-local state/bench.json."""

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import re
import urllib.request
import subprocess
import tempfile
import time
from datetime import datetime, timezone


ROOT = Path(os.environ.get("AITC_TEST_HOME", "/srv/aitc-test"))
SERVICE = "aitc-timing-test.service"
DEV_SERVICE = "aitc-test-dev.service"


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT / "app"), *args], text=True).strip()


def new_job(label):
    import pwd

    root = ROOT / "jobs"
    root.mkdir(exist_ok=True, mode=0o711)
    job = Path(tempfile.mkdtemp(prefix=f"{label}-{datetime.now():%Y%m%d-%H%M%S}-", dir=root))
    account = pwd.getpwnam("nobody")
    os.chown(job, account.pw_uid, account.pw_gid)
    return job


def run_job(checkout, job, label, module, *args):
    log = job / f"{label}.log"
    release = checkout.resolve()
    interpreter = (ROOT / "run/envs" / release.name / "bin/python" if release.parent == ROOT / "run/versions"
                   else ROOT / "venv/bin/python")
    with log.open("w") as out:
        result = subprocess.run(
            [
                "/usr/bin/systemd-run", "--quiet", "--wait", "--pipe", "--collect", "--uid=nobody",
                "--property=PrivateNetwork=yes", "--property=PrivateTmp=yes",
                "--property=ProtectSystem=strict", "--property=ProtectHome=yes",
                "--property=NoNewPrivileges=yes", f"--property=ReadWritePaths={job}",
                f"--working-directory={checkout}", "--setenv=PYTHONDONTWRITEBYTECODE=1",
                "--setenv=TZ=Asia/Shanghai", "--setenv=OPENBLAS_NUM_THREADS=1", "--setenv=OMP_NUM_THREADS=1",
                f"--setenv=AITC_DATA_ROOT={job}/{label}-runtime", "--",
                str(interpreter), "-B", "-m", module, *map(str, args),
            ],
            shell=False, stdout=out, stderr=subprocess.STDOUT,
        )
    rc = result.returncode
    if rc:
        raise SystemExit(f"{label} failed ({rc}). See {log}")
    return log


def regression(checkout, job):
    log = run_job(checkout, job, "regress", "tools.timing_testbench", "regress")
    result = json.loads(log.read_text().splitlines()[-1])
    print(f"回归 {result['run']} 项，失败 {result['failures']}，跳过 {result['skipped']}", flush=True)
    return result


def road_rounds(path, road):
    result = []
    for line in (path / "baseline/decisions.jsonl").open():
        row = json.loads(line)
        if str(row.get("intersection_id")) != road:
            continue
        plan = row.get("formatted_plan") or {}
        traffic = row.get("traffic_snapshot") or {}
        dispatch = row.get("flow_dispatch") or {}
        result.append({
            "status": row["status"], "program": plan.get("programID"),
            "seconds": [phase["duration"] for phase in plan.get("phase", [])],
            "reason": row.get("fallback_reason") or [], "missing": dispatch.get("missing_approaches", []),
            "flow": bool(traffic.get("flow_map")), "queue": bool(traffic.get("queue_map")),
            "lights": bool(traffic.get("extend_map") or traffic.get("stage_map")),
        })
    return result


def run_sample(checkout, job, name, sample, road, peer=None):
    path = ROOT / "data" / sample["file"]
    file = job / f"{name}.jsonl"
    shutil.copyfile(path, file)
    file.chmod(0o444)
    digest = hashlib.sha256()
    with file.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    if digest.hexdigest() != sample["sha256"]:
        raise SystemExit(f"样本内容与登记的校验值不符：{path.name}")
    return replay_selected(checkout, peer, job, name, file, sample["start"], sample["rounds"], sample["interval"], road)


def replay_selected(checkout, peer, job, name, file, start, rounds, interval, road):
    if peer is None:
        return replay(checkout, job, name, file, start, rounds, interval, road)
    stable = replay(peer, job, name + "-run", file, start, rounds, interval, road)
    dev = replay(checkout, job, name + "-dev", file, start, rounds, interval, road)
    different = [i for i, (a, b) in enumerate(zip(stable, dev), 1) if a != b]
    print(f"相同输入对照，运行版与开发版结果不同的轮次 {different}", flush=True)
    return dev


def replay(checkout, job, name, file, start, rounds, interval, road):
    output = job / name
    with file.open() as stream:
        limit = sum(1 for line in stream if line.strip())
    run_job(checkout, job, name, "runtime.replay", "--tcp", file, "--output", output,
            "--start-at", start, "--rounds", rounds, "--interval", interval, "--limit", limit + 1)
    rows = road_rounds(output, road)
    if len(rows) != rounds:
        raise SystemExit(f"路口 {road} 预期 {rounds} 轮，实际 {len(rows)} 轮")
    print(f"{name}  路口 {road}  原始结果 {output}", flush=True)
    for i, row in enumerate(rows, 1):
        when = datetime.fromtimestamp(start + i * interval).strftime("%H:%M:%S")
        seconds = "/".join(map(str, row["seconds"])) or "—"
        reason = ",".join(row["reason"]) or "—"
        status = {"published": "生成方案", "withheld": "停发"}.get(row["status"], row["status"])
        program = row["program"] if row["program"] is not None else "—"
        if reason == "no_matching_controller_reference":
            reason = "缺少匹配的信号机参考方案"
        print(f"  {when}  {status}  方案 {program}  各阶段秒数 {seconds}  原因 {reason}", flush=True)
    return rows


def sensor_epoch(row):
    field = {"flow": "ts", "queue": "start_time", "extend": "time", "stage": "time"}[row["kind"]]
    value = float(row["payload"][field])
    return value / 1000 if value >= 100_000_000_000 else value


def recent_inputs(files, begin, end, sensor_end):
    """Select one receive window ending at the source time of the last delivery."""
    seconds = (end - begin).total_seconds()
    payloads = []
    for source in files:
        # A fresh receiver may have skipped entire UTC days between its last two files.
        if not begin.strftime("%Y-%m-%d") <= source.stem[-10:] <= end.strftime("%Y-%m-%d"):
            continue
        with source.open() as stream:
            for line in stream:
                if not line.endswith("\n"):
                    break
                row = json.loads(line)
                if not begin <= datetime.fromisoformat(row["received_at"]) < end:
                    continue
                stamp = sensor_epoch(row)
                if stamp > sensor_end + seconds:
                    # A previous playback pass is ahead of the latest delivery by a full window.
                    payloads.clear()
                elif sensor_end - seconds <= stamp <= sensor_end:
                    payloads.append(row["payload"])
    return payloads


def latest(checkout, job, conf, peer=None):
    capture = Path(conf["capture"])
    files = sorted(capture.glob("capture-*.jsonl"))
    if not files:
        raise SystemExit("尚未收到可回放的路口数据")
    # End at the latest delivery, including the preceding UTC day if the window crosses midnight.
    newest = files[-1]
    with newest.open("rb") as src:
        src.seek(max(0, newest.stat().st_size - 512 * 1024))
        if src.tell():
            src.readline()
        last = next((json.loads(line) for line in reversed(src.readlines()) if line.endswith(b"\n")), None)
    if last is None:
        raise SystemExit("最新采集文件还没有完整记录")
    from datetime import timedelta
    end = datetime.fromisoformat(last["received_at"]) + timedelta(microseconds=1)
    start = end - timedelta(minutes=10)
    file = job / "latest.jsonl"
    sensor_end = sensor_epoch(last)
    payloads = recent_inputs(files[-2:], start, end, sensor_end)
    if not payloads:
        raise SystemExit("最近的接收窗口没有可用记录")
    with file.open("x") as dst:
        for payload in payloads:
            dst.write(json.dumps(payload, separators=(",", ":")) + "\n")
    file.chmod(0o444)
    print(f"最近接收窗口取到同一段源时间的 {len(payloads)} 条记录", flush=True)
    return replay_selected(checkout, peer, job, "latest", file, math.ceil(sensor_end) - 150, 3, 50, conf["road"])


def link_version(root, target):
    tmp = root / f".current-{os.getpid()}"
    tmp.symlink_to(target)
    os.replace(tmp, root / "current")


def working_links(lane, code, data):
    work = Path(data) / "work"
    for item in code.iterdir():
        if item.name.startswith(".") or item.name in ("server.log", "AITC.log", "logs_data"):
            continue
        dest = work / item.name
        if not dest.exists() and not dest.is_symlink():
            dest.symlink_to(ROOT / lane / "current" / item.name)


def switch(checkout, port, lane="dev"):
    link_version(ROOT / lane, checkout)
    subprocess.run(["systemctl", "restart", f"aitc-test-{lane}.service"], check=True)
    for _ in range(60):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as response:
                if response.status == 200 and json.load(response).get("status") == "running":
                    return
        except (OSError, ValueError):
            pass
        time.sleep(0.5)
    raise RuntimeError(f"{lane} 版本健康检查未通过")


def environment_command(argv, writable=None):
    flags = [f"--property=ReadWritePaths={writable}"] if writable else []
    result = subprocess.run(
        ["/usr/bin/systemd-run", "--quiet", "--wait", "--pipe", "--collect", "--uid=aitc-lab-run",
         "--property=NoNewPrivileges=yes", "--property=PrivateNetwork=yes", "--property=PrivateTmp=yes",
         "--property=ProtectSystem=strict", "--property=ProtectHome=yes", *flags, "--", *map(str, argv)],
        shell=False, capture_output=True, text=True,
    )
    if result.returncode:
        raise RuntimeError(f"运行版依赖校验失败：{result.stderr[-700:]}")
    return result.stdout


def release_environment(checkout, env, active):
    import pwd

    interpreter = env / "bin/python"
    if not interpreter.is_file():
        if active:
            raise ValueError("当前运行环境缺少解释器，保留现有进程")
        env.mkdir(exist_ok=True)
        owner = pwd.getpwnam("aitc-lab-run")
        os.chown(env, owner.pw_uid, owner.pw_gid)
        environment_command([ROOT / "runtime/python/bin/python3.11", "-m", "venv", env], writable=env)
    install = [interpreter, "-m", "pip", "install", "--disable-pip-version-check", "--no-cache-dir",
               "--quiet", "--no-index", "--only-binary=:all:", "--find-links", ROOT / "deps",
               "-r", checkout / "requirements.txt"]
    changes = json.loads(environment_command([*install, "--dry-run", "--report", "-"]))["install"]
    if changes:
        if active:
            raise ValueError("当前运行版依赖与发布要求不符，保留现有进程")
        environment_command(install, writable=env)
    environment_command([interpreter, "-m", "pip", "check"])


def sync_run(conf, tag, commit, archive_hash=None):
    if not re.fullmatch(r"v\d+\.\d+\.\d{4}\.\d+", tag) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("提供生产实际版本的 Git 标签及完整提交号")
    if archive_hash is not None and not re.fullmatch(r"[0-9a-f]{64}", archive_hash):
        raise ValueError("发布包 SHA-256 应为 64 位十六进制")
    ref = "refs/tags/" + tag
    git("fetch", "--quiet", "origin", ref + ":" + ref)
    if git("rev-parse", ref + "^{commit}") != commit:
        raise ValueError("标签与生产发布记录的提交号不一致")
    lane = ROOT / "run"
    name = "AITC-" + tag.upper()
    checkout = lane / "versions" / name
    if not checkout.exists():
        git("worktree", "add", "--quiet", "--detach", str(checkout), commit)
    actual = subprocess.check_output(["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True).strip()
    dirty = subprocess.check_output(["git", "-C", str(checkout), "status", "--porcelain", "--untracked-files=no"], text=True)
    if actual != commit or dirty.strip():
        raise ValueError("运行版目录有本地变更或提交号不符")
    env = lane / "envs" / name
    release_environment(checkout, env, (lane / "current").resolve() == checkout)
    symlink = checkout / ".venv"
    if not symlink.exists():
        symlink.symlink_to(env)
    working_links("run", checkout, conf["run_data"])
    previous = (lane / "current").resolve()
    service_up = subprocess.run(["systemctl", "is-active", "--quiet", "aitc-test-run.service"]).returncode == 0
    if previous != checkout or not service_up:
        try:
            switch(checkout, conf["run_http_port"], "run")
        except (OSError, RuntimeError, subprocess.CalledProcessError):
            if previous.is_dir() and previous != checkout:
                switch(previous, conf["run_http_port"], "run")
            raise
    manifest = {"version": tag.upper(), "git_tag": tag, "commit": commit, "code_format": "git-source",
                "confirmed_at": datetime.now(timezone.utc).isoformat()}
    if archive_hash:
        manifest["release_zip_sha256"] = archive_hash
    file = lane / "production.json"
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps(manifest, indent=2) + "\n")
    os.replace(tmp, file)
    print(f"运行版 {tag}  源码 {commit}  开发版 { (ROOT / 'dev/current').resolve().name[:12] }")

def update(conf, branch):
    source_ref = "refs/heads/" + branch
    git("check-ref-format", source_ref)
    target_ref = "refs/remotes/origin/" + branch
    git("fetch", "--quiet", "origin", source_ref + ":" + target_ref)
    sha = git("rev-parse", target_ref + "^{commit}")
    candidate = ROOT / "releases" / sha
    if not candidate.exists():
        git("worktree", "add", "--quiet", "--detach", str(candidate), sha)
    job = new_job("update")
    previous = (ROOT / "dev/current").resolve()
    result = {"revision": sha, "branch": branch, "regression": regression(candidate, job), "samples": {}}
    for name, sample in conf["samples"].items():
        rows = run_sample(candidate, job, name, sample, conf["road"])
        old = road_rounds(Path(sample["reference"]), conf["road"])
        if len(old) != len(rows):
            raise SystemExit(f"{name} 的固定参照缺少轮次")
        if any(not row.get(key) for row in rows for key in sample.get("required_inputs", [])):
            raise SystemExit(f"{name} 的回放缺少应有输入，见 {job}")
        if sample.get("expected_status") and any(row["status"] != sample["expected_status"] for row in rows):
            raise SystemExit(f"{name} 的结果未达到登记的预期，见 {job}")
        changed = [i for i, (a, b) in enumerate(zip(old, rows), 1) if a != b]
        result["samples"][name] = {"rounds": rows, "changed_from_reference": changed}
        print(f"  相对固定参照有变化的轮次：{changed}", flush=True)
    active = subprocess.run(["systemctl", "is-active", "--quiet", DEV_SERVICE]).returncode == 0
    working_links("dev", candidate, conf["dev_data"])
    if previous != candidate or not active:
        try:
            switch(candidate, conf["dev_http_port"])
        except (OSError, RuntimeError, subprocess.CalledProcessError):
            switch(previous, conf["dev_http_port"])
            raise
    result["checked_at"] = datetime.now(timezone.utc).isoformat()
    result["report_dir"] = str(job)
    dest = ROOT / "state" / "last-update.json"
    tmp = dest.with_suffix(".tmp")
    tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    os.replace(tmp, dest)
    print(f"测试实例就绪 {sha[:12]}  报告 {job}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    verbs = parser.add_subparsers(dest="command", required=True)
    for cmd in ("status", "regress"):
        verbs.add_parser(cmd)
    verbs.add_parser("update").add_argument("branch", nargs="?", default="main")
    prod = verbs.add_parser("sync-run", help="switch the production-source mirror after a confirmed field release")
    prod.add_argument("tag")
    prod.add_argument("commit")
    prod.add_argument("--archive-sha256")
    verb = verbs.add_parser("replay")
    verb.add_argument("sample", nargs="?", default="latest")
    verb.add_argument("--lane", choices=("dev", "run", "both"), default="dev")
    args = parser.parse_args()
    conf = json.loads((ROOT / "state/bench.json").read_text())
    checkout = (ROOT / "dev/current").resolve()
    stable = (ROOT / "run/current").resolve()
    if args.command == "sync-run":
        import fcntl
        with (ROOT / "state/run-release.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            sync_run(conf, args.tag, args.commit, args.archive_sha256)
        return
    if args.command == "status":
        state = subprocess.run(["systemctl", "is-active", SERVICE], capture_output=True, text=True).stdout.strip()
        print(f"采集服务 {state}  路口 {conf['road']}")
        for name, revision, unit in (("运行版", stable.name, "aitc-test-run.service"),
                                     ("开发版", checkout.name[:12], DEV_SERVICE)):
            status = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True)
            print(f"{name}  {revision}  {status.stdout.strip()}")
        live = Path(conf["capture"]) / "status.json"
        if live.is_file():
            status = json.loads(live.read_text())
            print(f"最近接收 {status['last_received_at']}  本次启动累计 {status['counts_since_start']}")
        record = ROOT / "state/last-update.json"
        if record.is_file():
            last = json.loads(record.read_text())
            print(f"最近更新 {last['checked_at']}  回归 {last['regression']}  报告 {last['report_dir']}")
        return
    if args.command == "update":
        import fcntl

        with (ROOT / "state/update.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            update(conf, args.branch)
        return
    if args.command == "regress":
        job = new_job("regress")
        print(job, flush=True)
        regression(checkout, job)
        return
    if args.sample != "latest" and args.sample not in conf["samples"]:
        parser.error("可回放的样本有 " + ", ".join(["latest", *conf["samples"]]))
    job = new_job("replay")
    peer = stable if args.lane == "both" else None
    checkout = stable if args.lane == "run" else checkout
    if args.sample == "latest":
        latest(checkout, job, conf, peer=peer)
    else:
        run_sample(checkout, job, args.sample, conf["samples"][args.sample], conf["road"], peer=peer)


if __name__ == "__main__":
    main()
