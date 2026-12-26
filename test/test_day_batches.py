"""模拟已通过包校验的索引，核对分段时钟、绑定、重启和缺证降级。"""
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from test.test_daily_logs import DAY
from tools.daily_logs import ZONE
from tools.day_batches import select_batches


A, B, E1, E2 = (key * 64 for key in "ab12")


class DayBatchTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.start = int(datetime.fromisoformat(DAY).replace(tzinfo=ZONE).timestamp())
        self.manifest = dict(day=DAY, files={}, timeline=[], boot_ids=[])
        self.point(0)

    def point(self, seconds, config=A, experience=E1, boot="one"):
        self.manifest["timeline"].append(dict(at_ns=(self.start + seconds) * 10**9,
            boot_id=boot, config_id=config, experience_id=experience, commit=f"code-{boot}"))
        if boot not in self.manifest["boot_ids"]:
            self.manifest["boot_ids"].append(boot)
        self.manifest["files"][f"config_versions/{config}/manifest.json"] = {}
        self.manifest["files"][f"experience_history/{experience}/manifest.json"] = {}

    def batch(self, identity, seconds, config=A, experience=E1, boot="one", part="", skip=None):
        name = f"server_logs/{boot}/{part}server.log.{DAY}"
        self.manifest["files"][name] = {}
        file = self.root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        clock = datetime.fromtimestamp(self.start + seconds, ZONE)
        records = {
            "config": f"aitc.config_batch batch_id={identity} config_snapshot_id={config} experience_id={experience}",
            "input": json.dumps(dict(event="aitc.decision_batch", schema_version=1, batch_id=identity)),
            "decision": json.dumps(dict(event="aitc.decision", trace_id="r1", batch_id=identity)),
            "other": json.dumps(dict(batch_id=identity, event="aitc.decision", trace_id="r2")),
        }
        with file.open("a", encoding="utf-8") as stream:
            for kind, row in records.items():
                if kind != skip:
                    stream.write(f"{clock:%Y-%m-%d %H:%M:%S},{clock.microsecond // 1000:03d} - INFO - aitc - {row}\n")
        return name

    def select(self, start=0, end=60, batch=None):
        return select_batches(self.root, self.manifest, self.start + start, self.start + end, batch)

    def test_rollback_restart_same_clock_and_parts(self):
        self.point(10, B)
        self.point(20)
        self.point(30, A, E2, "two")
        first = self.batch("z", 0)
        second = self.batch("a", 0, part="part2/")
        self.batch("changed", 10, B, part="part2/")
        self.batch("back", 20, part="part2/")
        last = self.batch("new", 30, A, E2, "two")
        groups, gaps = self.select()
        self.assertEqual(gaps, [])
        self.assertEqual([g["batch_ids"] for g in groups], [["z", "a"], ["changed"], ["back"], ["new"]])
        self.assertEqual(groups[0]["server_files"], [first, second])
        self.assertEqual(groups[-1]["server_files"], [last])
        self.assertEqual(groups[-1]["experience_id"], E2)
        self.assertEqual(groups[-1]["commit"], "code-two")
        self.assertEqual(groups[-1]["decision_times"], [self.start + 30])
        self.assertEqual(self.select(10, 20), ([groups[1]], []))
        self.assertEqual(self.select(batch="back"), ([groups[2]], []))

    def test_ineligible_batches_are_not_reassigned(self):
        self.batch("good", 0)
        self.batch("wrong", 1, B)
        self.batch("unbound", 2, skip="config")
        self.batch("missing", 3, skip="input")
        self.batch("dup", 4)
        self.batch("dup", 4)
        self.batch("later", 5)
        groups, gaps = self.select()
        self.assertEqual([g["batch_ids"] for g in groups], [["good"], ["later"]])
        for bad in ("wrong", "unbound", "missing", "dup"):
            self.assertTrue(any(bad in gap for gap in gaps))
        self.assertEqual(self.select(batch="unknown")[0], [])
        del self.manifest["files"][f"config_versions/{A}/manifest.json"]
        self.assertEqual(self.select()[0], [])
        with self.assertRaises(ValueError):
            self.select(-1)

    def test_subsecond_window_and_cross_boot_conflict(self):
        self.point(30, boot="two")
        self.batch("left", 0.123)
        self.batch("right", 0.124)
        self.batch("shared", 1)
        self.batch("shared", 30, boot="two")
        groups, gaps = self.select(0.123, 0.124)
        self.assertEqual(gaps, [])
        self.assertEqual(groups[0]["batch_ids"], ["left"])
        self.assertEqual(groups[0]["decision_times"], [self.start + 0.123])
        groups, gaps = self.select(batch="shared")
        self.assertEqual(groups, [])
        self.assertIn("跨启动段", gaps[0])
