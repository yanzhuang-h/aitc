"""DataHub 同批快照和绿波策略的离线联调。"""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import replace
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from control.synergy.green_wave import GreenWaveController
from datahub.coordination_input import CorridorInputs
from tools.compare_green_wave import compare_batches, load_batches, load_corridor, main


EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "tongzhou_coordination"


class CompareGreenWaveTest(TestCase):
    def setUp(self):
        self.route = load_corridor(EXAMPLES / "corridor.json")
        self.normal, self.missing = load_batches([EXAMPLES / "input.json"])

    def test_cli_compares_same_batch_and_keeps_missing_feedback_unknown(self):
        output = io.StringIO()
        with redirect_stdout(output):
            main(["--corridor", str(EXAMPLES / "corridor.json"), str(EXAMPLES / "input.json")])
        report = json.loads(output.getvalue())
        self.assertTrue(report["read_only"])
        self.assertEqual(report["mode"], "offline")
        normal, missing = report["results"]
        self.assertEqual((normal["batch_id"], normal["common_cycle_seconds"]), ("normal", 90))
        self.assertEqual(normal["departure_windows_seconds"], [[0, 36]])
        road = normal["roads"]["B"]
        self.assertEqual(road["before"]["stage_greens_seconds"], [41, 35])
        self.assertEqual(road["stage_greens_seconds"], [41, 37])
        self.assertEqual(road["before"]["arrival_light"], "unknown")
        self.assertEqual((missing["batch_id"], missing["reason"], missing["road_id"]),
                         ("missing_b", "feedback_missing", "B"))

    def test_once_per_pair_including_skips_without_mutating_inputs(self):
        batches = [self.normal, self.missing, deepcopy(self.normal), deepcopy(self.missing)]
        original = deepcopy(batches)
        routes = [self.route, replace(self.route, corridor_id="second"), self.route]
        with patch.object(GreenWaveController, "recommend", wraps=GreenWaveController().recommend) as run:
            results = compare_batches(batches, routes)["results"]
        self.assertEqual(run.call_count, 4)
        self.assertEqual([(r["batch_id"], r["corridor_id"]) for r in results],
                         [("normal", "example-abc"), ("normal", "second"),
                          ("missing_b", "example-abc"), ("missing_b", "second")])
        self.assertEqual(original, batches)

    def test_reject_conflicting_inputs_instead_of_reusing_stale_comparison(self):
        with self.assertRaisesRegex(ValueError, "快照冲突"):
            compare_batches([self.normal, dict(self.missing, batch_id="normal")], [self.route])
        with self.assertRaisesRegex(ValueError, "配置冲突"):
            compare_batches([self.normal], [self.route, replace(self.route, config_version="v2")])

    def test_duplicate_batch_preserves_json_types_but_ignores_key_order(self):
        self.normal["roads"]["A"]["candidate"]["stages"][0]["min_green_s"] = 1
        reordered = dict(reversed(self.normal.items()))
        result = compare_batches([self.normal, reordered], [self.route])
        self.assertEqual(len(result["results"]), 1)
        conflict = deepcopy(self.normal)
        conflict["roads"]["A"]["candidate"]["stages"][0]["min_green_s"] = True
        with self.assertRaisesRegex(ValueError, "快照冲突"):
            compare_batches([self.normal, conflict], [self.route])

    def test_reject_numeric_road_id_before_attempting_lookup(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "corridor.json"
        config = json.loads((EXAMPLES / "corridor.json").read_text(encoding="utf-8"))
        config["roads"][0]["road_id"] = 123
        path.write_text(json.dumps(config), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "road_id"):
            load_corridor(path)

    def test_cli_escapes_terminal_controls_in_conflict_errors(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "conflict.json"
        self.normal["batch_id"] = self.missing["batch_id"] = "bad\x1b[2J\nsecond-line"
        path.write_text(json.dumps({"a": self.normal, "b": self.missing}), encoding="utf-8")
        error = io.StringIO()
        with redirect_stderr(error), self.assertRaises(SystemExit) as exit_info:
            main(["--corridor", str(EXAMPLES / "corridor.json"), str(path)])
        self.assertEqual(exit_info.exception.code, 2)
        self.assertIn("快照冲突", error.getvalue())
        self.assertNotIn("\x1b", error.getvalue())
        self.assertNotIn("\nsecond-line", error.getvalue())

    def test_feedback_expires_at_exact_deadline_in_both_layers(self):
        captured = self.normal["captured_at_ms"]
        stream = CorridorInputs(["B"], self.route.max_feedback_age_seconds, 1)
        for age, status, reason in ((29999, "observed", "green_band_found"),
                                    (30000, "stale", "feedback_stale"),
                                    (30001, "stale", "feedback_stale")):
            with self.subTest(age=age):
                batch = stream.begin("normal", captured, {
                    "B": {1: [{"time": captured - age, "curStageNo": 1, "stagePlanNo": 2}]},
                })
                feedback = batch.roads["B"]["feedback"]
                self.assertEqual(feedback["status"], status)
                self.normal["roads"]["B"]["feedback"] = feedback
                result = compare_batches([self.normal], [self.route])["results"][0]
                self.assertEqual(result["reason"], reason)
                # 旧快照可能将边界灯态标为 observed，策略仍需独立检查有效期。
                feedback["status"] = "observed"
                self.assertEqual(GreenWaveController().recommend(self.normal, self.route)["reason"], reason)
