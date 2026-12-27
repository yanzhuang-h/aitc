import json
from copy import deepcopy
from pathlib import Path
from unittest import TestCase

from control.dispatch.scheduler import RegionScope
from tools.compare_green_wave import load_batches
from tools.compare_region import replay_region


EXAMPLE = Path(__file__).resolve().parents[1] / "examples/tongzhou_coordination/region_bottleneck_bc"


class BottleneckBCTests(TestCase):
    def test_second_bottleneck_with_source_and_stage_conflicts(self):
        config = json.loads((EXAMPLE / "scope.json").read_text(encoding="utf-8"))
        config["members"] = tuple(config["members"])
        scope = RegionScope(**config)
        batch, = load_batches([EXAMPLE / "snapshot.json"])
        key = batch["batch_id"]
        links = json.loads((EXAMPLE / "links.json").read_text(encoding="utf-8"))

        with self.subTest(guard="second_bottleneck"):
            result = replay_region(scope, [batch], links)["results"][key]
            self.assertEqual(result["reason"], "storage_aware_adjustment")
            self.assertEqual(result["roads"]["B"]["stage_greens_seconds"], [30, 46])
            self.assertEqual(result["roads"]["C"]["stage_greens_seconds"], [27, 50])
            for road in result["roads"].values():
                self.assertEqual(sum(road["before"]["stage_greens_seconds"]), sum(road["stage_greens_seconds"]))
            before, after = (result["metrics"][name] for name in ("before", "after"))
            self.assertEqual((before["storage_excess_vehicles"], after["storage_excess_vehicles"]), (7.333, 0))
            self.assertEqual(after["queue_discharge_vehicles"], 29)

        with self.subTest(guard="missing_capacity_source"):
            without_source = deepcopy(links)
            del without_source[key]["sources"]["capacity"]
            result = replay_region(scope, [batch], without_source)["results"][key]
            self.assertEqual((result["status"], result["reason"]), ("skipped", "link_inputs_missing"))
            self.assertEqual(result["link_evidence"]["reason"], "link_source_missing")
            self.assertEqual(result["link_evidence"]["missing_sources"], ["capacity"])
            self.assertNotIn("roads", result)

        with self.subTest(guard="locked_redistribution"):
            locked = deepcopy(batch)
            donor = locked["roads"]["B"]["candidate"]["stages"][1]
            donor.update(min_green_s=35, max_green_s=35)
            result = replay_region(scope, [locked], links)["results"][key]
            self.assertEqual((result["status"], result["reason"], result["road_id"]),
                             ("skipped", "storage_constraint_conflict", "B"))
            self.assertNotIn("roads", result)
