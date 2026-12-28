"""非特权私有回环专项，仅用于隔离条件与采样分布。"""
import math
import os
from pathlib import Path
import socket
import sys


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
