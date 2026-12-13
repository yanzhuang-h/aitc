"""按同批单口候选离线对照绿波建议。仅读取快照和走廊文件，结果输出到标准输出。"""

import argparse
from datetime import time
import json
from pathlib import Path
import sys

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from control.synergy.green_wave import GreenWaveController, GreenWaveCorridor, GreenWaveRoad


def load_corridor(path: Path) -> GreenWaveCorridor:
    config = json.loads(path.read_text(encoding="utf-8"))
    config["roads"] = tuple(GreenWaveRoad(**road) for road in config["roads"])
    config["enabled_periods"] = tuple(
        (time.fromisoformat(start), time.fromisoformat(end))
        for start, end in config["enabled_periods"]
    )
    return GreenWaveCorridor(**config)


def load_batches(paths):
    for path in paths:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not data:
            raise ValueError(f"{path} 缺少批次快照")
        # 同时支持 CorridorInputs.read 的单批快照和 input.json 的具名样例集。
        yield from ([data] if "batch_id" in data else data.values())


def compare_batches(batches, corridors):
    """每次对照只调用一次同一批次、同一走廊的推荐，禁止混合同编号的不同版本。"""
    routes = {}
    for corridor in corridors:
        key = corridor.corridor_id
        if routes.setdefault(key, corridor) != corridor:
            raise ValueError(f"走廊 {key} 配置冲突，请按版本分别复核")
    snapshots = {}
    for batch in batches:
        key = batch.get("batch_id") if isinstance(batch, dict) else None
        if not isinstance(key, str) or not key.strip():
            raise ValueError("快照缺少批次编号")
        if snapshots.setdefault(key, batch) != batch:
            raise ValueError(f"批次 {key} 快照冲突，请核对输入")
    if not snapshots or not routes:
        raise ValueError("需要批次快照和走廊配置")

    strategy = GreenWaveController()
    results = [
        strategy.recommend(batch, corridor)
        for batch in snapshots.values()
        for corridor in routes.values()
    ]
    return {"mode": "offline", "read_only": True, "results": results}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corridor", action="append", type=Path, required=True, help="走廊文件，可重复")
    parser.add_argument("snapshots", nargs="+", type=Path, help="单批快照或按名称分组的快照文件")
    args = parser.parse_args(argv)
    try:
        corridors = [load_corridor(path) for path in args.corridor]
        report = compare_batches(load_batches(args.snapshots), corridors)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.error(str(error))
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
