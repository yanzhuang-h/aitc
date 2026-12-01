from contextlib import nullcontext
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from runtime.replay import load_capture
from tools.timing_testbench import IntersectionFeed, freeze


class TimingTestbenchTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.feed = IntersectionFeed(self.root, "fixture-road", {"11", "12"}, "platform-id")
        self.flow = {"jtll_ddbh": 11, "ycsb_cdbh": "1", "ycsb_xsfx": "2B",
                     "ts": 1700000000123, "AITC_SYS_TS": 1700000005, "vehicle_plate": "ignored"}
        self.queue = {"jtll_ddbh": "12", "start_time": 1700000001000, "car_nums": [
            {"ycsb_cdbh": 1, "queue": 3, "all": 7, "downstream_blocked": False, "extra": "ignored"},
            {"ycsb_cdbh": 2, "queue": 0, "all": 0},
        ]}
        self.extend = {"CrossId": "platform-id", "curStageNo": 2, "curStageRemainLen": 1,
                       "time": 1700000002000, "stagePlanNo": 3}

    def captured(self):
        path, = self.root.glob("capture-*.jsonl")
        return path, [json.loads(line) for line in path.read_text().splitlines()]

    def test_scope_and_clock_are_preserved_without_vehicle_identifiers(self):
        received = self.feed.append("tcp", json.dumps([
            self.flow, self.queue, self.extend, {**self.flow, "jtll_ddbh": "platform-id"},
            {**self.flow, "CrossId": "different-road"},
            {**self.extend, "CrossId": "11"}, {"unknown": True},
        ]))
        self.assertEqual(received, 3)
        path, rows = self.captured()
        self.assertEqual([r["kind"] for r in rows], ["flow", "queue", "extend"])
        self.assertEqual(rows[0]["upstream_received_at"], self.flow["AITC_SYS_TS"])
        self.assertNotIn("ignored", path.read_text())
        self.assertEqual(rows[2]["source_cross_id"], "platform-id")
        self.assertEqual(rows[2]["payload"]["CrossId"], "fixture-road")
        self.assertIs(rows[1]["payload"]["car_nums"][0]["downstream_blocked"], False)
        self.assertNotIn("downstream_blocked", rows[1]["payload"]["car_nums"][1])

    def test_export_drives_real_replay_reader_on_sensor_time(self):
        self.feed.append("tcp", json.dumps([self.flow, self.queue]))
        self.feed.append("http", json.dumps(self.extend))
        path, rows = self.captured()
        self.assertEqual(rows[-1]["transport"], "http")
        output = self.root / "frozen.jsonl"
        self.assertEqual(freeze(path, output), {"flow": 1, "queue": 1, "extend": 1})
        records, report = load_capture(output, "tcp")
        self.assertEqual([r.received_at for r in records], [1700000000.123, 1700000001, 1700000002])
        self.assertEqual(report["timestamp_bases"], {"inferred:ts": 1, "inferred:start_time": 1, "inferred:time": 1})
        before = output.read_bytes()
        with self.assertRaises(FileExistsError):
            freeze(path, output)
        self.assertEqual(output.read_bytes(), before)

    def test_receive_window_selects_one_delivery_and_skips_partial_last_line(self):
        stamp = datetime(2026, 11, 30, tzinfo=timezone.utc)
        rows = [{"received_at": (stamp + timedelta(seconds=i)).isoformat(),
                 "kind": "queue", "payload": self.queue} for i in range(3)]
        source = self.root / "deliveries.jsonl"
        source.write_text("".join(json.dumps(r) + "\n" for r in rows) + '{"received')
        output = self.root / "selection.jsonl"
        self.assertEqual(freeze(source, output, received_after=stamp + timedelta(seconds=1),
                                received_before=stamp + timedelta(seconds=2)), {"queue": 1})
        self.assertEqual(len(output.read_text().splitlines()), 1)

    def test_invalid_data_and_empty_windows_cannot_publish_a_fixture(self):
        self.assertEqual(self.feed.append("tcp", json.dumps({**self.queue, "car_nums": ["invalid"]})), 0)
        self.assertFalse(list(self.root.glob("capture-*.jsonl")))
        self.assertEqual(self.feed.append("tcp", json.dumps([{**self.queue, "start_time": 0}, self.flow])), 1)
        path, rows = self.captured()
        self.assertEqual([r["kind"] for r in rows], ["flow"])
        self.assertEqual(self.feed.counts["invalid_clock"], 1)
        # Old or hand-supplied captures are checked again when frozen.
        rows[0]["payload"]["ts"] = 0
        path.write_text(json.dumps(rows[0]) + "\n")
        output = self.root / "fixture.jsonl"
        with self.assertRaises(ValueError):
            freeze(path, output)
        self.assertFalse(output.exists())
        with self.assertRaisesRegex(ValueError, "no timing inputs"):
            freeze(path, output, received_before=datetime(2000, 1, 1, tzinfo=timezone.utc))
        self.assertFalse(output.exists())

    def test_recent_input_uses_last_source_time_across_an_upstream_restart(self):
        from tools.timing_test_host import recent_inputs

        begin = datetime(2026, 1, 1, 23, 55, tzinfo=timezone.utc)
        end = begin + timedelta(minutes=10)
        first_source_second = 1700000000
        # The previous pass overlaps the new pass before progressing beyond its entire time window.
        arrivals = [(0, 5, "previous"), (1, 1800, "previous-end"), (5, 1, "first"),
                    (6, 4, "second"), (7, 3, "late"), (7, 4, "another-vehicle"), (8, 9, "last")]
        files = []
        for offset, source_offset, label in arrivals:
            when = begin + timedelta(minutes=offset)
            path = self.root / f"capture-{when:%Y-%m-%d}.jsonl"
            record = {"received_at": when.isoformat(), "kind": "flow",
                      "payload": {"ts": (first_source_second + source_offset) * 1000, "label": label}}
            with path.open("a") as out:
                out.write(json.dumps(record) + "\n")
            if path not in files:
                files.append(path)
        data = recent_inputs(files, begin, end, first_source_second + 9)
        self.assertEqual([row["label"] for row in data], ["first", "second", "late", "another-vehicle", "last"])

    def test_two_feed_checkpoints_can_consume_the_same_closed_frames(self):
        import logging
        from tools.timing_test_feed import deliver, read_batch

        self.feed.append("tcp", json.dumps([self.flow, self.queue]))
        capture, _ = self.captured()
        with capture.open("ab") as stream:
            stream.write(b'not-json\n{"payload":')
        # A partial line in the previous file must not be skipped during rotation.
        later = self.root / "capture-9999-01-01.jsonl"
        later.write_text(json.dumps({"payload": self.flow}) + "\n")
        initial = {"file": "", "offset": 0, "count": 0}
        all_rows = read_batch(self.root, initial)
        position = dict(initial)
        state = self.root / "position.json"
        received = []
        logger = logging.getLogger("aitc.test.checkpoint")
        for _ in range(3):
            with self.assertLogs(logger, level="WARNING") if position["count"] == 2 else nullcontext():
                deliver(read_batch(self.root, position, 1), received.append, state, position, logger)
        self.assertEqual(received, [entry[2] for entry in all_rows if entry[2] is not None])
        self.assertEqual(json.loads(state.read_text())["rejected"], 1)
        self.assertEqual(read_batch(self.root, position), [])
        with capture.open("a") as stream:
            stream.write('{"done":true}}\n')
        self.assertEqual(read_batch(self.root, position)[0][2], {"done": True})
        self.assertEqual(read_batch(self.root, initial, 1)[0][2], received[0])
