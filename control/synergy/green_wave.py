"""根据同批候选方案生成单向走廊的绿波建议。"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from math import isfinite
from typing import Any

from lib.control_functions.global_processors.phase_adapter import MINIMUM_TOTAL_GREEN_SECONDS


_SHANGHAI = timezone(timedelta(hours=8))
_FEEDBACK_UNAVAILABLE = {
    "missing": "feedback_missing",
    "stale": "feedback_stale",
    "conflicting": "feedback_conflicting",
    "unknown_stage": "feedback_stage_unknown",
}


@dataclass(frozen=True)
class GreenWaveRoad:
    road_id: str
    stage_index: int
    phase: str
    clearance_seconds: int
    travel_seconds: int


@dataclass(frozen=True)
class GreenWaveCorridor:
    corridor_id: str
    config_version: str
    roads: tuple[GreenWaveRoad, ...]
    enabled_periods: tuple[tuple[time, time], ...]
    enabled: bool = False
    max_feedback_age_seconds: int = 30
    arrival_lead_seconds: int = 5

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ValueError("走廊启用标志必须为布尔值")
        if self.enabled and not self.enabled_periods:
            raise ValueError("启用走廊必须指定有效时段")
        road_ids = {road.road_id for road in self.roads}
        if len(self.roads) < 2 or len(road_ids) != len(self.roads):
            raise ValueError("绿波走廊至少包含两个不同路口")
        if any(
            not road.road_id or not road.phase
            or not all(_nonnegative_integer(value) for value in (
                road.stage_index, road.clearance_seconds, road.travel_seconds,
            ))
            for road in self.roads
        ):
            raise ValueError("走廊路口、协调阶段、阶段间隔或行程时间无效")
        travel = tuple(road.travel_seconds for road in self.roads)
        if travel[0] != 0 or tuple(sorted(set(travel))) != travel:
            raise ValueError("累计行程时间必须从参考路口的 0 秒开始严格递增")
        if (
            not _nonnegative_integer(self.max_feedback_age_seconds)
            or self.max_feedback_age_seconds == 0
            or not _nonnegative_integer(self.arrival_lead_seconds)
        ):
            raise ValueError("灯态新鲜度或到达绿灯提前量无效")
        if not all(isinstance(value, str) and value.strip() for value in (self.corridor_id, self.config_version)):
            raise ValueError("走廊编号和配置版本不能为空")
        for start, end in self.enabled_periods:
            if start.tzinfo is not None or end.tzinfo is not None or start >= end:
                raise ValueError("启用时段须为同日的北京时间区间")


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


@dataclass(frozen=True)
class _RoadTiming:
    program: str
    config_version: str
    greens: tuple[int, ...]
    minimums: tuple[int, ...]
    maximums: tuple[int, ...]
    max_total_green: int
    valid_until_ms: int


def _nonnegative_integer(value: Any) -> bool:
    return type(value) is int and value >= 0


def stage_number(value: Any) -> str | None:
    if type(value) is int:
        value = str(value)
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return value.lstrip("0") or "0"
    return None


def _read_candidate(
    candidate: Mapping[str, Any], road: GreenWaveRoad | None,
) -> tuple[str, tuple[int, ...], tuple[int, ...], tuple[int, ...], int]:
    """读取候选并保留原阶段顺序，用位置与放行方向校验协调阶段。"""
    stages = candidate.get("stages")
    if not isinstance(stages, list) or not stages:
        raise ValueError("coordination_stage_unmapped" if road else "candidate_invalid")
    if road and not 0 <= road.stage_index < len(stages):
        raise ValueError("coordination_stage_unmapped")
    if road:
        selected = stages[road.stage_index]
        if not isinstance(selected, Mapping) or selected.get("phase") != road.phase:
            raise ValueError("coordination_stage_unmapped")

    greens, minimums, maximums = [], [], []
    for index, stage in enumerate(stages):
        if not isinstance(stage, Mapping):
            raise ValueError("candidate_invalid")
        green, lower, upper = (
            stage.get(key) for key in ("green_s", "min_green_s", "max_green_s")
        )
        if not all(_nonnegative_integer(value) for value in (green, lower, upper)):
            raise ValueError("candidate_invalid")
        if road and index == road.stage_index:
            lower = max(lower, 1)  # 协调阶段须有非空绿灯窗口。
        if not lower <= green <= upper:
            raise ValueError("candidate_invalid")
        greens.append(green)
        minimums.append(lower)
        maximums.append(upper)

    max_total = candidate.get("max_total_green_s")
    if max_total is None:
        max_total = sum(maximums)
    if not _nonnegative_integer(max_total) or sum(greens) > max_total:
        raise ValueError("candidate_invalid")
    program = candidate.get("program")
    if not isinstance(program, str) or not program:
        raise ValueError("candidate_invalid")
    return program, tuple(greens), tuple(minimums), tuple(maximums), max_total


def _read_timing(
    entry: Mapping[str, Any],
    road: GreenWaveRoad | None,
    captured_at_ms: int,
    evaluated_at_ms: int,
    max_feedback_age_seconds: int,
) -> _RoadTiming:
    candidate = entry.get("candidate")
    if entry.get("candidate_status") != "available" or not isinstance(candidate, Mapping):
        raise ValueError("candidate_missing")
    valid_until_s = candidate.get("valid_until_s")
    version = candidate.get("config_version")
    if (
        type(valid_until_s) not in (int, float)
        or not isinstance(version, str) or not version
    ):
        raise ValueError("candidate_invalid")
    expires_ms = valid_until_s * 1000
    if isinstance(expires_ms, float) and not isfinite(expires_ms):
        raise ValueError("candidate_invalid")
    candidate_until_ms = int(expires_ms)
    if candidate_until_ms <= evaluated_at_ms:
        raise ValueError("candidate_expired")
    program, greens, minimums, maximums, max_total_green = _read_candidate(candidate, road)

    feedback = entry.get("feedback")
    if not isinstance(feedback, Mapping):
        raise ValueError("feedback_missing")
    status = feedback.get("status")
    if status != "observed":
        reason = _FEEDBACK_UNAVAILABLE.get(status) if isinstance(status, str) else None
        raise ValueError(reason or "feedback_invalid")
    history = feedback.get("history")
    if not isinstance(history, list) or not history or not isinstance(history[-1], Mapping):
        raise ValueError("feedback_invalid")
    latest = history[-1]
    observed_at_ms = latest.get("observed_at_ms")
    if not _nonnegative_integer(observed_at_ms) or observed_at_ms > captured_at_ms:
        raise ValueError("feedback_invalid")
    feedback_until_ms = observed_at_ms + max_feedback_age_seconds * 1000
    if feedback_until_ms <= evaluated_at_ms:
        raise ValueError("feedback_stale")
    reported_program = latest.get("program")
    # 多套方案可复用阶段号，仅凭阶段不能证明切换已经完成。
    if not reported_program:
        raise ValueError("feedback_program_missing")
    if reported_program != program:
        raise ValueError("feedback_program_mismatch")
    reported_stage = stage_number(latest.get("stage_no"))
    if reported_stage is None:
        raise ValueError("feedback_stage_unknown")
    candidate_stages = {stage_number(stage.get("stage_no")) for stage in candidate["stages"]}
    candidate_stages.discard(None)
    if not candidate_stages:
        raise ValueError("feedback_stage_mapping_missing")
    if reported_stage not in candidate_stages:
        raise ValueError("feedback_stage_mismatch")

    return _RoadTiming(
        program, version, greens, minimums, maximums, max_total_green,
        min(candidate_until_ms, feedback_until_ms),
    )


def _allocate_greens(timing: _RoadTiming, stage_index: int, total: int) -> list[int]:
    """按候选阶段顺序用余量补足周期，优先保留协调阶段绿时。"""
    greens = list(timing.greens)
    delta = total - sum(greens)
    order = [index for index in range(len(greens)) if index != stage_index]
    for index in (*order, stage_index):
        change = max(timing.minimums[index] - greens[index], delta)
        change = min(timing.maximums[index] - greens[index], change)
        greens[index] += change
        delta -= change
    return greens


def _windows(start: int, length: int, cycle: int) -> list[tuple[int, int]]:
    """在一个周期内表示半开窗口，跨周期时分成首尾两段。"""
    end = start + length
    if end <= cycle:
        return [(start, end)]
    return [(0, end - cycle), (start, cycle)]


def _intersect_periodic_windows(
    windows: list[tuple[int, int]], start: int, length: int, cycle: int,
) -> list[tuple[int, int]]:
    """将周期性绿灯窗口限制在已有的上游可出发区间内。"""
    if length == cycle:
        return windows
    intersections = []
    for left, right in windows:
        first = start + (left - start) // cycle * cycle
        for offset in range(first, right, cycle):
            lower, upper = max(left, offset), min(right, offset + length)
            if lower < upper:
                intersections.append((lower, upper))
    return intersections


def _bandwidth(windows: list[tuple[int, int]] | None, cycle: int | None) -> int | None:
    """绿波带宽是最长连续出发窗口的时长。"""
    if windows is None:
        return None
    longest = max((end - start for start, end in windows), default=0)
    # 只有共同周期才能把本轮末尾与下一轮开头连成一段。
    if len(windows) > 1 and windows[0][0] == 0 and windows[-1][1] == cycle:
        longest = max(longest, windows[0][1] + windows[-1][1] - windows[-1][0])
    return longest


def _arrival_light(
    arrival: int, start: int | None, length: int, cycle: int,
) -> str:
    if start is None:
        return "unknown"
    return "green" if (arrival - start) % cycle < length else "outside_green"


class GreenWaveController:
    """绿波控制：对成组路口做协调。"""

    def __init__(self, logger: logging.Logger | None = None) -> None:
        self.logger = logger or logging.getLogger("aitc.control.green_wave")

    def should_apply(self, cross_ids: list[str], context: dict[str, Any]) -> bool:
        """保留旧入口的默认禁用行为。"""
        return False

    def apply(self, plans: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """保留旧入口的单点方案传递行为。"""
        return dict(plans)

    def recommend(
        self,
        batch: Mapping[str, Any],
        corridor: GreenWaveCorridor,
        *,
        evaluated_at_ms: int | None = None,
        replay_start_seconds: Mapping[str, int] | None = None,
    ) -> dict[str, Any]:
        """计算走廊建议，窗口相对首口起绿时刻，包含左端点。

        回放默认使用批次时间。协调前起绿时刻由回放显式提供，单位为秒，
        相对同一回放时间原点。对照时以各自首口起绿为零点。
        """
        result = {
            "batch_id": batch.get("batch_id"),
            "corridor_id": corridor.corridor_id,
            "config_version": corridor.config_version,
            "status": "skipped",
            "valid_until_ms": None,
        }
        if not corridor.enabled:
            return {**result, "reason": "corridor_disabled"}
        captured_at_ms = batch.get("captured_at_ms")
        now_ms = captured_at_ms if evaluated_at_ms is None else evaluated_at_ms
        roads = batch.get("roads")
        if (
            not isinstance(result["batch_id"], str) or not result["batch_id"]
            or not _nonnegative_integer(captured_at_ms)
            or not _nonnegative_integer(now_ms) or now_ms < captured_at_ms
            or not isinstance(roads, Mapping)
        ):
            return {**result, "reason": "batch_invalid"}

        try:
            now = datetime.fromtimestamp(now_ms / 1000, tz=_SHANGHAI)
        except (OverflowError, OSError, ValueError):
            return {**result, "reason": "batch_invalid"}
        period_ends = [
            end for start, end in corridor.enabled_periods if start <= now.time() < end
        ]
        if not period_ends:
            return {**result, "reason": "outside_enabled_period"}
        period_until_ms = int(
            datetime.combine(now.date(), max(period_ends), tzinfo=_SHANGHAI).timestamp() * 1000
        )

        timings = []
        for road in corridor.roads:
            entry = roads.get(road.road_id)
            if not isinstance(entry, Mapping):
                return {**result, "reason": "candidate_missing", "road_id": road.road_id}
            try:
                timing = _read_timing(
                    entry, road, captured_at_ms, now_ms, corridor.max_feedback_age_seconds,
                )
            except ValueError as error:
                return {**result, "reason": str(error), "road_id": road.road_id}
            timings.append(timing)

        entries = list(zip(corridor.roads, timings))
        # 协调重分配也须保留单口链路的最小纯绿总时长，阶段下界之和可能更小。
        cycle_min = max(
            road.clearance_seconds + max(MINIMUM_TOTAL_GREEN_SECONDS, sum(timing.minimums))
            for road, timing in entries
        )
        cycle_max = min(
            road.clearance_seconds + min(sum(timing.maximums), timing.max_total_green)
            for road, timing in entries
        )
        if cycle_min > cycle_max:
            return {**result, "reason": "no_common_cycle"}
        reference = corridor.roads[0]
        reference_cycle = reference.clearance_seconds + sum(timings[0].greens)
        cycle = min(max(reference_cycle, cycle_min), cycle_max)
        valid_until_ms = min(period_until_ms, *(timing.valid_until_ms for timing in timings))

        road_results = {}
        departure_windows = [(0, cycle)]
        replay_starts = replay_start_seconds or {}
        before_reference_start = replay_starts.get(reference.road_id)
        before_common_cycle = reference_cycle
        before_departure_windows = [(0, timings[0].greens[reference.stage_index])]
        for road, timing in entries:
            index = road.stage_index
            travel = road.travel_seconds
            greens = _allocate_greens(timing, index, cycle - road.clearance_seconds)
            arrival_lead = min(corridor.arrival_lead_seconds, greens[index] - 1)
            start = (travel - arrival_lead) % cycle if road != reference else 0
            departure_windows = _intersect_periodic_windows(
                departure_windows, start - travel, greens[index], cycle,
            )

            before_cycle = road.clearance_seconds + sum(timing.greens)
            if before_cycle != reference_cycle:
                before_common_cycle = None
            before_start = replay_starts.get(road.road_id)
            if before_start is None or before_reference_start is None:
                before_start = None
                before_departure_windows = None
            else:
                before_start = (before_start - before_reference_start) % before_cycle
                if before_departure_windows is not None:
                    before_departure_windows = _intersect_periodic_windows(
                        before_departure_windows, before_start - travel,
                        timing.greens[index], before_cycle,
                    )
            road_results[road.road_id] = {
                "program": timing.program,
                "config_version": timing.config_version,
                "coordination_stage_index": index,
                "travel_seconds": travel,
                "stage_greens_seconds": greens,
                "green_start_seconds": start,
                "green_windows_seconds": _windows(start, greens[index], cycle),
                "arrival_light": _arrival_light(travel, start, greens[index], cycle),
                "before": {
                    "cycle_seconds": before_cycle,
                    "stage_greens_seconds": list(timing.greens),
                    "green_start_seconds": before_start,
                    "green_windows_seconds": (
                        _windows(before_start, timing.greens[index], before_cycle)
                        if before_start is not None else None
                    ),
                    "arrival_light": _arrival_light(
                        travel, before_start, timing.greens[index], before_cycle,
                    ),
                },
            }

        return {
            **result,
            "status": "recommended",
            "reason": "green_band_found",
            "valid_until_ms": valid_until_ms,
            "reference_road_id": reference.road_id,
            "common_cycle_seconds": cycle,
            "departure_windows_seconds": departure_windows,
            "bandwidth_seconds": _bandwidth(departure_windows, cycle),
            "before_departure_windows_seconds": before_departure_windows,
            "before_bandwidth_seconds": _bandwidth(before_departure_windows, before_common_cycle),
            "roads": road_results,
        }
