import copy
import json
from datetime import date, time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from control.synergy.region import RegionController
from tools.compare_region import synthetic_cases
from tools.replay_tongzhou_corridors import _interval, historical_report, synthetic_report


class OfflineReplayTests(TestCase):
    def test_synthetic_green_wave_has_distinct_provenance_and_known_baseline(self):
        report = synthetic_report()
        self.assertEqual(report["source"], "synthetic")
        self.assertEqual(len(report["corridors"]), 2)
        for normal, missing in report["corridors"].values():
            self.assertEqual(normal["common_cycle_seconds"], 90)
            self.assertEqual(normal["before_bandwidth_seconds"], 15)
            self.assertEqual(normal["bandwidth_seconds"], 36)
            self.assertEqual((missing["status"], missing["reason"]), ("skipped", "feedback_missing"))

    def test_historical_sent_plan_does_not_fill_missing_candidate_or_observed_program(self):
        day, start, end = date(2026, 12, 15), time(10), time(12)
        first, _ = _interval(day, start, end)
        roads = ("2706149", "2706150", "2706151", "1700545", "1700450", "1700449")
        directions = dict(zip(roads, ("D", "D", "D", "L", "L", "L")))
        detectors = {road: str(110000 + i) for i, road in enumerate(roads)}
        cross_info = {road: {"jtll_ddbh": {detectors[road]: directions[road]}} for road in roads}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            rows = {
                "send": [{"AITC_DECISION_BATCH_ID": "batch", "AITC_SYS_TS": first // 1000 + 30,
                          "additional": {"tlLogic": {"id": road, "phase": [{"duration": 80}]}}}
                         for road in roads],
                "extend": [{"CrossId": road, "time": first + 29_000, "curStageNo": "1",
                            "stagePlanNo": ""} for road in roads],
                "flow": [{"jtll_ddbh": detectors[road], "ts": first + i * 12_000,
                          "ycsb_cpzxd": 1, "ycsb_cthphm": "SYNTHETIC_TOKEN"} for i, road in enumerate(roads)],
            }
            for kind, records in rows.items():
                folder = root / "logs_data" / kind
                folder.mkdir(parents=True)
                (folder / f"{day}_{kind}.txt").write_text("\n".join(map(json.dumps, records)))
            report = historical_report(root, day, start, end, cross_info)
        self.assertNotIn("SYNTHETIC_TOKEN", json.dumps(report))
        for corridor in report["corridors"].values():
            self.assertEqual(corridor["matched_send_batches"], 1)
            self.assertEqual([x["samples"] for x in corridor["matched_travel"]], [1, 1])
            self.assertEqual(corridor["status"], "skipped")
            self.assertIsNone(corridor["before_bandwidth_seconds"])
            for evidence in corridor["evidence_gaps_by_road"].values():
                self.assertEqual(evidence["candidate_snapshot_unavailable"], 1)
                self.assertEqual(evidence["feedback_program_missing"], 1)


class RegionTests(TestCase):
    def test_region_improves_model_storage_and_preserves_batch(self):
        scope, batches = synthetic_cases()
        batch = batches["normal"]
        before = copy.deepcopy(batch)
        result = RegionController().recommend(batch, scope, evaluated_at_ms=batch["captured_at_ms"])
        self.assertEqual(batch, before)
        self.assertEqual(result["status"], "recommended")
        self.assertEqual(result["roads"]["A"]["stage_greens_seconds"], [32, 43])
        self.assertEqual(result["roads"]["B"]["stage_greens_seconds"], [52, 24])
        self.assertEqual(result["roads"]["C"]["stage_greens_seconds"], [42, 35])
        self.assertEqual(result["valid_until_ms"], batch["region_link"]["valid_until_ms"])
        self.assertEqual(result["metrics"]["before"]["storage_excess_vehicles"], 4)
        self.assertEqual(result["metrics"]["after"]["storage_excess_vehicles"], 0)

    def test_region_reports_evidence_and_conflict_without_partial_results(self):
        scope, batches = synthetic_cases()
        cases = {"missing": "link_inputs_missing", "conflict": "storage_constraint_conflict",
                 "expired": "link_inputs_expired"}
        for name, reason in cases.items():
            batch = batches[name]
            with self.subTest(name=name):
                result = RegionController().recommend(batch, scope, evaluated_at_ms=batch["captured_at_ms"])
                self.assertEqual((result["status"], result["reason"]), ("skipped", reason))
                self.assertNotIn("roads", result)

    def test_region_requires_matching_movement_and_observed_program(self):
        scope, batches = synthetic_cases()
        batch = batches["normal"]
        now = batch["captured_at_ms"]
        batch["region_link"]["downstream_movement"] = "D"
        controller = RegionController()
        self.assertEqual(controller.recommend(batch, scope, evaluated_at_ms=now)["reason"],
                         "link_movement_mismatch")
        batch["roads"]["C"]["feedback"]["history"][-1]["program"] = None
        self.assertEqual(controller.recommend(batch, scope, evaluated_at_ms=now)["reason"],
                         "feedback_program_missing")

    def test_region_cannot_cap_an_inflow_if_another_active_stage_serves_it(self):
        scope, batches = synthetic_cases()
        batch = batches["normal"]
        batch["roads"]["A"]["candidate"]["stages"][1]["phase"] = "L"
        result = RegionController().recommend(batch, scope, evaluated_at_ms=batch["captured_at_ms"])
        self.assertEqual((result["status"], result["reason"]), ("skipped", "link_movement_mismatch"))
