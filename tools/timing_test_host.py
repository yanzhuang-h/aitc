#!/usr/bin/env python3
"""Operate a Linux timing test host from its deployment-local state/bench.json."""

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
from datetime import datetime, timezone


ROOT = Path(os.environ.get("AITC_TEST_HOME", "/srv/aitc-test"))
SERVICE = "aitc-timing-test.service"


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
    with log.open("w") as out:
        result = subprocess.run(
            [
                "/usr/bin/systemd-run", "--quiet", "--wait", "--pipe", "--collect", "--uid=nobody",
                "--property=PrivateNetwork=yes", "--property=PrivateTmp=yes",
                "--property=ProtectSystem=strict", "--property=ProtectHome=yes",
                "--property=NoNewPrivileges=yes", f"--property=ReadWritePaths={job}",
                f"--working-directory={checkout}", "--setenv=PYTHONDONTWRITEBYTECODE=1",
                "--setenv=TZ=Asia/Shanghai", "--setenv=OPENBLAS_NUM_THREADS=1", "--setenv=OMP_NUM_THREADS=1",
                f"--setenv=AITC_DATA_ROOT={job}/runtime", "--",
                str(ROOT / "venv/bin/python"), "-B", "-m", module, *map(str, args),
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


def run_sample(checkout, job, name, sample, road):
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
    return replay(checkout, job, name, file, sample["start"], sample["rounds"], sample["interval"], road)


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


def latest(checkout, job, conf):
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
    return replay(checkout, job, "latest", file, math.ceil(sensor_end) - 150, 3, 50, conf["road"])


def switch(checkout, port):
    current = ROOT / "current"
    tmp = ROOT / f".current-{os.getpid()}"
    tmp.symlink_to(checkout)
    os.replace(tmp, current)
    subprocess.run(["systemctl", "restart", SERVICE], check=True)
    for _ in range(30):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.3)
    raise RuntimeError("采集端口未就绪")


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
    previous = (ROOT / "current").resolve()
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
    active = subprocess.run(["systemctl", "is-active", "--quiet", SERVICE]).returncode == 0
    if previous != candidate or not active:
        try:
            switch(candidate, conf["tcp_port"])
        except (OSError, RuntimeError, subprocess.CalledProcessError):
            switch(previous, conf["tcp_port"])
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
    verb = verbs.add_parser("replay")
    verb.add_argument("sample", nargs="?", default="latest")
    args = parser.parse_args()
    conf = json.loads((ROOT / "state/bench.json").read_text())
    checkout = (ROOT / "current").resolve()
    if args.command == "status":
        state = subprocess.run(["systemctl", "is-active", SERVICE], capture_output=True, text=True).stdout.strip()
        print(f"采集服务 {state}  当前版本 {checkout.name[:12]}  路口 {conf['road']}")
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
    if args.sample == "latest":
        latest(checkout, job, conf)
    else:
        run_sample(checkout, job, args.sample, conf["samples"][args.sample], conf["road"])


if __name__ == "__main__":
    main()
