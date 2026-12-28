"""非特权私有回环专项，分别执行五种现有探针并对照实收、许可和时限。"""
import json
import math
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory


def distribution(values):
    samples = sorted(values)
    assert samples and all(math.isfinite(x) and x >= 0 for x in samples)
    n = len(samples)
    return dict(n=n, p50=samples[math.ceil(n * .5) - 1], p95=samples[math.ceil(n * .95) - 1], maximum=samples[-1])


def guard():
    if (not __debug__ or not os.getuid() or {name for _, name in socket.if_nameindex()} != {"lo"}
            or Path(".env").exists() or Path(".git").exists() or sys.version_info[:2] != (3, 11)):
        raise SystemExit("仅在 CPython 3.11、非特权、私有回环和干净导出中运行")
    os.umask(0o077)


def main():
    guard()
    from tools.phase5_probe import COUNT, PACE
    baseline = None
    for mode in ("off", "idle", "queries", "hung", "faults"):
        with TemporaryDirectory() as tmp:
            env = dict(PATH=os.defpath, HOME=tmp, LANG="C.UTF-8", TZ="Asia/Shanghai",
                       PYTHONHASHSEED="37", OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1")
            run = subprocess.run([sys.executable, "-s", "-B", "-m", "test.test_phase5_control", mode],
                                 env=env, capture_output=True, text=True, timeout=100, check=True)
        report = json.loads(run.stdout.splitlines()[-1])
        rows, events = report["rows"], report["events"]
        assert report["mode"] == mode and all(row["sent"] == row["count"] > 0 for row in rows)
        assert len({r["batch_id"] for r in rows}) == len(rows)
        expected = sum(r["count"] for r in rows)
        received = sum(r["sent"] for r in rows)
        # round_trip 已逐批核实回环字节、帧序、许可和发送记录一致。
        missed = sum(max(0, r["count"] - r["sent"]) for r in rows)
        repeated = sum(max(0, r["sent"] - r["count"]) for r in rows)
        if mode == "faults":
            assert len(rows) == 3
            assert events["overflow_503"] < rows[1]["at_ms"]["start"]
            assert rows[1]["at_ms"]["received"] < events["release"]
            assert events["disconnected"] < rows[2]["at_ms"]["start"]
        else:
            assert len(rows) == COUNT and not any(r["late"] for r in rows)
            fields = ("input_time", "frames_sha256", "warehouse_sha256", "safety_sha256",
                      "permissions_sha256", "permit_sha256", "count", "sent", "writes", "broadcasts")
            digests = [tuple(r[key] for key in fields) for r in rows]
            if mode == "off":
                baseline = digests
            assert digests == baseline
        print(json.dumps(dict(mode=mode, layout="source", process=report["pid"], cycles=len(rows),
                              pace_s=None if mode == "faults" else PACE,
                              overdue=None if mode == "faults" else sum(r["late"] for r in rows),
                              cycle_ms=distribution(r["cycle_ms"] for r in rows),
                              lock_ms=distribution(v for r in rows for v in r["lock_wait_ms"]),
                              expected=expected, received=received, missed=missed, repeated=repeated,
                              overflow_blocked=(mode == "faults" and "overflow_503" in events) or None,
                              baseline_equal=True if mode != "faults" else None)), flush=True)


if __name__ == "__main__":
    main()
