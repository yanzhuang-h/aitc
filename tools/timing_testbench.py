"""Single-intersection test intake. Only timing fields are retained; no plans are sent."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import logging
import math
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest

from lib.cross_info_functions import CROSS_INFO_PATH
from runtime.capture import create_capture_servers


TIMING_SUITES = (
    "test.test_platform_flow_coverage", "test.test_platform_timetable", "test.test_phase_demand", "test.test_platform_entry",
    "lib.data_ANS.tests.test_phase_service", "lib.data_ANS.tests.test_flow_time_allocator",
    "test.test_timing_testbench",
)


FLOW_FIELDS = ("jtll_ddbh", "ts", "ycsb_cdbh", "ycsb_xsfx")
QUEUE_FIELDS = ("jtll_ddbh", "start_time")
LANE_FIELDS = ("ycsb_cdbh", "queue", "all", "downstream_blocked")
STAGE_FIELDS = (
    "CrossId", "time", "curStageNo", "curStageLen", "curStageRemainLen",
    "stageStartTime", "stageRunLen", "stagePlanNo",
)


SENSOR_CLOCK = {"flow": "ts", "queue": "start_time", "extend": "time", "stage": "time"}


def valid_sensor_clock(kind, payload):
    value = payload.get(SENSOR_CLOCK[kind])
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return False
    try:
        stamp = float(value)
    except (ValueError, OverflowError):
        return False
    return math.isfinite(stamp) and stamp > 0


def pick(data, fields):
    return {key: data[key] for key in fields if key in data}


class IntersectionFeed:
    def __init__(self, root, road_id, detectors, upstream_id=None):
        self.root = Path(root)
        self.road_id = str(road_id)
        self.detectors = {str(key) for key in detectors}
        self.upstream_id = str(upstream_id) if upstream_id is not None else self.road_id
        self.lock = threading.Lock()
        self.counts = Counter()
        self.last_report = None

    def select(self, row):
        if "ycsb_xsfx" in row or "car_nums" in row:
            if str(row.get("jtll_ddbh")) not in self.detectors:
                return "other_detector", None
            if "CrossId" in row and str(row["CrossId"]) not in (self.road_id, self.upstream_id):
                return "cross_mismatch", None
            if "ycsb_xsfx" in row:
                return "flow", pick(row, FLOW_FIELDS)
            lanes = row["car_nums"]
            if not isinstance(lanes, list) or any(not isinstance(lane, dict) for lane in lanes):
                return "invalid_queue", None
            return "queue", {**pick(row, QUEUE_FIELDS), "car_nums": [pick(lane, LANE_FIELDS) for lane in lanes]}
        if "curStageLen" in row or "curStageRemainLen" in row:
            if str(row.get("CrossId")) not in (self.road_id, self.upstream_id):
                return "other_intersection", None
            kind = "stage" if "curStageLen" in row else "extend"
            return kind, {**pick(row, STAGE_FIELDS), "CrossId": self.road_id}
        return "unsupported", None

    def append(self, source, raw):
        data = json.loads(raw)
        items = data if isinstance(data, list) else [data]
        if not items or any(not isinstance(row, dict) for row in items):
            raise ValueError("Expected an object or a nonempty array of objects")
        stamp = datetime.now(timezone.utc)
        lines = []
        counts = Counter()
        for row in items:
            kind, payload = self.select(row)
            if payload is not None and not valid_sensor_clock(kind, payload):
                counts["invalid_clock"] += 1
                continue
            counts[kind] += 1
            if payload is not None:
                record = {"received_at": stamp.isoformat(), "transport": source, "kind": kind, "payload": payload}
                if "AITC_SYS_TS" in row:
                    record["upstream_received_at"] = row["AITC_SYS_TS"]
                if kind in ("stage", "extend"):
                    record["source_cross_id"] = row["CrossId"]
                lines.append(json.dumps(record, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n")
        with self.lock:
            self.root.mkdir(mode=0o750, parents=True, exist_ok=True)
            if lines:
                name = stamp.strftime("capture-%Y-%m-%d.jsonl")
                with (self.root / name).open("a", encoding="utf-8") as stream:
                    stream.writelines(lines)
            self.counts.update(counts)
            now = time.monotonic()
            if self.last_report is None or now - self.last_report >= 10:
                status = {"road_id": self.road_id, "last_received_at": stamp.isoformat(),
                          "counts_since_start": dict(self.counts)}
                tmp = self.root / "status.tmp"
                tmp.write_text(json.dumps(status, indent=2) + "\n")
                os.replace(tmp, self.root / "status.json")
                self.last_report = now
        return len(lines)


def freeze(source, output, *, received_after=None, received_before=None):
    """Export a closed receive interval on the original sensor clock for runtime.replay."""
    if received_after and received_before and received_after >= received_before:
        raise ValueError("receive window end must follow its start")
    counts = Counter()
    source, output = Path(source), Path(output)
    with source.open(encoding="utf-8") as stream, tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=output.parent, prefix=".timing-input-", delete=False,
    ) as dest:
        try:
            for line in stream:
                if not line.endswith("\n"):
                    break  # a live writer can still be completing its last record
                row = json.loads(line)
                stamp = datetime.fromisoformat(row["received_at"])
                if (received_after and stamp < received_after) or (received_before and stamp >= received_before):
                    continue
                kind, payload = row["kind"], row["payload"]
                if not valid_sensor_clock(kind, payload):
                    raise ValueError(f"invalid {kind} sensor clock")
                # Unwrapped replay inputs use ts/start_time/time. Preserve the receiver clock in the capture.
                dest.write(json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n")
                counts[kind] += 1
            if not counts:
                raise ValueError("no timing inputs in selected window")
            dest.flush()
            os.link(dest.name, output)  # publish the complete fixture without replacing an existing one
        finally:
            Path(dest.name).unlink(missing_ok=True)
    return dict(counts)


def offset_datetime(text):
    value = datetime.fromisoformat(text)
    if value.utcoffset() is None:
        raise ValueError("include a time zone offset")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("regress", help="run the fixed timing and intake regression suites")
    serve = commands.add_parser("capture", help="listen on loopback for a mirrored feed")
    serve.add_argument("--road", required=True)
    serve.add_argument("--upstream-id")
    serve.add_argument("--output", required=True, type=Path)
    serve.add_argument("--tcp-port", type=int, default=65432)
    serve.add_argument("--http-port", type=int, default=18089)
    snap = commands.add_parser("freeze", help="prepare a sensor-clock input for runtime.replay")
    snap.add_argument("source", type=Path)
    snap.add_argument("output", type=Path)
    snap.add_argument("--received-after", type=offset_datetime)
    snap.add_argument("--received-before", type=offset_datetime)
    args = parser.parse_args()
    if args.command == "regress":
        suite = unittest.defaultTestLoader.loadTestsFromNames(TIMING_SUITES)
        if suite.countTestCases() < 50:
            parser.error("timing regression suite must contain at least 50 cases")
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        failures = len(result.failures) + len(result.errors) + len(result.unexpectedSuccesses)
        print(json.dumps({"run": result.testsRun, "failures": failures, "skipped": len(result.skipped)}))
        if not result.wasSuccessful() or result.testsRun - len(result.skipped) < 50:
            raise SystemExit(1)
        return
    if args.command == "freeze":
        print(json.dumps(freeze(args.source, args.output, received_after=args.received_after,
                                received_before=args.received_before), sort_keys=True))
        return
    with Path(CROSS_INFO_PATH).open(encoding="utf-8-sig") as stream:
        road = json.load(stream)[args.road]
    if not road.get("jtll_ddbh"):
        parser.error("intersection has no configured detector identifiers")
    feed = IntersectionFeed(args.output, args.road, road["jtll_ddbh"], args.upstream_id)
    tcp, http = create_capture_servers(feed, "127.0.0.1", args.tcp_port, args.http_port)
    worker = threading.Thread(target=http.serve_forever, daemon=True)
    worker.start()
    logging.warning("Timing test intake on loopback for intersection %s", args.road)
    try:
        tcp.serve_forever()
    finally:
        tcp.stopping.set()
        http.shutdown()
        tcp.server_close()
        http.server_close()
        worker.join()


if __name__ == "__main__":
    main()
