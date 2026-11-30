from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from lib import intersection_strategy
from lib.data_ANS import flow_allocator_shadow as SHADOW
from lib.data_ANS.flow_allocator_shadow import (
    record_shadow_comparison,
    select_pilot_schedule,
)


def _vector(**values):
    result = [0] * 10
    for lane, value in values.items():
        result[int(lane)] = value
    return result


class FlowAllocatorShadowTests(unittest.TestCase):
    def setUp(self):
        environment = mock.patch.dict(os.environ, {
            "AITC_FLOW_ALLOCATOR_PILOT_ROADS": "",
            "AITC_FLOW_ALLOCATOR_SHADOW_ROADS": "",
            "AITC_FLOW_ALLOCATOR_PILOT_MODE": "new",
            "AITC_FLOW_ALLOCATOR_SHADOW_ENABLED": "1",
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.non_target_road_id = "9999999"
        self.assertNotIn(self.non_target_road_id, SHADOW.DEFAULT_TARGET_ROAD_IDS)
        self.cross_info = {
            "1300069": {
                "phase": {"3": "LR"},
                "LaneNo": {"U": {"1": "1A", "2": "1B"}},
                "Cycle": [],
            }
        }
        self.experience_table = {
            "1300069": {
                "U": {"30": _vector(**{"2": 20})},
                "UTL": {"20": _vector(**{"1": 10})},
            }
        }
        self.flow = {
            "1000": {
                "pass": {"U": [0, 4, 5, 0, 0, 0, 0]},
            }
        }
        self.extend = {
            float(timestamp): [{
                "CrossId": "1300069",
                "curStageNo": "3",
            }]
            for timestamp in range(1000, 1600)
        }
        self.observed_at = datetime(2026, 7, 31, 12, 0, tzinfo=timezone.utc)

    def test_records_new_result_without_mutating_legacy_schedule(self):
        old_schedule = [41, 42, 43, 44, 21, 22, 23, 24, 0, 0]
        expected_old_schedule = list(old_schedule)
        with tempfile.TemporaryDirectory() as directory:
            record = record_shadow_comparison(
                "1300069",
                old_schedule,
                self.flow,
                self.extend,
                experience_table=self.experience_table,
                cross_info=self.cross_info,
                log_directory=directory,
                observed_at=self.observed_at,
            )

            self.assertEqual(old_schedule, expected_old_schedule)
            self.assertEqual(record["status"], "ok")
            self.assertEqual(record["old_schedule"], expected_old_schedule)
            self.assertEqual(record["selected_schedule"], expected_old_schedule)
            self.assertEqual(record["selected_schedule_source"], "legacy")
            self.assertGreater(record["new_schedule"][0], 0)
            self.assertGreater(record["new_schedule"][4], 0)
            self.assertEqual(record["positive_flow_zero_directions"], [])
            self.assertEqual(record["flow_directions"], ["U", "UTL"])
            self.assertEqual(record["extend_directions"], ["L", "R"])

            log_path = Path(directory) / "flow_time_allocator_2026-07-31.jsonl"
            rows = log_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(rows), 1)
            self.assertEqual(json.loads(rows[0])["status"], "ok")

    def test_log_keeps_raw_counts_distinct_from_controlled_demand(self):
        # 右转不受控：原始向量有车，受控需求仍应为零，诊断不能改配时。
        import copy
        config = copy.deepcopy(self.cross_info)
        config["1300069"]["LaneNo"]["U"]["3"] = "1C"
        flow = {"1000": {"pass": {"U": [0, 0, 0, 9, 0, 0, 0]}}}
        original_flow, original_extend = copy.deepcopy(flow), copy.deepcopy(self.extend)
        with tempfile.TemporaryDirectory() as directory:
            record = record_shadow_comparison(
                "1300069", [40] * 10, flow, self.extend,
                experience_table=self.experience_table, cross_info=config,
                log_directory=directory, observed_at=self.observed_at,
            )
            saved = json.loads(Path(record["log_path"]).read_text())
        self.assertEqual(record["decisions"]["U"]["requested_flow"], 0)
        self.assertEqual(saved["flow_input"]["selected_timestamp_records"], 1)
        self.assertEqual(saved["flow_input"]["base_direction_vehicle_counts"], {"U": 9, "D": 0, "L": 0, "R": 0})
        self.assertEqual(saved["extend_timebase"]["timestamp_basis"], "mapping_key")
        self.assertEqual(saved["extend_timebase"]["comparison_time_semantics"], "unverified_payload_timestamp")
        self.assertEqual(saved["extend_timebase"]["payload_time_missing_records"], 600)
        self.assertEqual(flow, original_flow)
        self.assertEqual(self.extend, original_extend)

    def test_stage_rejection_counts_are_logged_for_historical_pilot(self):
        extend = {timestamp: [{"curStageNo": "99"}] for timestamp in range(1000, 1600)}
        with tempfile.TemporaryDirectory() as directory:
            record = record_shadow_comparison(
                "1300069", [40] * 10, self.flow, extend,
                experience_table=self.experience_table, cross_info=self.cross_info,
                log_directory=directory, observed_at=self.observed_at,
            )
            saved = json.loads(Path(record["log_path"]).read_text())
        self.assertNotIn("runtime_input", saved)
        self.assertFalse(saved["quality_passed"])
        self.assertEqual(saved["extend_stage_validation"]["unconfigured_stage_records"], 600)
        self.assertEqual(saved["extend_stage_validation"]["invalid_stage_records"], 600)

    def test_allocator_error_is_logged_and_not_raised(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertLogs("FlowAllocatorShadow", level="ERROR"):
                record = record_shadow_comparison(
                    "1300069",
                    [1] * 10,
                    self.flow,
                    self.extend,
                    experience_table=self.experience_table,
                    cross_info={},
                    log_directory=directory,
                    observed_at=self.observed_at,
                    runtime_mode="new",
                )

            self.assertEqual(record["status"], "error")
            self.assertEqual(record["error_type"], "KeyError")
            self.assertEqual(record["selected_schedule"], [1] * 10)
            self.assertEqual(record["selected_schedule_source"], "legacy")
            self.assertEqual(
                record["selection_fallback_reason"],
                "new_evaluation_error",
            )
            log_path = Path(directory) / "flow_time_allocator_2026-07-31.jsonl"
            self.assertEqual(
                json.loads(log_path.read_text(encoding="utf-8"))["status"],
                "error",
            )

    def test_disabled_shadow_performs_no_work(self):
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.dict(
                os.environ,
                {"AITC_FLOW_ALLOCATOR_SHADOW_ENABLED": "0"},
            ):
                record = record_shadow_comparison(
                    "1300069",
                    [1] * 10,
                    self.flow,
                    self.extend,
                    experience_table=self.experience_table,
                    cross_info=self.cross_info,
                    log_directory=directory,
                    observed_at=self.observed_at,
                )

            self.assertIsNone(record)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_all_default_target_roads_are_recorded(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            road_ids = sorted(SHADOW._target_road_ids())
        with tempfile.TemporaryDirectory() as directory:
            records = []
            for road_id in road_ids:
                cross_info = {
                    road_id: self.cross_info["1300069"],
                }
                experience_table = {
                    road_id: self.experience_table["1300069"],
                }
                extend = {
                    timestamp: [{
                        "CrossId": road_id,
                        "curStageNo": "3",
                    }]
                    for timestamp in range(1000, 1600)
                }
                records.append(record_shadow_comparison(
                    road_id,
                    [1] * 10,
                    self.flow,
                    extend,
                    experience_table=experience_table,
                    cross_info=cross_info,
                    log_directory=directory,
                    observed_at=self.observed_at,
                ))

            self.assertEqual(
                [record["road_id"] for record in records],
                road_ids,
            )
            self.assertTrue(all(record["status"] == "ok" for record in records))
            log_path = Path(directory) / "flow_time_allocator_2026-07-31.jsonl"
            rows = [
                json.loads(row)
                for row in log_path.read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(
                [row["road_id"] for row in rows],
                road_ids,
            )

    def test_non_target_road_does_not_create_a_log(self):
        with tempfile.TemporaryDirectory() as directory:
            record = record_shadow_comparison(
                self.non_target_road_id,
                [1] * 10,
                self.flow,
                self.extend,
                experience_table=self.experience_table,
                cross_info=self.cross_info,
                log_directory=directory,
                observed_at=self.observed_at,
            )

            self.assertIsNone(record)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_pilot_selector_switches_legacy_shadow_and_new(self):
        legacy = [1] * 10

        def fake_record(road_id, old_schedule, flow, extend, runtime_mode):
            selected = [9] * 10 if runtime_mode == "new" else list(old_schedule)
            return {"selected_schedule": selected}

        with mock.patch.object(
            SHADOW,
            "record_shadow_comparison",
            side_effect=fake_record,
        ) as recorder:
            with mock.patch.dict(
                os.environ,
                {"AITC_FLOW_ALLOCATOR_PILOT_MODE": "legacy"},
            ):
                self.assertEqual(
                    select_pilot_schedule(
                        "1300069",
                        legacy,
                        self.flow,
                        self.extend,
                    ),
                    legacy,
                )
            recorder.assert_not_called()

            with mock.patch.dict(
                os.environ,
                {"AITC_FLOW_ALLOCATOR_PILOT_MODE": "shadow"},
            ):
                self.assertEqual(
                    select_pilot_schedule(
                        "1300069",
                        legacy,
                        self.flow,
                        self.extend,
                    ),
                    legacy,
                )

            with mock.patch.dict(
                os.environ,
                {"AITC_FLOW_ALLOCATOR_PILOT_MODE": "new"},
            ):
                self.assertEqual(
                    select_pilot_schedule(
                        "1300069",
                        legacy,
                        self.flow,
                        self.extend,
                    ),
                    [9] * 10,
                )

    def test_first_batch_uses_new_mode_in_default_and_pilot_scope(self):
        road = "1700067"
        legacy = [25] * 8 + [0, 0]
        envs = ({}, {"AITC_FLOW_ALLOCATOR_PILOT_ROADS": road})
        for env in envs:
            with (
                self.subTest(env=env),
                mock.patch.dict(os.environ, env),
                mock.patch.object(SHADOW, "record_shadow_comparison",
                                  return_value={"selected_schedule": legacy}) as recorder,
            ):
                self.assertEqual(select_pilot_schedule(road, legacy, self.flow, self.extend), legacy)
                recorder.assert_called_once_with(road, legacy, self.flow, self.extend, runtime_mode="new")
        self.assertEqual(SHADOW._pilot_mode("1700125"), "new")
        self.assertEqual(SHADOW._pilot_mode("2706537"), "new")

    def test_online_shadow_logs_candidate_gate_without_changing_result(self):
        road = "1700067"
        legacy = [25] * 8 + [0, 0]
        config = {road: self.cross_info["1300069"]}
        with tempfile.TemporaryDirectory() as directory:
            record = record_shadow_comparison(
                road, legacy, self.flow, {}, experience_table={}, cross_info=config,
                log_directory=directory, runtime_mode="shadow",
            )
            saved = json.loads(Path(record["log_path"]).read_text())
        self.assertEqual(saved["candidate_rejection_reason"], "runtime_input_quality_not_passed")
        self.assertEqual(saved["selected_schedule"], legacy)
        self.assertNotIn("selection_fallback_reason", saved)

    def test_non_pilot_selector_always_returns_legacy(self):
        legacy = [3] * 10
        with mock.patch.object(SHADOW, "record_shadow_comparison") as recorder:
            for mode in ("legacy", "shadow", "new"):
                with self.subTest(mode=mode), mock.patch.dict(
                    os.environ,
                    {"AITC_FLOW_ALLOCATOR_PILOT_MODE": mode},
                ):
                    selected = select_pilot_schedule(
                        self.non_target_road_id,
                        legacy,
                        self.flow,
                        self.extend,
                    )
                    self.assertEqual(selected, legacy)
        recorder.assert_not_called()

    def test_new_mode_rejects_an_all_zero_schedule(self):
        with tempfile.TemporaryDirectory() as directory:
            record = record_shadow_comparison(
                "1300069",
                [30] * 8 + [0, 0],
                {},
                {},
                experience_table=self.experience_table,
                cross_info=self.cross_info,
                log_directory=directory,
                observed_at=self.observed_at,
                runtime_mode="new",
            )

        self.assertEqual(record["status"], "ok")
        self.assertEqual(record["selected_schedule_source"], "legacy")
        self.assertEqual(
            record["selection_fallback_reason"],
            "new_schedule_all_directions_zero",
        )

    def test_tongzhou_rejects_incomplete_or_sparse_input_but_accepts_qualified_window(self):
        import copy
        for road in ["1700125", "1700062"]:
            config = {road: copy.deepcopy(self.cross_info["1300069"])}
            table = {road: copy.deepcopy(self.experience_table["1300069"])}
            for timestamps, expected in [(range(1000, 1010), False),
                                         ([1000, 1599], False),
                                         (range(1000, 1600), True)]:
                stages = {timestamp: [{"CrossId": road, "curStageNo": "3"}]
                          for timestamp in timestamps}
                legacy = [41,42,43,44,21,22,23,24,0,0]
                with self.subTest(road=road, expected=expected), tempfile.TemporaryDirectory() as directory:
                    record = record_shadow_comparison(
                        road, legacy, self.flow, stages, experience_table=table,
                        cross_info=config, log_directory=directory,
                        observed_at=self.observed_at, runtime_mode="new",
                    )
                    self.assertEqual(record["quality_passed"], expected)
                    self.assertEqual(record["selected_schedule_source"], "new" if expected else "legacy")
                    if expected:
                        self.assertEqual(record["selected_schedule"], record["new_schedule"])
                        self.assertNotEqual(record["selected_schedule"], legacy)
                    else:
                        self.assertEqual(record["selected_schedule"], legacy)
                        self.assertEqual(record["selection_fallback_reason"], "runtime_input_quality_not_passed")
                    self.assertEqual(legacy, [41,42,43,44,21,22,23,24,0,0])
                    saved = json.loads(Path(record["log_path"]).read_text())
                    self.assertEqual(saved["selected_schedule_source"], record["selected_schedule_source"])

    def test_mature_window_uses_cycle_evidence_for_online_intersections(self):
        legacy = [41, 42, 43, 44, 21, 22, 23, 24, 0, 0]
        cases = [
            ("1700125", [[1, 3]], [3], "stage_feedback_stuck_on_one_stage"),
            ("2703491", [[1, 3]], [3], "stage_feedback_stuck_on_one_stage"),
            ("2706152", [[1, 2, 8]], [1, 7, 8], "stage_feedback_outside_configured_cycles"),
            ("2706537", [[1, 3]], [1, 3], None),
            ("1700125", [[3]], [3], None),
            ("1300069", [[1, 3]], [3], None),
        ]
        start = 1794971100
        for road, patterns, stages, reason in cases:
            config = {road: {
                "phase": {"1": "UD", "2": "UDL", "3": "LR", "7": "D", "8": "L"},
                "LaneNo": self.cross_info["1300069"]["LaneNo"],
                "Cycle": patterns,
            }}
            feedback = {
                t + 4: [{"curStageNo": str(stages[(t - start) // 20 % len(stages)]), "time": t * 1000}]
                for t in range(start, start + 600)
            }
            with self.subTest(road=road, patterns=patterns), tempfile.TemporaryDirectory() as directory:
                record = record_shadow_comparison(
                    road, legacy, self.flow, feedback,
                    experience_table={road: self.experience_table["1300069"]},
                    cross_info=config, road_info={}, log_directory=directory, runtime_mode="new",
                )
                saved = json.loads(Path(record["log_path"]).read_text())
            self.assertEqual(saved["normalization_mode"], "full_10min_window")
            self.assertEqual(saved["extend_coverage_ratio"], 1.0)
            self.assertEqual(saved["quality_passed"], reason is None)
            self.assertEqual(saved.get("stage_feedback_issue"), reason)
            self.assertEqual(saved.get("selection_fallback_reason"), reason)
            self.assertEqual(saved["selected_schedule_source"], "legacy" if reason else "new")
            if reason:
                self.assertEqual(saved["selected_schedule"], legacy)

    def test_tongzhou_keeps_legacy_schedule_when_stage_quality_passes_without_flow(self):
        start = 1794971100
        for road in ("1700125", "1700062"):
            config = {road: {"phase": {"3": "LR"}, "LaneNo": {"L": {"1": "1B"}}}}
            stages = {t + 4: [{"CrossId": road, "curStageNo": "3", "time": t * 1000}]
                      for t in range(start, start + 600)}
            legacy = [41, 42, 43, 44, 21, 22, 23, 24, 0, 0]
            with self.subTest(road=road), tempfile.TemporaryDirectory() as directory:
                record = record_shadow_comparison(
                    road, legacy, {}, stages, experience_table={}, cross_info=config,
                    log_directory=directory, runtime_mode="new",
                )
                self.assertTrue(record["quality_passed"])
                self.assertTrue(any(record["new_schedule"][:8]))
                self.assertEqual(record["selected_schedule"], legacy)
                self.assertEqual(record["selection_fallback_reason"], "runtime_flow_data_empty")

    def test_newly_registered_road_uses_quality_gate_without_batch_membership(self):
        road = self.non_target_road_id
        registered = SHADOW.PLATFORM_PHASE_ROAD_IDS | {road}
        config = {road: {"phase": {"3": "U"}, "LaneNo": {"U": {"2": "1B"}}}}
        stages = {timestamp: [{"curStageNo": "3"}] for timestamp in range(1000, 1600)}
        legacy = [41, 42, 43, 44, 21, 22, 23, 24, 0, 0]
        cases = (
            (self.flow, {}, "runtime_input_quality_not_passed"),
            ({}, stages, "runtime_flow_data_empty"),
            (self.flow, stages, None),
        )
        with (
            mock.patch.object(SHADOW, "PLATFORM_PHASE_ROAD_IDS", registered),
            mock.patch.object(intersection_strategy, "PLATFORM_PHASE_ROAD_IDS", registered),
            tempfile.TemporaryDirectory() as directory,
        ):
            for flow, feedback, reason in cases:
                with self.subTest(reason=reason):
                    record = record_shadow_comparison(
                        road, legacy, flow, feedback, experience_table={}, cross_info=config,
                        log_directory=directory, runtime_mode="new",
                    )
                    self.assertIsNone(record["road_group"])
                    self.assertEqual(record.get("selection_fallback_reason"), reason)
                    self.assertEqual(record["selected_schedule_source"], "legacy" if reason else "new")

    def test_new_mode_can_select_nonzero_result_when_quality_is_false(self):
        short_extend = {
            float(timestamp): [{
                "CrossId": "1300069",
                "curStageNo": "3",
            }]
            for timestamp in range(1000, 1010)
        }
        with tempfile.TemporaryDirectory() as directory:
            record = record_shadow_comparison(
                "1300069",
                [30] * 8 + [0, 0],
                self.flow,
                short_extend,
                experience_table=self.experience_table,
                cross_info=self.cross_info,
                log_directory=directory,
                observed_at=self.observed_at,
                runtime_mode="new",
            )

        self.assertEqual(record["status"], "ok")
        self.assertFalse(record["quality_passed"])
        self.assertEqual(record["selected_schedule_source"], "new")


if __name__ == "__main__":
    unittest.main()
