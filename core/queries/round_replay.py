"""在隔离进程调用已有 runtime.replay；只返回所查路口的一轮摘要。"""

from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

from app.paths import PROJECT_ROOT


def _release_matches(version):
    if not version or not re.fullmatch(r"V\d+(?:\.\d+)+", version):
        return False
    if PROJECT_ROOT.name == f"AITC-{version}":
        return True
    try:
        tags = subprocess.run(
            ["git", "tag", "--points-at", "HEAD"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        ).stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        return False
    return version.lower() in (tag.lower() for tag in tags)


def replay_batch(root, row, road):
    """capture/<batch>/ 接受 runtime.capture 的接收时钟格式，由宿主选择归档。"""
    from datahub.archive import verified_day
    if verified_day(root) or verified_day():
        return {"status": "unavailable", "needed": ["请使用日包隔离回放入口，核实同期程序、配置和经验快照"]}
    batch = row.get("batch_id")
    if not isinstance(batch, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", batch):
        return {"status": "unavailable", "needed": ["同批镜像采集与运行版本"]}
    capture_root = root / "capture" / batch
    inputs = {k: capture_root / f"{k}.jsonl" for k in ("http", "tcp")}
    if not all(p.is_file() for p in inputs.values()):
        return {
            "status": "unavailable",
            "needed": ["本批完整的 TCP/HTTP 镜像输入（含原始接收时间）"],
        }
    if not _release_matches(row.get("version_hint")):
        return {
            "status": "unavailable",
            "needed": ["与历史配置记录对应版本的本地回放环境"],
        }
    # 超大采集包应走独立的离线回放，不在一次运维查询中加载。
    if sum(p.stat().st_size for p in inputs.values()) > 16 * 1024 * 1024:
        return {"status": "unavailable", "needed": ["按本批观测窗口截取的完整镜像输入"]}
    stamp = datetime.fromisoformat(row["at"]).timestamp()
    window = row.get("window")
    if not isinstance(window, int) or not 0 < window <= 3600:
        return {"status": "unavailable", "needed": ["候选记录中的本批观测窗口"]}
    with TemporaryDirectory() as temp:
        target = Path(temp)
        options = {k: [str(p.resolve())] for k, p in inputs.items()}
        options.update(
            output=temp,
            rounds=1,
            interval=window,
            start_at=stamp - window,
            seed=37,
            limit=100000,
            skip_invalid=False,
            prediction_dir=None,
        )
        env = {k: v for k, v in os.environ.items() if not k.startswith("AITC_")}
        env.update(
            AITC_DATA_ROOT=str(target / "shared"),
            PYTHONDONTWRITEBYTECODE="1",
            OMP_NUM_THREADS="1",
            OPENBLAS_NUM_THREADS="1",
        )
        try:
            proc = subprocess.run(
                [sys.executable, "-B", "-m", "runtime.replay", "--worker", "baseline"],
                cwd=PROJECT_ROOT,
                input=json.dumps(options),
                text=True,
                capture_output=True,
                env=env,
                timeout=45,
            )
            if proc.returncode:
                return {
                    "status": "unavailable",
                    "needed": ["核对镜像报文与本地回放版本的兼容性"],
                }
            report = json.loads((target / "baseline/summary.json").read_bytes())
            if any(s.get("truncated") for s in report["sources"]) or not report["ingested_records"]:
                return {
                    "status": "unavailable",
                    "needed": ["完整且落在决策时刻之前的镜像报文"],
                }
            with (target / "baseline/decisions.jsonl").open() as records:
                for line in records:
                    d = json.loads(line)
                    if d.get("event") == "aitc.decision" and d.get("intersection_id") == road:
                        frame = d.get("formatted_plan") or {}
                        plan = (
                            {
                                "program": frame.get("programID"),
                                "greens": [p["duration"] for p in frame.get("phase", [])],
                            }
                            if d.get("status") == "published"
                            else None
                        )
                        historical = row.get("decision") or {}
                        return {
                            "status": "local_batch_replay",
                            "release_hint": row["version_hint"],
                            "decision_status": d["status"],
                            "published": plan,
                            "matches_historical_publication": (
                                plan == historical.get("published")
                                and d["status"] == historical.get("status")
                                if historical
                                else None
                            ),
                            "sources": ["tcp.jsonl", "http.jsonl"],
                            "scope": "同版本、隔离运行配置的对照。现场配置、经验及控制器执行须独立核实。",
                        }
        except subprocess.TimeoutExpired:
            return {
                "status": "unavailable",
                "needed": ["本批回放超过查询时限，请用独立离线回放"],
            }
        except (ValueError, KeyError, OSError):
            return {"status": "unavailable", "needed": ["有效镜像及完整的回放输出"]}
    return {"status": "unavailable", "needed": ["回放中该路口的决策记录"]}
