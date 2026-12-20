"""通州试点的只读协调输入。批次内收集单口结果，完成后一次发布。"""

from __future__ import annotations

from collections import deque
from copy import deepcopy
from hashlib import sha256
import json
import math
from threading import Lock

from lib.controller_timetable import effective_period_bounds, reference_period_at
from lib.control_functions.global_processors.phase_adapter import phase_bounds


def _stage_feedback(buckets, captured_at_ms, max_age_ms):
    # 外层桶以接收时间分组。窗口和去重都按信号机的毫秒时间判断。
    samples = set()
    for rows in buckets.values():
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            stamp = str(row.get("time", ""))
            stage = str(row.get("curStageNo", "")).strip()
            if not (stamp.isascii() and stamp.isdecimal() and len(stamp) == 13):
                continue
            if stage != "-1" and not (stage.isascii() and stage.isdecimal()):
                continue
            timestamp = int(stamp)
            if timestamp <= captured_at_ms:
                program = str(row.get("stagePlanNo") or "").strip()
                samples.add((timestamp, stage, program))
    history = [
        {"observed_at_ms": ts, "stage_no": stage, "program": program or None}
        for ts, stage, program in sorted(samples)
    ]
    status = "missing"
    if history:
        latest = history[-1]["observed_at_ms"]
        # 与绿波建议的有效期一致，恰好到期的灯态不能继续参与协调。
        status = "stale" if captured_at_ms - latest >= max_age_ms else "observed"
        if status == "observed" and history[-1]["stage_no"] == "-1":
            status = "unknown_stage"
        if sum(ts == latest for ts, _, _ in samples) > 1:
            status = "conflicting"
    return {"status": status, "history": history}


class CorridorBatch:
    """每个批次独有。阶段次序来自已经选定的单口方案。"""

    def __init__(self, batch_id, captured_at_ms, roads, extend_map, max_age_ms):
        self.batch_id = batch_id
        self.captured_at_ms = captured_at_ms
        self.finals = []  # 仅保存本批走廊成员在人工调整前后的记录，供发布后核对。
        self.roads = {
            road: {"candidate": None, "candidate_status": "missing",
                   "feedback": _stage_feedback(extend_map.get(road, {}), captured_at_ms, max_age_ms)}
            for road in roads
        }

    def observe(self, road, plan, report, programs, static_programs, timestamp):
        entry = self.roads[road]
        permission = report.get("flow_dispatch") or {}
        mode = permission.get("mode")
        if not report.get("success") or plan is None or mode not in (
                "reference", "observed_flow", "phase_service", "configured"):
            entry["candidate_status"] = permission.get("reason") or "unverified"
            return
        try:
            program = permission["program"]
            state = programs[program]
            names, lows, highs = phase_bounds(state)
            if str(plan[9]) != program or names != permission["phases"]:
                raise ValueError("candidate layout mismatch")
            slot = permission.get("platform_schedule")
            period = reference_period_at(state, len(names), timestamp, program, slot) or {}
            lows, highs = effective_period_bounds(lows, highs, static_programs.get(program),
                                                  period.get("min_phase_times"))
            if period.get("mode") == "reference" and mode != "configured":
                lows = highs = period["phase_times"]
            stages = slot["stage_numbers"] if slot and slot["program"] == program else [None] * len(names)
            bounds = [
                {"phase": name, "stage_no": stage, "min_green_s": math.ceil(low), "max_green_s": math.floor(high)}
                for name, stage, low, high in zip(names, stages, lows, highs, strict=True)
            ]
            config = {"program": program, "stages": bounds, "max_total_green_s": period.get("max_total_green")}
            version = sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
            entry["candidate"] = {**config, "config_version": version, "mode": mode,
                                  "valid_until_s": permission["valid_until"],
                                  "stages": [dict(stage, green_s=plan[i]) for i, stage in enumerate(bounds)]}
            entry["candidate_status"] = "available"
        except (IndexError, KeyError, TypeError, ValueError, OverflowError):
            entry["candidate_status"] = "unverified_bounds"


class CorridorInputs:
    """保留所选走廊的近期批次。read 指定编号时只返回该批次的副本。"""

    def __init__(self, roads, max_age_seconds, history_size):
        self.roads = tuple(roads)
        if not self.roads or len(set(self.roads)) != len(self.roads):
            raise ValueError("走廊需要有序且唯一的路口编号")
        if type(max_age_seconds) is not int or max_age_seconds <= 0:
            raise ValueError("灯态有效秒数必须为正整数")
        self._max_age_ms = max_age_seconds * 1000
        self._history = deque(maxlen=history_size)
        self._lock = Lock()

    def begin(self, batch_id, captured_at_ms, extend_map):
        return CorridorBatch(batch_id, captured_at_ms, self.roads, extend_map, self._max_age_ms)

    def publish(self, batch):
        snapshot = {"batch_id": batch.batch_id, "captured_at_ms": batch.captured_at_ms,
                    "roads": deepcopy(batch.roads)}
        with self._lock:
            self._history.append(snapshot)

    def read(self, batch_id=None):
        with self._lock:
            record = next((row for row in reversed(self._history)
                           if batch_id is None or row["batch_id"] == batch_id), None)
        return deepcopy(record)
