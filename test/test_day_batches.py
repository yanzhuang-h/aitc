"""模拟已通过包校验的索引，核对分段时钟、绑定、重启和缺证降级。"""
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from infra.logging import plan_fingerprint
from test.test_daily_logs import DAY
from tools.daily_logs import ZONE
from tools.day_batches import compare_history, select_batches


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

    def test_confirmed_activation_before_scorable_batch(self):
        self.point(10, B)
        self.batch("earlier", 11, B, skip="input")
        self.batch("selected", 21, B)
        activations = {}
        groups, gaps = select_batches(self.root, self.manifest, self.start + 20, self.start + 22,
                                      "selected", activations=activations)
        self.assertEqual(activations, {1: self.start + 11})
        self.assertFalse(gaps)
        self.assertEqual(groups[0]["batch_ids"], ["selected"])
        self.assertTrue(self.select(0, 20, "earlier")[1])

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

    def test_compare_separates_replay_permission_from_send_and_log_clock(self):
        name = self.batch("b1", 1)
        groups, _ = self.select()
        old = dict(id="100", programID=1)
        new = dict(id="100", programID=2)
        history = dict(event="aitc.decision", batch_id="b1", intersection_id="100", status="published",
                       candidate_legacy=[1], formatted_plan=old, fallback_reason=["legacy:blocked"],
                       request="/private/field-data")
        (self.root / name).write_text("INFO " + json.dumps(history) + "\n")
        send = dict(AITC_DECISION_BATCH_ID="b1", AITC_SYS_TS=self.start + 5, additional={"tlLogic": old})
        sent = dict(send, AITC_SOCKET_SENT_AT_MS=self.start * 1000 + 1200)
        path = self.root / f"{DAY}_send.txt"
        path.write_text("".join(json.dumps(r) + "\n" for r in (sent, send, dict(send, AITC_DECISION_BATCH_ID="b2"))))
        replay = dict(status="published", candidate_legacy=[2], formatted_plan=new, fallback_reason=[],
                      send_allowed=True, send_plan_sha256=plan_fingerprint(new))
        output = Path(self.enterContext(TemporaryDirectory())).resolve()
        folder = output / "0001/replay"
        folder.mkdir(parents=True)
        evidence = dict(historical_batch_id="b1", decision_time=self.start + 1, roads={"100": replay, "101": replay})
        (folder / "batch_evidence.jsonl").write_text(json.dumps(evidence) + "\n")
        stats = compare_history(self.root, groups + groups, output, path.name)
        self.assertEqual(stats["send_records"], 2)
        self.assertEqual(stats["compared"], 1)
        self.assertEqual(stats["missing_decisions"], 1)
        raw = (output / "history.jsonl").read_text()
        self.assertNotIn("/private", raw)
        record, missing = map(json.loads, raw.splitlines())
        self.assertEqual(record["batch_id"], "b1")
        self.assertEqual(record["historical"]["plan_sha256"], plan_fingerprint(old))
        self.assertTrue(record["historical_plan_matches_send"])
        self.assertIsNone(record["historical"]["send_allowed"])
        self.assertIn("send_allowed", record["unknown"])
        self.assertTrue(record["replay"]["send_allowed"])
        self.assertCountEqual(record["differences"], ["candidate_sha256", "plan_sha256", "fallback_reason",
                                                       "actual_send_plan"])
        self.assertEqual(record["actual_send"][0]["first"], self.start + 1.2)
        self.assertEqual(record["actual_send"][1]["basis"], "AITC_SYS_TS")
        self.assertIsNone(missing["actual_send"])
        self.assertIsNone(missing["historical"])
        self.assertFalse(list(output.glob("*.sqlite")))

    def test_compare_rejects_conflicting_decisions_and_does_not_infer_send(self):
        name = self.batch("b1", 1)
        groups, _ = self.select()
        records = [dict(event="aitc.decision", batch_id="b1", intersection_id="100", status=status)
                   for status in ("published", "withheld")]
        (self.root / name).write_text("".join("INFO " + json.dumps(r) + "\n" for r in records))
        output = Path(self.enterContext(TemporaryDirectory())).resolve()
        folder = output / "0001/replay"
        folder.mkdir(parents=True)
        evidence = dict(historical_batch_id="b1", decision_time=self.start + 1, roads={"100": records[0]})
        (folder / "batch_evidence.jsonl").write_text(json.dumps(evidence) + "\n")
        stats = compare_history(self.root, groups, output, None)
        self.assertEqual(stats["conflicting_decisions"], 1)
        result = json.loads((output / "history.jsonl").read_bytes())
        self.assertIsNone(result["historical"])
        self.assertIsNone(result["actual_send"])
