"""Source-timed, lane-level observations of the last two complete platform cycles."""
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from datetime import datetime
from math import isfinite
from typing import NamedTuple

from lib.data_ANS.cycle_quality import MAX_ADJACENT_STAGE_CHANGE_SECONDS
from lib.data_ANS.lane_policy import classify_lane_type, configured_movement_lane_policy
from lib.data_ANS.phase_definitions import PHASE_DIRECTION_MAP


# Stage numbers can include the change interval. Keep ten seconds of tail, as
# in the discharge audit; this reserve is not a measurement of yellow time.
CLEARANCE_SECONDS = 10
QUEUE_END_SECONDS = 3
FEEDBACK_MAX_AGE = 30


def _phase_lanes(config, name, camera_counts, releases):
    """Map required lanes and identify which passages belong to this release."""
    movements = PHASE_DIRECTION_MAP.get(name, ())
    lanes, idle_witnesses, pressure_witnesses = set(), set(), {}
    complete = True
    for approach in {m[0] for m in movements}:
        configured = config.get("LaneNo", {}).get(approach, {})
        if not isinstance(configured, dict):
            complete = False
            continue
        served = [movement for movement in movements if movement[0] == approach]
        indexes = set().union(*(configured_movement_lane_policy(config, m)["eligible"] for m in served))
        unique_camera = camera_counts[approach] == 1
        if not indexes or not unique_camera or any(classify_lane_type(t)["control"] == "unverified"
                                                   for t in configured.values()):
            complete = False
        only_release = (releases[approach] == 1 and
                        all(str(t).upper() in {"1A", "1B", "2A"} for t in configured.values()))
        for index in indexes:
            key = (approach, index)
            lanes.add(key)
            if not unique_camera:
                continue
            lane_type = str(configured.get(str(index), "")).upper()
            if lane_type in ("1A", "1B") or (lane_type == "2A" and len(served) == 2):
                idle_witnesses.add(key)
            if lane_type in ("1A", "1B"):
                # The approach FLOW map does not resolve different receiving
                # movements on mixed lanes. Use dedicated lanes for extension.
                pressure_witnesses[key] = approach + ("TL" if lane_type == "1A" else "")
            elif lane_type == "2A" and only_release:
                idle_witnesses.add(key)
    return lanes, idle_witnesses, pressure_witnesses, complete


def _source_rows(records, first, last):
    if isinstance(records, dict):
        for key, row in records.items():
            if str(key).isdecimal() and isinstance(row, dict):
                second = int(key)
                if first <= second <= last:
                    yield second, row


def _lane_value(vectors, approach, index):
    values = vectors.get(approach) if isinstance(vectors, dict) else None
    if isinstance(values, (list, tuple)) and index < len(values):
        value = values[index]
        if type(value) in (int, float) and isfinite(value):
            return value
    return 0


class _QueueSample(NamedTuple):
    second: int
    minimum: float
    maximum: float
    blocked_reported: bool
    clear_confirmed: bool


def _lane_events(flow_map, queue_map, lanes, first, last_source, now):
    passages, reports = defaultdict(list), defaultdict(list)
    for second, row in _source_rows(flow_map, first, last_source):
        for key in lanes:
            if _lane_value(row.get("pass"), *key) > 0:
                passages[key].append(second)
    for second, row in _source_rows(queue_map, first, now):
        for key in lanes:
            approach, index = key
            lane_report = row.get("lane_reports", {}).get(approach, {}).get(str(index))
            if lane_report is not None:
                reports[key].append(_QueueSample(second, *lane_report))
            elif "lane_reports" not in row:
                # Older snapshots have zero-filled vectors. Only positives
                # can be traced to a real QUEUE row.
                length = _lane_value(row.get("queue"), *key)
                if length > 0:
                    reports[key].append(_QueueSample(second, length, length, False, False))
    for seconds in passages.values():
        seconds.sort()
    for samples in reports.values():
        samples.sort(key=lambda sample: sample.second)
    return passages, reports


def _recent_overflow(overflow, now):
    # These keys identify detector sites, not each turn's receiving link.
    # A dated radar event or TCP warning vetoes use of spare green at the road.
    for key, event in (overflow.items() if isinstance(overflow, dict) else ()):
        if not str(key).startswith("overflow_") or not isinstance(event, dict):
            continue
        raw = str(event.get("createTime", ""))
        if not raw:
            continue
        if raw.isdecimal():  # normalized TCP OVERFLOW_WARNING source ts
            reported = int(raw)
        elif str(event.get("state")) == "1":
            try:
                reported = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S").timestamp()
            except ValueError:
                return True  # active alert with unknown age
        else:
            continue
        if reported > now - 600:  # active-event lifetime in process_overflow_events
            return True
    return False


def _stage_observations(runs, live, layout, passages, reports, blocked, now):
    lanes, idle_witnesses, pressure_witnesses, complete = layout
    longest = max(item["duration"] for item in runs)
    stage = {"idle_seconds": 0, "service_floor_seconds": longest, "stage_seconds": longest,
             "residual_queue": False, "receiving_clear": False}
    idle, floor = longest, 0
    deadlines = []
    queue_discharge = {}
    for lane in lanes:
        flow, queue = passages.get(lane, ()), reports.get(lane, ())
        blocked |= any(sample.blocked_reported for sample in queue)
        latest = queue[-1] if queue else None
        if latest and latest.maximum > 0 and (latest.second + FEEDBACK_MAX_AGE > now or latest.second >= runs[-1]["end"]):
            idle = 0
        residual, empty, discharging, queue_decreased = True, True, True, True
        for item in runs:
            start, end = item["start"], item["end"]
            tail_start = max(start, end - QUEUE_END_SECONDS + 1)
            q_tail = [sample for sample in queue if tail_start <= sample.second <= end]
            residual = residual and bool(q_tail) and q_tail[-1].minimum > 0
            # 两次实际放行中，同一专用车道的队列都明显消退，绿末仍有余队。
            queue_decreased = queue_decreased and bool(q_tail) and q_tail[-1].clear_confirmed and any(
                start <= sample.second < tail_start and sample.minimum > q_tail[-1].maximum
                for sample in queue
            )
            empty = empty and bool(q_tail) and all(sample.maximum == 0 for sample in q_tail)
            right = bisect_right(flow, end)
            if not right or flow[right - 1] < start:
                idle, discharging = 0, False
                continue
            last = flow[right - 1]
            if any(sample.maximum > 0 and min(last, tail_start) <= sample.second <= end for sample in queue):
                idle = 0
            idle = min(idle, end - last - CLEARANCE_SECONDS)
            floor = max(floor, last - start + 1 + CLEARANCE_SECONDS)
            tail_count = right - bisect_left(flow, max(start, end - CLEARANCE_SECONDS + 1))
            if end - last >= QUEUE_END_SECONDS or tail_count < 2 or not q_tail or not q_tail[-1].clear_confirmed:
                discharging = False
        stage["residual_queue"] |= residual
        if (lane in pressure_witnesses and residual and queue_decreased and live and latest
                and latest.minimum > 0 and latest.clear_confirmed
                and live["start"] <= latest.second <= live["end"]):
            deadline = latest.second + FEEDBACK_MAX_AGE
            if deadline > now:
                movement = pressure_witnesses[lane]
                queue_discharge[movement] = max(queue_discharge.get(movement, 0), deadline)
        # A later passage in the same release brackets the latest quiet tail.
        # Mixed turning lanes additionally need actual empty end-of-stage QUEUE.
        current = bisect_right(flow, live["end"]) if live else 0
        current_pass = flow[current - 1] if current and flow[current - 1] >= live["start"] else None
        if not empty and (lane not in idle_witnesses or current_pass is None):
            idle = 0
        # Positive observations must all belong to the SAME identifiable lane.
        # The other approach can be unobserved; any actual blockage still vetoes.
        if (lane in pressure_witnesses and residual and discharging and current_pass is not None
                and latest and latest.minimum > 0 and latest.clear_confirmed
                and live["start"] <= latest.second <= live["end"]
                and abs(current_pass - latest.second) <= CLEARANCE_SECONDS):
            deadline = min(current_pass, latest.second) + FEEDBACK_MAX_AGE
            if deadline > now:
                deadlines.append(deadline)
    if complete and lanes and idle > 0 and not blocked and not stage["residual_queue"]:
        stage.update(idle_seconds=idle, service_floor_seconds=floor)
    stage["receiving_clear"] = bool(deadlines) and not blocked
    if queue_discharge and not blocked:
        stage["queue_discharge_until"] = queue_discharge
    return stage, max(deadlines, default=now)


def observe_phase_service(layers, cycles, patterns, clock, config, flow_map, *, as_of, queue_map, overflow_map):
    """Use complete releases immediately preceding the current, matching cycle."""
    if len(cycles) < 2 or clock["timebase"]["timestamp_basis"] != "payload.time":
        return None
    previous, latest = cycles[-2:]
    pattern = latest["pattern"]
    before = previous["start_layer_index"] - 1
    if (previous["pattern"] != pattern or previous["end"] + 1 != latest["start"]
            or before < 0 or layers[before]["stage"] != pattern[-1]
            or previous["start"] <= clock.get("last_uncertain_stage_second", 0)
            or previous["start"] <= clock["timebase"].get("last_unplaced_received_second", 0)):
        return None
    suffix = layers[latest["end_layer_index"] + 1:]
    prefix = [layer["stage"] for layer in suffix]
    if not prefix or prefix != pattern[:len(prefix)]:
        return None
    if any(p != pattern and p[:len(prefix)] == prefix for p in patterns):
        return None
    names = [str(config["phase"].get(stage, "")).upper() for stage in pattern]
    movements = [frozenset(PHASE_DIRECTION_MAP.get(name, ())) for name in names]
    if not all(movements) or len(set(movements)) != len(names):
        return None
    now, last_source = int(as_of), layers[-1]["end"]
    runs = list(zip(previous["items"], latest["items"]))
    longest = [max(a["duration"], b["duration"]) for a, b in runs]
    if any(item["duration"] > limit + MAX_ADJACENT_STAGE_CHANGE_SECONDS for item, limit in zip(suffix, longest)):
        return None
    # Fresh source data is required to *make* a decision. A bounded reduction
    # supported by two completed releases can be used for at most one further
    # measured cycle. Neither the decision nor a resend renews its source time.
    if not 0 <= now - last_source < FEEDBACK_MAX_AGE or last_source > latest["end"] + sum(longest):
        return None
    cycle_seconds = min(cycle["end"] - cycle["start"] + 1 for cycle in (previous, latest))
    valid_until = last_source + cycle_seconds
    if now >= valid_until:
        return None
    camera_counts = Counter(config.get("jtll_ddbh", {}).values())
    releases = Counter(approach for stage in movements for approach in {m[0] for m in stage})
    layouts = [_phase_lanes(config, name, camera_counts, releases) for name in names]
    lanes = set().union(*(layout[0] for layout in layouts))
    passages, reports = _lane_events(flow_map, queue_map, lanes, previous["start"], last_source, now)
    blocked = _recent_overflow(overflow_map, now)
    stages = []
    for i, (pair, layout) in enumerate(zip(runs, layouts)):
        stage, deadline = _stage_observations(pair, suffix[i] if i < len(suffix) else None, layout,
                                             passages, reports, blocked, now)
        stages.append(stage)
        if stage["receiving_clear"]:
            # A batch permitting an extension needs all three live signals:
            # stage feedback, current residual queue and explicit receiving state.
            valid_until = min(valid_until, last_source + FEEDBACK_MAX_AGE, deadline)
    return {"phase_names": names, "stage_numbers": list(pattern), "stages": stages, "valid_until": valid_until}
