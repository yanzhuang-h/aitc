from copy import deepcopy
from unittest import TestCase

from tools.compare_region import SOURCE_FIELDS, replay_region, synthetic_cases


class RegionReplayEvidenceTests(TestCase):
    def setUp(self):
        self.scope, cases = synthetic_cases()
        self.batch = cases["normal"]
        self.key = self.batch["batch_id"]
        self.link = self.batch.pop("region_link")
        self.evidence = {
            "region_id": self.scope.region_id, "config_version": self.scope.config_version,
            "captured_at_ms": self.batch["captured_at_ms"], "region_link": self.link,
            "sources": {name: f"synthetic:{name}" for name in SOURCE_FIELDS},
        }

    def replay(self, elapsed_ms=0):
        result = replay_region(self.scope, [self.batch], {self.key: self.evidence},
                               elapsed_ms=elapsed_ms)
        return result["results"][self.key]

    def test_traceable_link_replays_without_mutating_snapshot(self):
        original = deepcopy(self.batch)
        result = self.replay()
        self.assertEqual(self.batch, original)
        self.assertEqual(result["status"], "recommended")
        self.assertEqual(result["roads"]["A"]["stage_greens_seconds"], [32, 43])
        self.assertEqual(result["roads"]["B"]["stage_greens_seconds"], [52, 24])
        self.assertEqual(result["metrics"]["after"]["storage_excess_vehicles"], 0)
        self.assertEqual(result["link_evidence"]["status"], "supplied")

    def test_missing_sources_and_cross_batch_values_are_not_used(self):
        del self.evidence["sources"]["queue"]
        result = self.replay()
        self.assertEqual((result["status"], result["reason"]), ("skipped", "link_inputs_missing"))
        self.assertEqual(result["link_evidence"]["missing_sources"], ["queue"])
        self.evidence["captured_at_ms"] -= 1
        self.assertEqual(self.replay()["link_evidence"]["reason"], "link_evidence_mismatch")

    def test_conflicting_embedded_link_is_not_overwritten(self):
        self.batch["region_link"] = {**self.link, "queue_vehicles": 100}
        result = self.replay()
        self.assertEqual(result["link_evidence"]["reason"], "link_evidence_conflicting")
        self.assertNotIn("roads", result)

    def test_expired_capacity_conflict_and_ambiguous_movement_remain_explicit(self):
        self.assertEqual(self.replay(elapsed_ms=5000)["reason"], "link_inputs_expired")
        self.link["capacity_vehicles"] = 30
        self.assertEqual(self.replay()["reason"], "storage_constraint_conflict")
        self.link["capacity_vehicles"] = 42
        self.batch["roads"]["A"]["candidate"]["stages"][1]["phase"] = "L"
        self.assertEqual(self.replay()["reason"], "link_movement_mismatch")
