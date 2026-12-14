"""按同批单口候选离线对照绿波建议。仅读取快照和走廊文件，结果输出到标准输出。"""

import argparse
from datetime import time
import json
from pathlib import Path
import sys

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from control.dispatch.coordination_shadow import arbitrate_shadow
from control.synergy.green_wave import GreenWaveController, GreenWaveCorridor, GreenWaveRoad


def load_corridor(path: Path) -> GreenWaveCorridor:
    config = json.loads(path.read_text(encoding="utf-8"))
    config["roads"] = tuple(GreenWaveRoad(**road) for road in config["roads"])
    if any(not isinstance(road.road_id, str) or not road.road_id.strip() for road in config["roads"]):
        raise ValueError("走廊的 road_id 必须是非空字符串")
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


def compare_batches(batches, corridors, *, arbitration=None, replay_starts=None):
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
        # 字典比较会把 true 和 1 当成相同的值。只在重复批次上比较序列化内容。
        previous = snapshots.setdefault(key, batch)
        if previous is not batch and json.dumps(previous, sort_keys=True) != json.dumps(batch, sort_keys=True):
            raise ValueError(f"批次 {key} 快照冲突，请核对输入")
    if not snapshots or not routes:
        raise ValueError("需要批次快照和走廊配置")

    if arbitration is not None and (
        not isinstance(arbitration, dict) or arbitration.keys() != snapshots.keys()
    ):
        raise ValueError("影子核对材料须与输入批次一一对应")
    if replay_starts is None:
        replay_starts = {}
    if not isinstance(replay_starts, dict) or replay_starts.keys() - snapshots.keys():
        raise ValueError("回放起绿时刻须按本次输入批次提供")
    for offsets in replay_starts.values():
        if not isinstance(offsets, dict) or any(type(value) is not int for value in offsets.values()):
            raise ValueError("每批回放起绿时刻须为按路口编号给出的整数秒")
    strategy = GreenWaveController()
    results = []
    for batch_id, batch in snapshots.items():
        recommendations = {
            key: strategy.recommend(batch, route, replay_start_seconds=replay_starts.get(batch_id))
            for key, route in routes.items()
        }
        if arbitration is None:
            results.extend(recommendations.values())
        else:
            results.append(arbitrate_shadow(batch, routes, recommendations, arbitration[batch_id]))
    mode = "offline" if arbitration is None else "shadow"
    return {"mode": mode, "read_only": True, "results": results}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corridor", action="append", type=Path, required=True, help="走廊文件，可重复")
    parser.add_argument("--arbitration", type=Path, help="总控离线核对的同批证据文件")
    parser.add_argument("--replay-starts", type=Path, help="按批次和路口提供的协调前起绿时刻（秒）")
    parser.add_argument("snapshots", nargs="+", type=Path, help="单批快照或按名称分组的快照文件")
    args = parser.parse_args(argv)
    try:
        corridors = [load_corridor(path) for path in args.corridor]
        arbitration = None
        if args.arbitration:
            arbitration = json.loads(args.arbitration.read_text(encoding="utf-8"))
            if not isinstance(arbitration, dict):
                raise ValueError("影子核对材料须按批次编号提供")
        replay_starts = None
        if args.replay_starts:
            replay_starts = json.loads(args.replay_starts.read_text(encoding="utf-8"))
            if not isinstance(replay_starts, dict):
                raise ValueError("回放起绿时刻须按本次输入批次提供")
        report = compare_batches(
            load_batches(args.snapshots), corridors,
            arbitration=arbitration, replay_starts=replay_starts,
        )
    except (OSError, ValueError, KeyError, TypeError) as error:
        message = str(error)
        parser.error(message if message.isprintable() else repr(message))
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
