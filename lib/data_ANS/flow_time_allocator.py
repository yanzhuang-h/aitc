"""Independent runtime flow to green-time allocator.

This module deliberately does not modify or call ``cha1.py``.  It provides a
pure, inspectable table lookup plus a three-argument runtime adapter so the old
behavior can be compared against a lane-policy-aware implementation.
"""

from collections import Counter
import json

import math
from pathlib import Path

try:
    from lib.data_ANS.phase_definitions import PHASE_DIRECTION_MAP
    from lib.data_ANS.experience_reader import load_experience_table, runtime_experience_path
    from lib.data_ANS.cycle_quality import (
        MAX_ADJACENT_STAGE_CHANGE_SECONDS,
        compress_stage_layers,
        find_complete_cycles,
        group_consecutive_same_pattern_cycles,
        normalize_cycle_patterns,
        split_cycle_group_on_stage_change,
    )
    from lib.data_ANS.platform_phase_semantics import canonical_cross_config, canonical_programs
    from lib.data_ANS.lane_policy import (
        LANE_COUNT,
        configured_movement_lane_policy,
        policy_metadata,
    )
except ModuleNotFoundError:  # Supports direct execution from this directory.
    from phase_definitions import PHASE_DIRECTION_MAP
    from experience_reader import load_experience_table, runtime_experience_path
    from cycle_quality import (
        MAX_ADJACENT_STAGE_CHANGE_SECONDS,
        compress_stage_layers,
        find_complete_cycles,
        group_consecutive_same_pattern_cycles,
        normalize_cycle_patterns,
        split_cycle_group_on_stage_change,
    )
    from lane_policy import LANE_COUNT, configured_movement_lane_policy, policy_metadata
    from platform_phase_semantics import canonical_cross_config, canonical_programs


from lib.intersection_strategy import supports_online_experience_growth
from lib.road_groups import TONGZHOU
from lib.platform_timetable import observation_patterns, timetable_periods

DIRECTIONS = ("U", "D", "L", "R", "UTL", "DTL", "LTL", "RTL")
BASE_DIRECTIONS = ("U", "D", "L", "R")
DEFAULT_SATURATION_RATIO = 0.80
DEFAULT_MAX_GREEN_TIME = 150
DEFAULT_TARGET_FLOW_SECONDS = 600
DEFAULT_FULL_WINDOW_MIN_SECONDS = 570
DEFAULT_MAX_STAGE_GAP_SECONDS = 3
# 秒级窗口容许阶段观测时钟领先入库时钟一秒。
MAX_EXTEND_CLOCK_LEAD_SECONDS = 1
DEFAULT_SAFE_FALLBACK_GREEN_TIME = 30
# 运行参考用两个相邻稳定周期比较；学习入池仍要求三个完整稳定周期。
MIN_COLD_START_REFERENCE_CYCLES = 2

from app.paths import CROSS_INFO_PATH

LIB_DIR = Path(__file__).resolve().parents[1]
from app.paths import EXPERIENCE_POOL_DIR, ROAD_INFO_PATH
DEFAULT_EXPERIENCE_PATH = EXPERIENCE_POOL_DIR / "online_experience.json"
DEFAULT_CROSS_INFO_PATH = CROSS_INFO_PATH



def _normalize_vector(vector):
    if not isinstance(vector, (list, tuple)) or not 1 <= len(vector) <= LANE_COUNT:
        raise ValueError(
            f"flow vector must contain between 1 and {LANE_COUNT} lanes"
        )
    result = []
    for value in vector:
        if isinstance(value, bool):
            raise ValueError("flow values must be integers")
        number = int(value)
        if number < 0 or number != value:
            raise ValueError("flow values must be non-negative integers")
        result.append(number)
    return result + [0] * (LANE_COUNT - len(result))


def _add_vector(target, direction, vector):
    if direction not in DIRECTIONS:
        return False
    values = _normalize_vector(vector)
    for index, value in enumerate(values):
        target[direction][index] += value
    return True


def aggregate_10min_flow(flow_input):
    """Normalize direct vectors or the server's timestamp -> ``pass`` map.

    Legacy buckets have seven slots. Configured higher lanes can extend a
    bucket to LANE_COUNT. Right padding preserves the original lane indexes.
    """
    if not isinstance(flow_input, dict):
        raise TypeError("10-minute flow input must be a dictionary")

    result = {direction: [0] * LANE_COUNT for direction in DIRECTIONS}
    stats = Counter()
    directions_seen = set()
    direct_vector_seen = False

    for direction in DIRECTIONS:
        if direction in flow_input and isinstance(flow_input[direction], (list, tuple)):
            _add_vector(result, direction, flow_input[direction])
            direct_vector_seen = True
            directions_seen.add(direction)
            stats["direct_direction_vectors"] += 1

    if direct_vector_seen:
        stats["input_mode"] = "direction_vectors"
        stats["directions_seen"] = sorted(directions_seen)
        return result, dict(stats)

    for record in flow_input.values():
        if not isinstance(record, dict):
            stats["ignored_non_mapping_record"] += 1
            continue
        pass_map = record.get("pass")
        if not isinstance(pass_map, dict):
            stats["ignored_record_without_pass"] += 1
            continue
        for direction, vector in pass_map.items():
            if _add_vector(result, str(direction), vector):
                directions_seen.add(str(direction))
                stats["pass_direction_vectors"] += 1
            else:
                stats["ignored_invalid_direction"] += 1
    stats["input_mode"] = "timestamp_pass_map"
    stats["directions_seen"] = sorted(directions_seen)
    return result, dict(stats)


def _active_direction_set(active_directions):
    if active_directions is None:
        return set(DIRECTIONS)
    if isinstance(active_directions, dict):
        return {
            str(direction)
            for direction, enabled in active_directions.items()
            if enabled and str(direction) in DIRECTIONS
        }
    return {
        str(direction)
        for direction in active_directions
        if str(direction) in DIRECTIONS
    }


def _direction_flow(flow_vectors, direction, directions_seen):
    if direction.endswith("TL") and direction not in directions_seen:
        return flow_vectors.get(direction[0], [0] * LANE_COUNT)
    return flow_vectors.get(direction, [0] * LANE_COUNT)


def _table_points(direction_table, min_green_time, max_green_time):
    points = []
    if not isinstance(direction_table, dict):
        return points
    for raw_time, raw_vector in direction_table.items():
        try:
            green_time = int(raw_time)
            vector = _normalize_vector(raw_vector)
        except (TypeError, ValueError):
            continue
        if min_green_time <= green_time <= max_green_time:
            points.append((green_time, vector))
    return sorted(points, key=lambda item: item[0])


def _flow_directions(flow_vectors, cross_config, directions_seen):
    """Return controlled movements with positive demand in the flow window."""
    active = set()
    for direction in DIRECTIONS:
        lane_indexes = configured_movement_lane_policy(
            cross_config,
            direction,
            LANE_COUNT,
        )["eligible"]
        if not lane_indexes:
            continue
        vector = _direction_flow(flow_vectors, direction, directions_seen)
        if sum(vector[index] for index in lane_indexes) > 0:
            active.add(direction)
    return active


def _capacity_points(road_id, movement, points, lanes, masks):
    """同一档必须能和受控车道的总需求比较。旧表无覆盖记录时，零槽不能证明已采样。"""
    result = []
    for seconds, vector in points:
        if not any(vector[i] > 0 for i in lanes):
            continue
        if road_id in TONGZHOU:
            key = f"{road_id}/{movement}/{seconds}"
            if key in masks:
                if not all(i in masks[key] for i in lanes):
                    continue
            elif not all(vector[i] > 0 for i in lanes):
                continue
        result.append((seconds, vector))
    return result


def _fallback_green_time(
    road_table,
    direction,
    min_green_time,
    max_green_time,
    safe_fallback_green_time,
    *,
    road_id,
    masks,
    capacity_config=None,
):
    """Find a bounded non-zero fallback when a direction has no table points."""
    def available_times(movement):
        points = _table_points(road_table.get(movement), min_green_time, max_green_time)
        if capacity_config is None:
            return [time for time, _ in points]
        # 借用时按出借方向本身的受控车道核验，直行和专左不能共用车道索引。
        lanes = configured_movement_lane_policy(capacity_config, movement)["eligible"]
        return [time for time, _ in _capacity_points(road_id, movement, points, lanes, masks)]

    related = direction[0] if direction.endswith("TL") else direction + "TL"
    related_times = available_times(related)
    if related_times:
        return related_times[-1], f"related_direction:{related}"

    road_max = max((t for d in road_table for t in available_times(d)), default=None)
    if road_max is not None:
        return road_max, "road_max_available_time"

    fallback = max(
        min_green_time,
        min(max_green_time, int(safe_fallback_green_time)),
    )
    return fallback, "safe_fallback_time"


def allocate_green_times(
    road_id,
    flow_10min,
    experience_table,
    cross_info,
    *,
    active_directions=None,
    seeded_point_lane_masks=None,
    saturation_ratio=DEFAULT_SATURATION_RATIO,
    left_turn_extra_seconds=0,
    safe_fallback_green_time=DEFAULT_SAFE_FALLBACK_GREEN_TIME,
    zero_demand_fallback=False,
    min_green_time=1,
    max_green_time=DEFAULT_MAX_GREEN_TIME,
):
    """Allocate one green time per direction from a 10-minute flow vector.

    ``experience_table`` is the road-level table with direction keys.  Capacity
    and demand are summed only over lanes classified as capacity-eligible by
    :mod:`lane_policy`; raw right-turn/unrestricted flow therefore cannot
    increase a controlled movement's requested green time.  Positive controlled
    flow always activates its movement, even when ``active_directions`` is
    incomplete.  Missing table points use a bounded, audited fallback instead
    of silently returning zero.

    零需求保底由平台阶段配时入口启用：没有更短经验点时保留既有安全时间，
    不因零计数借用其他方向的长经验，也不据此取消平台阶段。
    """
    saturation_ratio = float(saturation_ratio)
    if not 0 < saturation_ratio <= 1:
        raise ValueError("saturation_ratio must be in the interval (0, 1]")
    min_green_time = int(min_green_time)
    max_green_time = int(max_green_time)
    if min_green_time > max_green_time:
        raise ValueError("min_green_time cannot exceed max_green_time")

    road_id = str(road_id)
    online_road = supports_online_experience_growth(road_id)
    road_config = cross_info.get(road_id, {})
    road_table = experience_table.get(road_id, experience_table)
    if not isinstance(road_table, dict):
        raise TypeError("experience table road data must be a dictionary")

    flow_vectors, input_stats = aggregate_10min_flow(flow_10min)
    directions_seen = set(input_stats.get("directions_seen", []))
    active = _active_direction_set(active_directions)
    # Flow is authoritative for demand.  An imperfect caller-provided active
    # set or a malformed extend window must never zero a controlled movement
    # that has positive demand.
    active.update(_flow_directions(flow_vectors, road_config, directions_seen))
    times = {direction: 0 for direction in DIRECTIONS}
    decisions = {}
    masks = seeded_point_lane_masks or {}

    for direction in DIRECTIONS:
        selection = configured_movement_lane_policy(
            road_config,
            direction,
            LANE_COUNT,
        )
        lane_indexes = sorted(selection["eligible"])
        excluded_lanes = {
            str(lane): details["lane_type"]
            for lane, details in sorted(selection["excluded"].items())
        }
        decision = {
            "active": direction in active,
            "lane_indexes": lane_indexes,
            "excluded_non_capacity_lanes": excluded_lanes,
            "requested_flow": 0,
            "selected_green_time": 0,
            "table_green_time": 0,
            "capacity_at_selected_time": 0,
            "threshold_at_selected_time": 0.0,
            "status": "inactive",
        }
        if direction not in active:
            decisions[direction] = decision
            continue
        if not lane_indexes:
            fallback_time = max(
                min_green_time,
                min(max_green_time, int(safe_fallback_green_time)),
            )
            times[direction] = fallback_time
            decision.update({
                "selected_green_time": fallback_time,
                "table_green_time": fallback_time,
                "fallback_source": "safe_fallback_time",
                "status": "fallback_no_controlled_capacity_lanes",
            })
            decisions[direction] = decision
            continue

        vector = _direction_flow(flow_vectors, direction, directions_seen)
        requested_flow = sum(vector[index] for index in lane_indexes)
        decision["requested_flow"] = requested_flow
        points = _table_points(
            road_table.get(direction, {}),
            min_green_time,
            max_green_time,
        )
        decision["experience_point_count"] = len(points)
        capacities = [sum(vector[i] for i in lane_indexes) for _, vector in points]
        # 保护共放阶段与决定是否冷启动，都只看能用于本方向的正容量档。
        usable = _capacity_points(road_id, direction, points, lane_indexes, masks)
        decision["experience_profile"] = {
            "minimum_green_time": points[0][0] if points else None,
            "maximum_green_time": points[-1][0] if points else None,
            "positive_capacity_points": len(usable),
            "unverified_lane_points": sum(value > 0 for value in capacities) - len(usable),
            "maximum_capacity": max(capacities, default=0),
            "capacity_drop_count": sum(b < a for a, b in zip(capacities, capacities[1:])),
        }
        safe_time = max(
            min_green_time,
            min(max_green_time, int(safe_fallback_green_time)),
        )
        if zero_demand_fallback and requested_flow == 0 and (
            not points or points[0][0] > safe_time
        ):
            # 零计数不证明现场无车：保留既有保底，但不借其他方向的长经验。
            extra = max(0, int(left_turn_extra_seconds)) if direction.endswith("TL") else 0
            selected_time = min(max_green_time, safe_time + extra)
            times[direction] = selected_time
            decision.update({
                "selected_green_time": selected_time,
                "table_green_time": safe_time,
                "left_turn_extra_seconds": extra,
                "fallback_source": "safe_fallback_time",
                "status": "fallback_zero_controlled_demand",
            })
            decisions[direction] = decision
            continue

        # 保留完整统计供诊断。正需求只能使用当前车道上有容量的经验点，
        # 包括超出经验上限和借用其他方向时，避免沿用旧车道留下的最长秒数。
        require_capacity = online_road and requested_flow > 0
        if require_capacity:
            points = usable
        if not points:
            fallback_time, fallback_source = _fallback_green_time(
                road_table,
                direction,
                min_green_time,
                max_green_time,
                safe_fallback_green_time,
                road_id=road_id,
                masks=masks,
                capacity_config=road_config if require_capacity else None,
            )
            extra = int(left_turn_extra_seconds) if direction.endswith("TL") else 0
            selected_time = min(max_green_time, fallback_time + max(0, extra))
            times[direction] = selected_time
            decision.update({
                "selected_green_time": selected_time,
                "table_green_time": fallback_time,
                "left_turn_extra_seconds": extra,
                "fallback_source": fallback_source,
                "status": "fallback_missing_experience_points",
            })
            decisions[direction] = decision
            continue

        chosen_time, chosen_vector = points[-1]
        status = "over_capacity_at_max_time"
        for table_time, table_vector in points:
            capacity = sum(table_vector[index] for index in lane_indexes)
            threshold = capacity * saturation_ratio
            if threshold >= requested_flow:
                chosen_time = table_time
                chosen_vector = table_vector
                status = (
                    "zero_demand_minimum_time"
                    if requested_flow == 0
                    else "matched_capacity_threshold"
                )
                break

        capacity = sum(chosen_vector[index] for index in lane_indexes)
        threshold = capacity * saturation_ratio
        extra = int(left_turn_extra_seconds) if direction.endswith("TL") else 0
        selected_time = min(max_green_time, chosen_time + max(0, extra))
        times[direction] = selected_time
        decision.update({
            "selected_green_time": selected_time,
            "table_green_time": chosen_time,
            "capacity_at_selected_time": capacity,
            "selected_capacity_lane_vector": list(chosen_vector),
            "threshold_at_selected_time": round(threshold, 3),
            "left_turn_extra_seconds": extra,
            "status": status,
        })
        decisions[direction] = decision

    return {
        "road_id": road_id,
        "times": times,
        "direction_time_vector": [times[direction] for direction in DIRECTIONS],
        # cha1.py historically returns 10 positions; keep two reserved zeros
        # so callers can compare without reshaping the result.
        "time_vector": [times[direction] for direction in DIRECTIONS] + [0, 0],
        "flow_10min": flow_vectors,
        "active_directions": sorted(active),
        "saturation_ratio": saturation_ratio,
        "safe_fallback_green_time": int(safe_fallback_green_time),
        "input_stats": input_stats,
        "lane_policy": policy_metadata(),
        "decisions": decisions,
    }


def _load_json(path):
    with open(path, "r", encoding="utf-8") as file:
        return json.load(file)


def _timestamp_seconds(value):
    try:
        timestamp = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(timestamp) or timestamp <= 0:
        return None
    if timestamp > 10_000_000_000:
        timestamp /= 1000
    return int(timestamp)


def _normalized_stage(value):
    try:
        number = float(value)
        if isinstance(value, bool) or not math.isfinite(number) or not number.is_integer():
            return None
        return str(int(number))
    except (TypeError, ValueError, OverflowError):
        return None


def normalize_runtime_extend(
    road_id,
    extend_map_single_intersection,
    *,
    max_stage_gap_seconds=DEFAULT_MAX_STAGE_GAP_SECONDS,
    valid_stages=None,
    prefer_source_time=False,
    track_phase_service=False,
):
    """Convert Server ``extend`` records to one cleaned stage per second."""
    if not isinstance(extend_map_single_intersection, dict):
        raise TypeError("runtime extend input must be a dictionary")

    road_id = str(road_id)
    configured_stages = None if valid_stages is None else {str(stage) for stage in valid_stages}
    stage_candidates = {}
    invalid_stage_seconds = set()
    stats = Counter()
    observations = []
    stage_plans = {}
    event_seconds = set()
    timebase = {"timestamp_basis": "mapping_key",
                "comparison_time_field": "payload.time",
                "comparison_time_semantics": ("stage_observed_at" if prefer_source_time
                                              else "unverified_payload_timestamp"),
                "payload_scope": "matching_road_with_valid_mapping_key",
                "payload_time_valid_records": 0,
                "payload_time_missing_records": 0, "payload_time_invalid_records": 0,
                "key_minus_payload_time_min_seconds": None,
                "key_minus_payload_time_max_seconds": None}
    for raw_timestamp, raw_payload in extend_map_single_intersection.items():
        timestamp = _timestamp_seconds(raw_timestamp)
        if timestamp is None:
            stats["invalid_timestamp_records"] += 1
            continue
        payloads = raw_payload if isinstance(raw_payload, list) else [raw_payload]
        for payload in payloads:
            if not isinstance(payload, dict):
                stats["invalid_payload_records"] += 1
                continue
            payload_road_id = payload.get("CrossId")
            if payload_road_id is not None and str(payload_road_id) != road_id:
                stats["cross_id_mismatch_records"] += 1
                continue
            # 时间诊断覆盖本路口字典记录，不能因阶段字段损坏而隐去时间证据。
            event_time = payload.get("time")
            event_second = None
            if event_time is None:
                timebase["payload_time_missing_records"] += 1
            else:
                try:
                    event_second = None if isinstance(event_time, bool) else _timestamp_seconds(event_time)
                except OverflowError:
                    event_second = None
                if event_second is None:
                    timebase["payload_time_invalid_records"] += 1
                else:
                    timebase["payload_time_valid_records"] += 1
                    event_seconds.add(event_second)
                    difference = timestamp - event_second
                    for key, combine in (("key_minus_payload_time_min_seconds", min),
                                         ("key_minus_payload_time_max_seconds", max)):
                        previous = timebase[key]
                        timebase[key] = difference if previous is None else combine(previous, difference)
            observations.append((timestamp, event_second, payload))

    # 无源时间的旧报文沿用缓存键。有源时间时整窗使用同一时钟，缺失或超窗记录排除。
    use_source_time = prefer_source_time and bool(event_seconds or timebase["payload_time_invalid_records"])
    if use_source_time:
        timebase["timestamp_basis"] = "payload.time"
        timebase["payload_time_excluded_records"] = 0
        earliest_second = max(received for received, _, _ in observations) - DEFAULT_TARGET_FLOW_SECONDS
    for received_second, event_second, payload in observations:
        timestamp = received_second
        if use_source_time:
            if (event_second is None or event_second < earliest_second
                    or event_second > received_second + MAX_EXTEND_CLOCK_LEAD_SECONDS):
                timebase["payload_time_excluded_records"] += 1
                if track_phase_service and (event_second is None or event_second > received_second + MAX_EXTEND_CLOCK_LEAD_SECONDS):
                    timebase["last_unplaced_received_second"] = max(
                        received_second, timebase.get("last_unplaced_received_second", 0))
                continue
            timestamp = event_second
        if track_phase_service:
            plan = payload.get("stagePlanNo")
            if plan is not None and str(plan).strip() not in ("", "-1"):
                stage_plans.setdefault(timestamp, set()).add(str(plan).strip())
            if payload.get("CrossId") is None:
                stats["last_uncertain_stage_second"] = max(timestamp, stats["last_uncertain_stage_second"])
        stage = _normalized_stage(payload.get("curStageNo"))
        unconfigured = (stage is not None and stage != "-1"
                        and configured_stages is not None and stage not in configured_stages)
        if stage is None or unconfigured:
            if unconfigured:
                stats["unconfigured_stage_records"] += 1
            stats["invalid_stage_records"] += 1
            invalid_stage_seconds.add(timestamp)
            continue
        stage_candidates.setdefault(timestamp, set()).add(stage)
        stats["accepted_payload_records"] += 1

    last_plan = None
    for second, plans in sorted(stage_plans.items()):
        if len(plans) != 1 or (last_plan is not None and last_plan not in plans):
            stats["last_uncertain_stage_second"] = max(second, stats["last_uncertain_stage_second"])
        last_plan = next(iter(plans)) if len(plans) == 1 else None

    timebase["payload_time_observed_seconds"] = len(event_seconds)
    timebase["payload_time_span_seconds"] = max(event_seconds) - min(event_seconds) + 1 if event_seconds else 0
    if not stage_candidates:
        # 没有可用阶段时仅报告观测边界，不展开全空窗口。
        start = min(invalid_stage_seconds) if invalid_stage_seconds else None
        end = max(invalid_stage_seconds) if invalid_stage_seconds else None
        return {}, {
            **dict(stats),
            "timebase": timebase,
            "start": start,
            "end": end,
            "span_seconds": end - start + 1 if start is not None else 0,
            "observed_seconds": len(invalid_stage_seconds),
            "invalid_stage_seconds": len(invalid_stage_seconds),
            "valid_seconds": 0,
            "coverage_ratio": 0.0,
        }

    # 坏记录可保留正常十分钟窗的首尾，但不能将无关的远端时间展开进窗口。
    first_stage, last_stage = min(stage_candidates), max(stage_candidates)
    in_window_invalid = {
        timestamp for timestamp in invalid_stage_seconds
        if first_stage - DEFAULT_TARGET_FLOW_SECONDS <= timestamp
        <= last_stage + DEFAULT_TARGET_FLOW_SECONDS
    }
    stats["out_of_window_invalid_stage_seconds"] = len(invalid_stage_seconds - in_window_invalid)
    invalid_stage_seconds = in_window_invalid

    observed = {}
    conflict_seconds = set()
    for timestamp, candidates in stage_candidates.items():
        if len(candidates) == 1:
            observed[timestamp] = next(iter(candidates))
        else:
            observed[timestamp] = "-1"
            conflict_seconds.add(timestamp)

    # 无效阶段仍属于观测窗口，不能裁掉两端后把不完整输入当作完整短周期。
    timestamps = observed.keys() | invalid_stage_seconds
    start = min(timestamps)
    end = max(timestamps)
    cleaned = {}
    last_observed_timestamp = None
    last_valid_stage = None
    for timestamp in range(start, end + 1):
        if timestamp in conflict_seconds or timestamp in invalid_stage_seconds:
            cleaned[timestamp] = "-1"
            last_observed_timestamp = timestamp
            last_valid_stage = None
            stats["conflicting_seconds" if timestamp in conflict_seconds else "invalid_stage_seconds"] += 1
            continue
        if timestamp in observed:
            stage = observed[timestamp]
            last_observed_timestamp = timestamp
            if stage == "-1":
                if track_phase_service:
                    stats["last_uncertain_stage_second"] = max(timestamp, stats["last_uncertain_stage_second"])
                if last_valid_stage is None:
                    cleaned[timestamp] = "-1"
                    stats["unresolved_minus_one_seconds"] += 1
                else:
                    cleaned[timestamp] = last_valid_stage
                    stats["inherited_minus_one_seconds"] += 1
            else:
                cleaned[timestamp] = stage
                last_valid_stage = stage
            continue

        distance = (
            timestamp - last_observed_timestamp
            if last_observed_timestamp is not None
            else int(max_stage_gap_seconds) + 1
        )
        if distance <= int(max_stage_gap_seconds) and last_valid_stage is not None:
            cleaned[timestamp] = last_valid_stage
            stats["short_gap_filled_seconds"] += 1
        else:
            cleaned[timestamp] = "-1"
            last_valid_stage = None
            stats["long_gap_seconds"] += 1

    valid_seconds = sum(stage != "-1" for stage in cleaned.values())
    span_seconds = end - start + 1
    return cleaned, {
        **dict(stats),
        "timebase": timebase,
        "start": start,
        "end": end,
        "span_seconds": span_seconds,
        "observed_seconds": len(timestamps),
        "valid_seconds": valid_seconds,
        "coverage_ratio": round(valid_seconds / span_seconds, 6),
    }


def _select_complete_cycle_segment(layers, patterns, cycles):
    audit = {
        "configured_patterns": patterns,
        "complete_cycle_count": 0,
        "selected_cycle_count": 0,
        "stage_change_limit_seconds": MAX_ADJACENT_STAGE_CHANGE_SECONDS,
    }
    if not patterns:
        audit["status"] = "cycle_patterns_unconfigured"
        return [], audit
    if not layers:
        audit["status"] = "extend_data_empty"
        return [], audit

    audit["complete_cycle_count"] = len(cycles)
    groups = group_consecutive_same_pattern_cycles(cycles)
    segments = []
    stage_change_breaks = []
    for group in groups:
        split_segments, breaks = split_cycle_group_on_stage_change(
            group,
            max_change_seconds=MAX_ADJACENT_STAGE_CHANGE_SECONDS,
        )
        segments.extend(segment for segment in split_segments if segment)
        stage_change_breaks.extend(breaks)

    audit.update({
        "pattern_group_sizes": [len(group) for group in groups],
        "stable_segment_sizes": [len(segment) for segment in segments],
        "stage_change_break_count": len(stage_change_breaks),
    })
    if not segments:
        audit["status"] = "no_complete_stable_cycle"
        return [], audit

    def segment_key(segment):
        duration = int(segment[-1]["end"]) - int(segment[0]["start"]) + 1
        return duration, len(segment), int(segment[-1]["end"])

    selected = max(segments, key=segment_key)
    selected_start = int(selected[0]["start"])
    selected_end = int(selected[-1]["end"])
    audit.update({
        "status": "complete_cycle_segment_selected",
        "selected_cycle_count": len(selected),
        "selected_pattern": list(selected[0]["pattern"]),
        "selected_start": selected_start,
        "selected_end": selected_end,
        "selected_seconds": selected_end - selected_start + 1,
        "selected_cycle_durations": [
            int(cycle["end"]) - int(cycle["start"]) + 1
            for cycle in selected
        ],
    })
    return selected, audit


def _full_window_stage_issue(stage_map, cycle_audit):
    patterns = cycle_audit["configured_patterns"]
    if not patterns or cycle_audit["complete_cycle_count"]:
        return None
    observed_stages = set(stage_map.values()) - {"-1"}
    if len(observed_stages) == 1 and list(observed_stages) not in patterns:
        return "stage_feedback_stuck_on_one_stage"
    if observed_stages.difference(stage for pattern in patterns for stage in pattern):
        return "stage_feedback_outside_configured_cycles"
    return None


def _phase_active_directions(cross_config, stages):
    active = set()
    phase_map = cross_config.get("phase", {})
    for stage in stages:
        phase = phase_map.get(str(stage))
        if phase is None:
            continue
        active.update(PHASE_DIRECTION_MAP.get(str(phase).upper(), ()))
    return active


def _select_runtime_flow_records(flow_map, bounds=None):
    if not isinstance(flow_map, dict):
        raise TypeError("runtime flow input must be a dictionary")
    selected = {}
    stats = Counter()
    for raw_timestamp, record in flow_map.items():
        timestamp = _timestamp_seconds(raw_timestamp)
        if timestamp is None:
            stats["invalid_timestamp_records"] += 1
            continue
        stats["valid_timestamp_records"] += 1
        if bounds is not None and not bounds[0] <= timestamp <= bounds[1]:
            stats["outside_selected_interval_records"] += 1
            continue
        selected[raw_timestamp] = record
        stats["selected_records"] += 1
        stats["selected_first_timestamp"] = min(stats.get("selected_first_timestamp", timestamp), timestamp)
        stats["selected_last_timestamp"] = max(stats.get("selected_last_timestamp", timestamp), timestamp)
    return selected, dict(stats)


def _scale_flow_vectors(flow_vectors, factor):
    return {
        direction: [int(value * factor + 0.5) for value in vector]
        for direction, vector in flow_vectors.items()
    }


def allocate_from_runtime_data(
    road_id,
    flow_map_single_intersection,
    extend_map_single_intersection,
    *,
    experience_table=None,
    seeded_point_lane_masks=None,
    cross_info=None,
    road_info=None,
    saturation_ratio=DEFAULT_SATURATION_RATIO,
    left_turn_extra_seconds=0,
    safe_fallback_green_time=DEFAULT_SAFE_FALLBACK_GREEN_TIME,
    zero_demand_fallback=False,
    phase_service_inputs=None,
    target_flow_seconds=DEFAULT_TARGET_FLOW_SECONDS,
    full_window_min_seconds=DEFAULT_FULL_WINDOW_MIN_SECONDS,
    max_stage_gap_seconds=DEFAULT_MAX_STAGE_GAP_SECONDS,
    min_green_time=1,
    max_green_time=DEFAULT_MAX_GREEN_TIME,
):
    """Allocate time from the exact ``chuli_shuju(id, flow, extend)`` shape.

    A mature runtime cache is already a ten-minute flow window and is used as
    is.  During cache warm-up, the largest stable complete-cycle segment is
    used and its lane flows are projected to ten minutes.  If no complete
    configured cycle exists, raw partial flow is retained for comparison but
    the result is explicitly marked as not quality-passed. Online intersections
    also check a mature window for evidence of stuck or mismatched stages.
    """
    road_id = str(road_id)
    if experience_table is None:
        seeded_point_lane_masks = {}
        experience_table = load_experience_table(
            lane_masks_out=seeded_point_lane_masks,
            online_path=runtime_experience_path(DEFAULT_EXPERIENCE_PATH), road_id=road_id,
        )
    if cross_info is None:
        cross_info = _load_json(DEFAULT_CROSS_INFO_PATH)
    if road_id not in cross_info:
        raise KeyError(f"cross_info does not contain road {road_id}")
    if road_id not in experience_table:
        # 新路口尚未积累经验：用空表走 30 秒安全兜底，而不是让整个评估报错。
        experience_table = {road_id: {}}

    cross_config = canonical_cross_config(road_id, cross_info[road_id])
    cross_info = {**cross_info, road_id: cross_config}
    online_road = supports_online_experience_growth(road_id)
    stage_map, extend_stats = normalize_runtime_extend(
        road_id,
        extend_map_single_intersection,
        max_stage_gap_seconds=max_stage_gap_seconds,
        valid_stages=cross_config.get("phase", {}),
        prefer_source_time=online_road,
        track_phase_service=phase_service_inputs is not None,
    )
    layers = compress_stage_layers(stage_map)
    patterns = normalize_cycle_patterns(cross_config)
    if online_road and layers and extend_stats["timebase"]["timestamp_basis"] == "payload.time":
        patterns = observation_patterns(
            patterns, cross_config.get("phase", {}), timetable_periods(road_id),
            layers[0]["start"], layers[-1]["end"],
        )
    cycles = find_complete_cycles(layers, patterns, layers[0]["start"], layers[-1]["end"]) if layers else []
    selected_cycles, cycle_audit = _select_complete_cycle_segment(layers, patterns, cycles)

    target_flow_seconds = int(target_flow_seconds)
    full_window_min_seconds = int(full_window_min_seconds)
    extend_span_seconds = int(extend_stats.get("span_seconds", 0))
    selected_bounds = None
    normalization_factor = 1.0
    stage_feedback_issue = None
    if extend_span_seconds >= full_window_min_seconds:
        normalization_mode = "full_10min_window"
        quality_passed = extend_stats.get("coverage_ratio", 0.0) >= 0.90
        if online_road and quality_passed:
            stage_feedback_issue = _full_window_stage_issue(stage_map, cycle_audit)
            quality_passed = stage_feedback_issue is None
        active_stage_map = stage_map
    elif selected_cycles:
        selected_start = int(selected_cycles[0]["start"])
        selected_end = int(selected_cycles[-1]["end"])
        selected_bounds = (selected_start, selected_end)
        selected_seconds = selected_end - selected_start + 1
        normalization_factor = target_flow_seconds / selected_seconds
        normalization_mode = "complete_cycle_scaled_to_10min"
        quality_passed = True
        active_stage_map = {
            timestamp: stage
            for timestamp, stage in stage_map.items()
            if selected_start <= timestamp <= selected_end
        }
    else:
        normalization_mode = "partial_window_unscaled_no_complete_cycle"
        quality_passed = False
        active_stage_map = stage_map

    selected_flow, flow_selection_stats = _select_runtime_flow_records(
        flow_map_single_intersection,
        selected_bounds,
    )
    observed_vectors, observed_stats = aggregate_10min_flow(selected_flow)
    scaled_vectors = _scale_flow_vectors(observed_vectors, normalization_factor)
    directions_seen = observed_stats.get("directions_seen", [])
    allocator_input = {
        direction: scaled_vectors[direction]
        for direction in directions_seen
    }
    extend_directions = _phase_active_directions(
        cross_config, set(active_stage_map.values()) - {"-1"},
    )
    flow_directions = _flow_directions(
        scaled_vectors,
        cross_config,
        set(directions_seen),
    )
    # A bad or incomplete extend stream can remove stage evidence, but it
    # cannot remove a movement that has real controlled flow in this window.
    result = allocate_green_times(
        road_id,
        allocator_input,
        experience_table,
        cross_info,
        active_directions=extend_directions | flow_directions,
        seeded_point_lane_masks=seeded_point_lane_masks,
        saturation_ratio=saturation_ratio,
        left_turn_extra_seconds=left_turn_extra_seconds,
        safe_fallback_green_time=safe_fallback_green_time,
        zero_demand_fallback=zero_demand_fallback,
        min_green_time=min_green_time,
        max_green_time=max_green_time,
    )
    cold_start = {"status": "not_needed"}
    needs_capacity = any(
        decision.get("active") and decision.get("lane_indexes")
        and not decision.get("experience_profile", {}).get("positive_capacity_points", 0)
        for decision in result["decisions"].values()
    )
    if online_road and needs_capacity:
        if not quality_passed or len(selected_cycles) < MIN_COLD_START_REFERENCE_CYCLES:
            cold_start = {"status": "insufficient_stable_stage_feedback"}
        else:
            from lib.data_ANS.cold_start_timing import observed_cycle_fallback
            from lib.data_ANS.experience_reader import load_json_cached
            programs = (road_info if road_info is not None else load_json_cached(ROAD_INFO_PATH))
            updates, cold_start = observed_cycle_fallback(
                selected_cycles, cross_config, canonical_programs(road_id, programs.get(road_id, {})),
                {direction: _direction_flow(scaled_vectors, direction, set(directions_seen))
                 for direction in DIRECTIONS}, result["decisions"],
                min_green_time=min_green_time, max_green_time=max_green_time,
            )
            if updates:
                cold_start["base_direction_times"] = {direction: result["times"][direction] for direction in updates}
            for direction, green in updates.items():
                result["times"][direction] = green
                decision = result["decisions"][direction]
                decision.update({"status": "cold_start_observed_cycle",
                                 "selected_green_time": green, "table_green_time": 0,
                                 "fallback_source": "observed_cycle_flow_budget"})
            result["direction_time_vector"] = [result["times"][direction] for direction in DIRECTIONS]
            result["time_vector"] = result["direction_time_vector"] + [0, 0]
    result["runtime_input"] = {
        "cold_start": cold_start,
        "quality_passed": quality_passed,
        "normalization_mode": normalization_mode,
        "normalization_factor": round(normalization_factor, 6),
        "target_flow_seconds": target_flow_seconds,
        "selected_flow_start": selected_bounds[0] if selected_bounds else None,
        "selected_flow_end": selected_bounds[1] if selected_bounds else None,
        "observed_flow": observed_vectors,
        "flow_selection": flow_selection_stats,
        "flow_aggregation": observed_stats,
        "flow_directions": sorted(flow_directions),
        "extend_directions": sorted(extend_directions),
        "extend": extend_stats,
        "observed_stage_seconds": dict(Counter(stage_map.values())),
        "cycle": cycle_audit,
    }
    if phase_service_inputs is not None and quality_passed:
        from lib.data_ANS.phase_service import observe_phase_service
        service = observe_phase_service(layers, cycles, patterns, extend_stats, cross_config,
                                        flow_map_single_intersection, **phase_service_inputs)
        if service is not None:
            result["phase_service"] = service
    if stage_feedback_issue:
        result["runtime_input"]["stage_feedback_issue"] = stage_feedback_issue
    return result


def chuli_shuju_new(
    road_id,
    flow_map_single_intersection,
    extend_map_single_intersection,
    **kwargs,
):
    """Return only the legacy-compatible ten-position schedule vector."""
    return allocate_from_runtime_data(
        road_id,
        flow_map_single_intersection,
        extend_map_single_intersection,
        **kwargs,
    )["time_vector"]


def allocate_from_10min_flow(*args, **kwargs):
    """Readable alias for callers that describe the source data explicitly."""
    return allocate_green_times(*args, **kwargs)
