"""按同批单口候选离线对照绿波建议。仅读取快照和走廊文件，结果输出到标准输出。"""

import argparse
import json
from pathlib import Path
import sys

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from control.dispatch.coordination_shadow import arbitrate_shadow
from control.synergy.green_wave import GreenWaveController, load_corridor, stage_number


def load_batches(paths):
    for path in paths:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not data:
            raise ValueError(f"{path} 缺少批次快照")
        # 同时支持 CorridorInputs.read 的单批快照和 input.json 的具名样例集。
        yield from ([data] if "batch_id" in data else data.values())


def _execution_start(entry, execution, road, captured_at_ms, max_age_seconds):
    if not isinstance(execution, dict):
        raise ValueError("device_execution_missing")
    source = execution.get("source")
    if not isinstance(source, str) or not source.strip():
        raise ValueError("device_source_missing")
    candidate = entry.get("candidate")
    if not isinstance(candidate, dict) or not isinstance(candidate.get("stages"), list):
        raise ValueError("candidate_missing")
    stages = candidate["stages"]
    if not 0 <= road.stage_index < len(stages) or not all(isinstance(stage, dict) for stage in stages):
        raise ValueError("coordination_stage_unmapped")
    numbers = [stage_number(stage.get("stage_no")) for stage in stages]
    coordinated = numbers[road.stage_index]
    if None in numbers or numbers.count(coordinated) != 1:
        raise ValueError("coordination_stage_unmapped")
    observed_stages = execution.get("stage_numbers")
    expected_program = candidate.get("program")
    if (not isinstance(expected_program, str) or not expected_program
            or execution.get("program") != expected_program or not isinstance(observed_stages, list)
            or [stage_number(value) for value in observed_stages] != numbers
            or stage_number(execution.get("coordination_stage_no")) != coordinated):
        raise ValueError("device_plan_mismatch")
    # 现有策略的 before 来自单口候选。只有执行记录核实候选秒数后才认作实况基线。
    greens = [stage.get("green_s") for stage in stages]
    executed = execution.get("stage_greens_seconds")
    if (not isinstance(executed, list) or any(type(value) is not int or value < 0 for value in executed)
            or executed != greens):
        raise ValueError("device_green_times_unverified")
    cycle = execution.get("cycle_seconds")
    if type(cycle) is not int or cycle <= 0 or cycle != sum(executed) + road.clearance_seconds:
        raise ValueError("device_cycle_unverified")
    start, observed = execution.get("green_start_ms"), execution.get("observed_at_ms")
    if (type(start) is not int or type(observed) is not int or type(captured_at_ms) is not int
            or not 0 <= start <= observed <= captured_at_ms):
        raise ValueError("device_time_unverified")
    if (captured_at_ms - observed >= max_age_seconds * 1000
            or captured_at_ms - start >= cycle * 1000):
        raise ValueError("device_evidence_stale")

    feedback = entry.get("feedback")
    history = feedback.get("history") if isinstance(feedback, dict) else None
    green_end_ms = start + executed[road.stage_index] * 1000
    # 只核对已声明的绿窗。后续阶段的切换时刻还依赖各阶段间隔，合计间隔不足以反推。
    for sample in history if isinstance(history, list) else ():
        if not isinstance(sample, dict):
            continue
        stamp = sample.get("observed_at_ms")
        if type(stamp) is not int or not (start <= stamp < green_end_ms and stamp <= captured_at_ms):
            continue
        reported_stage = stage_number(sample.get("stage_no"))
        if reported_stage is not None and reported_stage != coordinated:
            raise ValueError("device_feedback_stage_conflict")
        program = sample.get("program")
        if program and program != expected_program:
            raise ValueError("device_feedback_program_conflict")
    return start


def _execution_starts(batch, corridor, evidence):
    if not isinstance(evidence, dict):
        return None, {"status": "unverified", "reason": "device_batch_missing"}
    if (evidence.get("captured_at_ms") != batch.get("captured_at_ms")
            or evidence.get("corridor_id") != corridor.corridor_id
            or evidence.get("config_version") != corridor.config_version
            or not isinstance(evidence.get("roads"), dict)):
        return None, {"status": "unverified", "reason": "device_batch_mismatch"}

    starts = {}
    issues = {}
    entries = batch.get("roads")
    if not isinstance(entries, dict):
        return None, {"status": "unverified", "reason": "candidate_missing"}
    for road in corridor.roads:
        entry = entries.get(road.road_id)
        try:
            starts[road.road_id] = _execution_start(
                entry if isinstance(entry, dict) else {},
                evidence["roads"].get(road.road_id), road, batch.get("captured_at_ms"),
                corridor.max_feedback_age_seconds,
            )
        except ValueError as error:
            issues[road.road_id] = str(error)
    if issues:
        return None, {"status": "unverified", "issues": issues}
    # 从同一原点换算至工具目前支持的整数秒，使用最近一秒。
    origin = min(starts.values())
    return ({road: (stamp - origin + 500) // 1000 for road, stamp in starts.items()},
            {"status": "verified", "offset_resolution_seconds": 1})


def compare_batches(batches, corridors, *, arbitration=None, replay_starts=None, execution_evidence=None):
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

    if execution_evidence is not None and (
        replay_starts is not None or len(routes) != 1 or not isinstance(execution_evidence, dict)
        or execution_evidence.keys() - snapshots.keys()
    ):
        raise ValueError("执行证据须按本次批次提供，只支持单条走廊，且与模拟起绿时刻互斥")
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
        recommendations = {}
        for key, route in routes.items():
            starts = replay_starts.get(batch_id)
            if execution_evidence is not None:
                starts, evidence = _execution_starts(batch, route, execution_evidence.get(batch_id))
            item = strategy.recommend(batch, route, replay_start_seconds=starts)
            if execution_evidence is not None:
                item["execution_evidence"] = evidence
            recommendations[key] = item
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
    parser.add_argument("--execution-evidence", type=Path, help="按批次提供经核对的设备执行记录，Unix 毫秒")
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
        execution = None
        if args.execution_evidence:
            execution = json.loads(args.execution_evidence.read_text(encoding="utf-8"))
            if not isinstance(execution, dict):
                raise ValueError("执行证据须按批次编号提供")
        report = compare_batches(
            load_batches(args.snapshots), corridors,
            arbitration=arbitration, replay_starts=replay_starts, execution_evidence=execution,
        )
    except (OSError, ValueError, KeyError, TypeError) as error:
        message = str(error)
        parser.error(message if message.isprintable() else repr(message))
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
