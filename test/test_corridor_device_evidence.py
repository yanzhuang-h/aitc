import json
from dataclasses import replace
from pathlib import Path
from unittest import TestCase

from control.synergy.green_wave import load_corridor
from tools.compare_green_wave import compare_batches


class DeviceEvidenceTests(TestCase):
    def setUp(self):
        example = Path(__file__).resolve().parents[1] / "examples" / "tongzhou_coordination"
        batch = json.loads((example / "input.json").read_text())["normal"]
        corridor = load_corridor(example / "corridor.json")
        ids = ("2706149", "2706150", "2706151")
        self.corridor = replace(corridor, corridor_id="chunming-synthetic",
                                roads=tuple(replace(road, road_id=key)
                                            for key, road in zip(ids, corridor.roads, strict=True)))
        self.batch = {**batch, "roads": dict(zip(ids, batch["roads"].values(), strict=True))}
        now = batch["captured_at_ms"]
        self.device = {
            "captured_at_ms": now, "corridor_id": self.corridor.corridor_id,
            "config_version": self.corridor.config_version, "roads": {},
        }
        for road, age in zip(self.corridor.roads, (65_000, 15_000, 5_000), strict=True):
            entry = self.batch["roads"][road.road_id]
            candidate = entry["candidate"]
            stages = candidate["stages"]
            greens = [stage["green_s"] for stage in stages]
            start = now - age
            observed = now - 1500
            active = 0 if observed < start + greens[0] * 1000 else 1
            self.device["roads"][road.road_id] = {
                "program": candidate["program"], "source": "synthetic-device",
                "stage_numbers": [stage["stage_no"] for stage in stages],
                "coordination_stage_no": stages[road.stage_index]["stage_no"],
                "green_start_ms": start, "observed_at_ms": now - 1000,
                "stage_greens_seconds": greens, "cycle_seconds": sum(greens) + road.clearance_seconds,
            }
            entry["feedback"]["history"] = [
                {"observed_at_ms": start - 1000, "stage_no": stages[1]["stage_no"],
                 "program": candidate["program"]},
                {"observed_at_ms": observed, "stage_no": stages[active]["stage_no"],
                 "program": candidate["program"]},
            ]

    def compare(self):
        return compare_batches([self.batch], [self.corridor],
                               execution_evidence={"normal": self.device})["results"][0]

    def test_verified_device_baseline_produces_per_road_offsets_and_bandwidth(self):
        result = self.compare()
        self.assertEqual(result["execution_evidence"]["status"], "verified")
        self.assertEqual([r["before"]["green_start_seconds"] for r in result["roads"].values()], [0, 50, 60])
        self.assertEqual((result["before_bandwidth_seconds"], result["bandwidth_seconds"]), (15, 36))

    def test_missing_or_stale_device_member_keeps_baseline_unknown(self):
        road = "2706151"
        self.device["roads"][road]["observed_at_ms"] = self.batch["captured_at_ms"] - 30_000
        self.device["roads"][road]["green_start_ms"] = self.batch["captured_at_ms"] - 50_000
        result = self.compare()
        self.assertEqual(result["execution_evidence"]["issues"], {road: "device_evidence_stale"})
        self.assertIsNone(result["before_bandwidth_seconds"])
        del self.device["roads"][road]
        self.assertEqual(self.compare()["execution_evidence"]["issues"], {road: "device_execution_missing"})

    def test_wrong_batch_or_different_executed_greens_are_not_compared(self):
        self.device["captured_at_ms"] -= 1
        self.assertEqual(self.compare()["execution_evidence"]["reason"], "device_batch_mismatch")
        self.device["captured_at_ms"] += 1
        road = "2706150"
        self.device["roads"][road]["stage_greens_seconds"] = [40, 36]
        self.assertEqual(self.compare()["execution_evidence"]["issues"], {road: "device_green_times_unverified"})

    def test_strategy_still_skips_when_same_batch_feedback_is_missing(self):
        self.batch["roads"]["2706150"]["feedback"] = {"status": "missing", "history": []}
        result = self.compare()
        self.assertEqual((result["status"], result["reason"], result["road_id"]),
                         ("skipped", "feedback_missing", "2706150"))

    def test_other_stage_fourteen_seconds_into_a_41_second_green_invalidates_baseline(self):
        road = "2706150"
        entry = self.batch["roads"][road]
        start = self.device["roads"][road]["green_start_ms"]
        self.assertEqual(entry["candidate"]["stages"][0]["green_s"], 41)
        entry["feedback"]["history"].append(
            {"observed_at_ms": start + 14_000, "stage_no": "6", "program": "2"})
        entry["feedback"]["history"].append(
            {"observed_at_ms": start + 14_500, "stage_no": "1", "program": "2"})
        result = self.compare()
        self.assertEqual(result["execution_evidence"], {
            "status": "unverified", "issues": {road: "device_feedback_stage_conflict"},
        })
        self.assertIsNone(result["before_bandwidth_seconds"])
        self.assertIsNone(result["before_departure_windows_seconds"])
        self.assertEqual(result["bandwidth_seconds"], 36)

    def test_green_window_includes_start_and_excludes_end(self):
        road = "2706150"
        now = self.batch["captured_at_ms"]
        start = now - 42_000
        self.device["roads"][road]["green_start_ms"] = start
        history = self.batch["roads"][road]["feedback"]["history"]
        history[:] = [
            {"observed_at_ms": start - 1, "stage_no": "6", "program": "2"},
            {"observed_at_ms": now - 1001, "stage_no": "01", "program": "2"},
            {"observed_at_ms": now - 1000, "stage_no": "6", "program": "2"},
        ]
        self.assertEqual(self.compare()["execution_evidence"]["status"], "verified")
        history[0]["observed_at_ms"] = start
        self.assertEqual(self.compare()["execution_evidence"]["issues"],
                         {road: "device_feedback_stage_conflict"})

    def test_feedback_program_switch_inside_device_green_invalidates_baseline(self):
        road = "2706150"
        history = self.batch["roads"][road]["feedback"]["history"]
        history.insert(1, {"observed_at_ms": self.batch["captured_at_ms"] - 2_000,
                           "stage_no": "1", "program": "3"})
        self.assertEqual(self.compare()["execution_evidence"]["issues"],
                         {road: "device_feedback_program_conflict"})
