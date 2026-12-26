"""日期索引只读输入，窗口闭区间与同秒稳定顺序。"""
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from runtime.day_inputs import build_index, iter_records, parse_row


DAY = "2026-12-24"
START = int(datetime.fromisoformat(DAY + "T00:00:00+08:00").timestamp())


def write(folder, kind, *rows):
    folder.mkdir(parents=True, exist_ok=True)
    name = f"flow_time_allocator_{DAY}.jsonl" if kind == "shadow" else f"{DAY}_{kind}.txt"
    path = folder / name
    path.write_bytes(b"".join(row if isinstance(row, bytes) else json.dumps(row).encode() + b"\n" for row in rows))
    return path


class DayIndexTest(TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = folder / "source"
        self.dest = folder / "work/inputs.sqlite"

    def test_common_parser_and_array_errors(self):
        stamp = DAY + "T00:00:02+08:00"
        wrapped = {"received_at": stamp, "source": "http", "payload": {"AITC_SYS_TS": 42, "ts": 4}}
        item = parse_row(json.dumps(wrapped), "http")[0]
        self.assertEqual((item.received_at, item.timestamp_basis, item.payload),
                         (START + 2, "received_at", wrapped["payload"]))
        with self.assertRaises(ValueError):
            parse_row(json.dumps(wrapped), "tcp")
        with self.assertRaises(ValueError):
            parse_row(json.dumps([{"ts": START}, {"ts": False}]), "tcp")

    def test_stable_order_and_separate_send_shadow(self):
        source = self.root / DAY
        flow = write(source, "flow", {"ts": START * 1000 + 2000, "label": "late"},
                     [{"AITC_SYS_TS": START, "label": "private-label-1", "ts": 0},
                      {"AITC_SYS_TS": START, "label": "second"}],
                     {"AITC_SYS_TS": START - 1}, {"AITC_SYS_TS": START + 86400},
                     {"no_stamp": True}, b'{"ts":')
        write(source, "extend", {"AITC_SYS_TS": START, "label": "third"})
        write(source, "radar", {"AITC_SYS_TS": START, "label": "fourth"})
        write(source, "send", {"AITC_SYS_TS": START + 86400,
                               "AITC_SOCKET_SENT_AT_MS": START * 1000 + 1000}, b"{")
        write(source, "shadow", {"observed_at": DAY + "T01:00:00+08:00"}, b"{")
        write(self.root / "12.23", "queue", {"AITC_SYS_TS": START})
        report = build_index(self.root, DAY, self.dest, None)
        self.assertEqual(report["loaded_records"], 5)
        self.assertIn("queue", report["missing"])
        self.assertEqual(report["send"]["last_received_at"], START + 1)
        self.assertEqual(report["send"]["invalid_lines"], 1)
        self.assertEqual(report["shadow"]["invalid_lines"], 1)
        first = report["sources"][0]
        self.assertEqual(first["inferred_records"], 1)
        self.assertEqual(first["backwards"], 1)
        self.assertEqual(first["outside_day"], 2)
        self.assertEqual(first["missing_timestamps"], 1)
        self.assertEqual(first["invalid_line_numbers_first_20"], [5, 6])
        self.assertEqual(first["sha256"], sha256(flow.read_bytes()).hexdigest())
        self.assertNotIn("private-label-1", json.dumps(report))
        self.assertNotIn(b"private-label-1", self.dest.read_bytes())
        rows = list(iter_records(self.dest, START, START + 2))
        self.assertEqual([r.payload["label"] for r in rows],
                         ["private-label-1", "second", "third", "fourth", "late"])
        self.assertEqual(rows[3].source, "http")
        self.assertEqual(rows[0].payload["ts"], 0)
        self.assertEqual(rows[-1].timestamp_basis, "inferred:ts")
        self.assertEqual(list(iter_records(self.dest, START, START)), rows[:4])
        self.assertEqual(list(iter_records(self.dest, START + 1, START + 1)), [])

    def test_legacy_locations_and_no_10000_row_limit(self):
        folder = self.root / "12.24/logs_data/flow"
        path = write(folder, "flow", (json.dumps({"AITC_SYS_TS": START}) + "\n").encode() * 10001)
        info = build_index(self.root, DAY, self.dest, None)
        self.assertFalse(info["truncated"])
        self.assertEqual(info["loaded_records"], 10001)
        self.assertEqual(sum(1 for _ in iter_records(self.dest, START, START)), 10001)
        path.write_text("{}")
        with self.assertRaises(ValueError):
            list(iter_records(self.dest, START, START))

    def test_manifest_whitelist_and_failed_hash_leave_no_index(self):
        path = write(self.root, "flow", {"AITC_SYS_TS": START})
        write(self.root, "extend", {"AITC_SYS_TS": START})
        meta = {"sha256": "0" * 64, "size": path.stat().st_size}
        manifest = {"day": DAY, "files": {path.name: meta}}
        with self.assertRaises(ValueError):
            build_index(self.root, DAY, self.dest, manifest)
        self.assertFalse(self.dest.exists())
        meta["sha256"] = sha256(path.read_bytes()).hexdigest()
        report = build_index(self.root, DAY, self.dest, manifest)
        self.assertEqual(report["loaded_records"], 1)
        self.assertIn("extend", report["missing"])

    def test_never_follow_symlink_or_write_into_source(self):
        path = write(self.root, "flow", {"AITC_SYS_TS": START})
        with self.assertRaises(ValueError):
            build_index(self.root, DAY, self.root / "new.db", None)
        (self.root / f"{DAY}_extend.txt").symlink_to(path)
        with self.assertRaises(ValueError):
            build_index(self.root, DAY, self.dest, None)
        self.assertFalse(self.dest.exists())
