import json
from copy import deepcopy
from pathlib import Path
from unittest import TestCase

from control.synergy.green_wave import load_corridor
from tools.compare_green_wave import compare_batches, load_batches


EXAMPLE = Path(__file__).resolve().parents[1] / "examples/tongzhou_coordination/green_wave_device_wrap"


class DeviceWrapTests(TestCase):
    def test_same_clock_wrap_and_unverified_baselines(self):
        corridor = load_corridor(EXAMPLE / "corridor.json")
        batch, = load_batches([EXAMPLE / "snapshot.json"])
        evidence = json.loads((EXAMPLE / "execution.json").read_text(encoding="utf-8"))

        with self.subTest(guard="verified_wrap"):
            result, = compare_batches([batch], [corridor], execution_evidence=evidence)["results"]
            self.assertEqual(result["execution_evidence"]["status"], "verified")
            self.assertEqual(result["common_cycle_seconds"], 80)
            self.assertEqual(result["before_departure_windows_seconds"], [(18, 35)])
            self.assertEqual(result["departure_windows_seconds"], [(0, 22)])
            self.assertEqual((result["before_bandwidth_seconds"], result["bandwidth_seconds"]), (17, 22))
            downstream = result["roads"]["B"]
            self.assertEqual(downstream["coordination_stage_index"], 1)
            self.assertEqual(downstream["green_start_seconds"], 76)
            self.assertEqual(downstream["green_windows_seconds"], [(0, 34), (76, 80)])
            self.assertEqual((downstream["before"]["arrival_light"], downstream["arrival_light"]),
                             ("outside_green", "green"))

        with self.subTest(guard="missing_execution"):
            result, = compare_batches([batch], [corridor], execution_evidence={})["results"]
            self.assertEqual(result["execution_evidence"]["reason"], "device_batch_missing")
            self.assertIsNone(result["before_bandwidth_seconds"])
            self.assertEqual(result["bandwidth_seconds"], 22)

        with self.subTest(guard="no_common_cycle"):
            disjoint = deepcopy(batch)
            for road, greens in (("A", (35, 35)), ("B", (45, 40))):
                stages = disjoint["roads"][road]["candidate"]["stages"]
                for stage, seconds in zip(stages, greens, strict=True):
                    stage.update(green_s=seconds, min_green_s=seconds, max_green_s=seconds)
            result, = compare_batches([disjoint], [corridor])["results"]
            self.assertEqual((result["status"], result["reason"]), ("skipped", "no_common_cycle"))
            self.assertNotIn("roads", result)
