"""合成快照上的真实绿波、区域建议和同批只读仲裁。"""

from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from control.dispatch.scheduler import RegionScope, SynergyScheduler
from control.synergy.green_wave import GreenWaveController, load_corridor
from control.synergy.region import RegionController
from tools.compare_region import synthetic_cases


EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "tongzhou_coordination"


class RegionDispatchTests(TestCase):
    def setUp(self):
        self.scope, cases = synthetic_cases()
        self.batch = cases["normal"]
        self.now = self.batch["captured_at_ms"]
        self.region = RegionController()

    def review(self, wave):
        context = json.loads((EXAMPLES / "arbitration.json").read_text())["normal"]
        scheduler = SynergyScheduler(wave, region_controller=self.region)
        with patch("control.dispatch.scheduler._now_ms", return_value=self.now):
            return scheduler.review_batch(
                self.batch, load_corridor(EXAMPLES / "corridor.json"), region=self.scope,
                deadline_ms=context["deadline_ms"], decisions=context["decisions"],
                finals=context["flow_control_final"],
            )

    def test_real_advisers_conflict_and_both_retain_entire_group(self):
        self.assertIsInstance(self.scope, RegionScope)
        self.scope = replace(self.scope, members=("A", "B"))
        original = deepcopy(self.batch)
        report = self.review(GreenWaveController())
        self.assertEqual(self.batch, original)
        for group in (report["region"], *report["corridors"].values()):
            self.assertEqual(group["recommendation"]["status"], "recommended")
            self.assertEqual(group["issues"], [
                {"road": r, "reason": "strategy_conflict"} for r in ("A", "B")
            ])
        self.assertEqual({item["choice"] for item in report["roads"].values()}, {"retain_original_path"})
        regional = self.review(None)
        self.assertEqual(regional["roads"]["A"]["proposed_s"], [32, 43])
        self.assertEqual(regional["roads"]["B"]["proposed_s"], [52, 24])
        self.assertEqual(regional["roads"]["C"]["choice"], "retain_original_path")

    def test_missing_link_does_not_claim_roads_or_block_wave(self):
        del self.batch["region_link"]
        result = self.review(GreenWaveController())
        self.assertEqual(result["region"]["issues"], [{"road": None, "reason": "link_inputs_missing"}])
        self.assertEqual({r["choice"] for r in result["roads"].values()}, {"compare_green_wave"})

    def recommend(self):
        return self.region.recommend(self.batch, self.scope, evaluated_at_ms=self.now)

    def assert_skipped(self, reason):
        result = self.recommend()
        self.assertEqual((result["status"], result["reason"]), ("skipped", reason))
        self.assertNotIn("roads", result)

    def test_link_requires_registered_members_and_known_active_phases(self):
        for phase in ("UNKNOWN", None, []):
            with self.subTest(phase=phase):
                self.batch["roads"]["A"]["candidate"]["stages"][1]["phase"] = phase
                self.assert_skipped("link_phase_unknown")
        self.scope = replace(self.scope, members=("A", "C"))
        self.assert_skipped("link_inputs_invalid")

    def test_keep_locked_placeholder_and_never_create_another_zero(self):
        entry = self.batch["roads"]["B"]
        stages = entry["candidate"]["stages"]
        stages.insert(0, dict(phase="L", stage_no="7", min_green_s=0, max_green_s=0, green_s=0))
        stages[1]["max_green_s"] = 95
        stages[2]["min_green_s"] = 0
        self.batch["region_link"].update(queue_vehicles=50, capacity_vehicles=66)
        self.assertEqual(self.recommend()["roads"]["B"]["stage_greens_seconds"], [0, 75, 1])
        stages[0]["max_green_s"] = 15
        self.assert_skipped("phase_0_unexpected_zero")
        stages[0]["max_green_s"] = 0
        entry["feedback"]["history"][-1]["stage_no"] = "7"
        self.assert_skipped("feedback_stage_unverified")

    def test_offline_advice_respects_total_green_and_conflicting_feedback(self):
        entry = self.batch["roads"]["B"]
        history = entry["feedback"]["history"]
        history[0]["observed_at_ms"] = history[-1]["observed_at_ms"]
        self.assert_skipped("feedback_conflicting")
        history[0]["observed_at_ms"] = self.now
        self.assert_skipped("feedback_unverified")
        history.pop(0)
        entry["candidate"]["stages"][0]["green_s"] = 22
        self.assert_skipped("below_minimum_total_green")
