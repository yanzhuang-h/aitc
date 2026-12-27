"""两个同日核准版本，历史缺证和宿主污染。只使用隔离的合成数据。"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from app import paths, run_history
from lib import decision_materials as materials
from lib.data_ANS.experience_layout import Layout
from lib.fine_turn_reference import approved_slot
from test.day_fixture import make_day, ROAD
from tools import daily_export, daily_logs, replay_day


def _profile(version, green):
    bucket = {"phase_times": [green, 35], "review_note": "/private/not-for-replay"}
    return {"status": "approved", "version": version, "roads": {ROAD: {"sig": {"08:00": bucket}}}}


class ApprovedBaselineArchiveTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.path = self.root / "approved.json"
        self.enterContext(patch.object(paths, "DATA_ROOT", self.root))
        self.enterContext(patch.dict(os.environ, AITC_CONFIG_ROOT=str(self.root / "config"),
                                     AITC_APPROVED_FINE_TURN_PATH=str(self.path)))
        self.enterContext(patch.object(run_history, "experience_id", return_value="e" * 64))

    @staticmethod
    def slot(minute="08:12", signature="sig"):
        period = {"start": "00:00", "end": "24:00", "phase_times": [45,35]}
        return approved_slot(ROAD, period, minute, signature, [25,25], [90,90], period, "off_peak")

    def test_fixed_material_inside_batch_changes_on_next_batch_only(self):
        self.path.write_text(json.dumps(_profile("first", 52)))
        with materials.freeze_materials():
            first = materials.current_id(None)
            self.path.write_text(json.dumps(_profile("second", 54)))
            self.assertEqual(self.slot()["phase_times"], [52, 35])
            self.assertEqual(self.slot("08:30")["phase_times"], [45, 35])
            self.assertEqual(self.slot(signature="new-layout")["phase_times"], [45, 35])
        with materials.freeze_materials():
            second = materials.current_id(None)
            self.assertEqual(self.slot()["phase_times"], [54, 35])
        self.assertNotEqual(first, second)
        self.assertNotIn("review_note", json.dumps(daily_logs.decision_materials(self.root, first)))
        with self.assertRaises(ValueError):
            daily_logs.decision_materials(self.root, "../approved.json")
        with patch.dict(os.environ, AITC_APPROVED_FINE_TURN_PATH=""), materials.freeze_materials():
            self.assertEqual(materials.current_id(None), "disabled")
        (self.root / "decision_materials" / (first+".json")).write_text("{}")
        with self.assertRaises(ValueError):
            daily_logs.decision_materials(self.root, first)

    def test_unknown_is_not_disabled_or_a_host_fallback(self):
        with materials.freeze_materials():
            self.assertEqual(materials.current_id(None), "unknown")
            self.assertIn("baseline_issue", self.slot())
        with self.assertRaises(ValueError):
            replay_day._bind_materials(self.root, "unknown", self.root)
        self.assertFalse(replay_day._bind_materials(self.root, "legacy", self.root)[0]["comparable"])

    def test_day_command_binds_two_approved_versions_without_host_data(self):
        day, export = "2026-12-24", daily_export.export
        self.path.write_text(json.dumps(_profile("host", 89)))

        def inject(shared, date):
            with patch.object(paths, "DATA_ROOT", shared):
                a = materials._save(_profile("v1", 50), Layout())
                b = materials._save(_profile("v2", 52), Layout(since_ns={"1987654": 1}))
            path = shared / "server_logs" / "boot-1" / ("server.log." + date)
            lines = path.read_text().splitlines()
            for index, line in enumerate(lines):
                if "aitc.config_batch batch_id=" in line:
                    marker = a if line[11:19] < "08:00:50" else b
                    lines[index] = line + " context_id=" + marker
            path.write_text("\n".join(lines) + "\n")
            return export(shared, date)

        base, output = self.root / "daily", self.root / "out"
        with patch.object(daily_export, "export", side_effect=inject):
            make_day(base, day)
        command = [sys.executable, "-I", "-B", str(replay_day.ROOT / "tools/replay_day.py"), day,
                   "--base", str(base), "--road", ROAD, "--start", "08:00", "--end", "08:01",
                   "--output", str(output)]
        result = subprocess.run(command, cwd=self.root, capture_output=True, text=True, timeout=150)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr[-1000:]))
        report = json.loads((output / "report.json").read_bytes())
        segments = report["segments"]
        self.assertEqual([s["approved_context"]["version"] for s in segments], ["v1", "v2"])
        self.assertEqual(segments[0]["config_id"], segments[1]["config_id"])
        self.assertNotIn(str(self.path), json.dumps(report))
        for index, segment in enumerate(segments, 1):
            directory = output / f"{index:04d}"
            summary = json.loads((directory / "replay/summary.json").read_bytes())
            content = (directory / "state/approved_fine_turn.json").read_bytes()
            digest = hashlib.sha256(content).hexdigest()
            self.assertEqual(summary["configuration_files_at_start"]["approved_fine_turn.json"], digest)
            self.assertEqual(segment["approved_context"]["sha256"], digest)
            self.assertNotIn(b"host", content)
            row = json.loads((directory / "replay/batch_evidence.jsonl").read_bytes())
            self.assertIn(row["roads"][ROAD]["approved_lookup"]["status"], ("unmatched", "not_queried"))
        active = json.loads((output / "0002/state/config_versions/active.json").read_bytes())
        self.assertEqual(active["learning_layout"]["since_ns"], {"1987654": 1})
