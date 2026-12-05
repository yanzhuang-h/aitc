"""测试平台共用输入、离线配时样本和按路口选发。"""
from __future__ import annotations

import argparse
from contextlib import nullcontext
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
from tools.timing_test_feed import input_payload


TIMING_SUITES = (
    "test.test_platform_flow_coverage", "test.test_platform_timetable", "test.test_phase_demand", "test.test_platform_entry",
    "lib.data_ANS.tests.test_phase_service", "lib.data_ANS.tests.test_flow_time_allocator",
    "test.test_timing_testbench", "test.test_timing_test_dispatch",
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


class LiveInput:
    """两版共用的原始输入缓冲。独立的回放样本只保留配时字段。"""
    def __init__(self, root, sample, *, flow_detector_aliases=None, use_flow_push_time=False):
        self.root = root
        self.sample = sample
        self.flow_detector_aliases = {} if flow_detector_aliases is None else flow_detector_aliases
        if not isinstance(self.flow_detector_aliases, dict) or not all(
            isinstance(key, str) and key.isascii() and key.isdigit() and
            isinstance(target, str) and target in sample.detectors
            for key, target in self.flow_detector_aliases.items()
        ):
            raise ValueError("test FLOW aliases must map detector IDs to the selected road")
        if type(use_flow_push_time) is not bool or (use_flow_push_time and not self.flow_detector_aliases):
            raise ValueError("using FLOW push time requires test detector aliases")
        self.use_flow_push_time = use_flow_push_time
        self.lock = threading.Lock()
        self.root.mkdir(mode=0o750, parents=True, exist_ok=True)
        self.current = max((p.name for p in root.glob("capture-*.jsonl")), default="")
        self.last_cleanup = None

    def prune_consumed(self):
        # 两条读取进度都越过文件后才回收。任一实例离线时保留它未读的输入。
        try:
            names = [json.loads((self.root / "positions" / lane / "cursor.json").read_text())["file"]
                     for lane in ("run", "dev")]
        except (OSError, ValueError, TypeError, KeyError):
            return
        if not all(isinstance(name, str) and Path(name).name == name and
                   name.startswith("capture-") and name.endswith(".jsonl") and
                   (self.root / name).is_file() for name in names):
            return
        boundary = min(names + [self.current])
        for path in self.root.glob("capture-*.jsonl"):
            if path.name < boundary:
                path.unlink(missing_ok=True)

    def flow_overrides(self, payload):
        changes = {}
        rows = payload if isinstance(payload, list) else [payload]
        for index, row in enumerate(rows):
            target = self.flow_detector_aliases.get(str(row.get("jtll_ddbh")))
            if target is None or "ycsb_xsfx" not in row:
                continue
            if str(row.get("CrossId", self.sample.road_id)) not in (self.sample.road_id, self.sample.upstream_id):
                continue
            fields = {"jtll_ddbh": target}
            if self.use_flow_push_time:
                # 合作方回放的推送时钟为毫秒。原始过车时钟始终保留在 payload 中。
                pushed = str(row.get("localTime", ""))
                if len(pushed) == 13 and pushed.isascii() and pushed.isdigit():
                    fields["ts"] = int(pushed)
            if "CrossId" in row:
                fields["CrossId"] = self.sample.road_id
            changes[str(index)] = fields
        return changes

    def append(self, source, raw):
        payload = json.loads(raw)
        if not isinstance(payload, (dict, list)):
            raise ValueError("Expected an object or an array")
        if isinstance(payload, list) and not all(isinstance(row, dict) for row in payload):
            valid = [row for row in payload if isinstance(row, dict)]
            logging.warning("live_input_invalid_rows count=%d", len(payload) - len(valid))
            if not valid:
                raise ValueError("No valid input rows")
            payload = valid
        with self.lock:
            now = datetime.now(timezone.utc)
            self.current = max(self.current, f"capture-{now:%Y-%m-%d}.jsonl")
            record = {"source": source, "received_at": now.isoformat(), "payload": payload}
            if source == "tcp" and self.flow_detector_aliases:
                changes = self.flow_overrides(payload)
                if changes:
                    record["test_flow_overrides"] = changes
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            clock = time.monotonic()
            if self.last_cleanup is None or clock - self.last_cleanup >= 3600:
                try:
                    self.prune_consumed()
                except OSError as exc:
                    logging.warning("live_input_cleanup_failed error=%s", type(exc).__name__)
                self.last_cleanup = clock
            with (self.root / self.current).open("a+b") as stream:
                if stream.tell():
                    stream.seek(-1, 2)
                    if stream.read(1) != b"\n":
                        stream.write(b"\n")
                stream.write(line.encode("utf-8") + b"\n")
            # 与共享输入保持同序，并发的 HTTP/TCP 采集不能交换样本顺序。
            try:
                selected = json.dumps(input_payload(record), ensure_ascii=False) if "test_flow_overrides" in record else raw
                self.sample.append(source, selected)
            except (OSError, ValueError, TypeError) as exc:
                logging.warning("Replay sample omitted: %s", type(exc).__name__)
        return len(payload) if isinstance(payload, list) else 1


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
    serve.add_argument("--output", required=True, type=Path, help="只含配时字段的回放样本目录")
    serve.add_argument("--live-input", type=Path, help="两版共用的原始输入缓冲目录")
    serve.add_argument("--dispatch-config", type=Path, help="两版的下发路口和本机 TCP 端口")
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
    if args.live_input and args.live_input.resolve() == args.output.resolve():
        parser.error("live input and exported replay samples need separate directories")
    if args.dispatch_config and not args.live_input:
        parser.error("live input is required for test dispatch")
    config = {}
    platform = None
    if args.dispatch_config:
        from tools.timing_test_dispatch import DispatchRoutes, LANES, PlatformConnections, forward_lane

        config = json.loads(args.dispatch_config.read_text())
        routes = DispatchRoutes(config)
        platform = PlatformConnections()
        logging.basicConfig(level=logging.INFO)
    writer = feed
    if args.live_input:
        writer = LiveInput(args.live_input, feed, flow_detector_aliases=config.get("flow_detector_aliases"),
                           use_flow_push_time=config.get("use_flow_push_time", False))
    tcp, http = create_capture_servers(writer, "127.0.0.1", args.tcp_port, args.http_port,
                                       tcp_session=platform.connected if platform else nullcontext)
    if platform is not None:
        for lane in LANES:
            threading.Thread(target=forward_lane, args=(routes, lane, tcp.stopping, platform), daemon=True).start()
    worker = threading.Thread(target=http.serve_forever, daemon=True)
    worker.start()
    logging.info("Timing test intake live=%s replay_sample_road=%s", bool(args.live_input), args.road)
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
