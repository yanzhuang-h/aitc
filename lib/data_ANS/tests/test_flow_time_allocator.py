import unittest

from lib.data_ANS.flow_time_allocator import (
    aggregate_10min_flow,
    allocate_from_runtime_data,
    allocate_green_times,
    chuli_shuju_new,
    normalize_runtime_extend,
)


def _vector(**values):
    result = [0] * 10
    for lane, value in values.items():
        result[int(lane)] = value
    return result


def _runtime_vector(**values):
    result = [0] * 7
    for lane, value in values.items():
        result[int(lane)] = value
    return result


def _extend(road_id, stages, start=1000):
    result = {}
    for offset, stage in enumerate(stages):
        timestamp = start + offset
        result[float(timestamp)] = [{
            "CrossId": road_id,
            "curStageNo": str(stage),
            "curStageRemainLen": "0",
            "time": timestamp * 1000,
        }]
    return result


class FlowTimeAllocatorTests(unittest.TestCase):
    def setUp(self):
        self.cross_info = {
            "1300069": {
                "LaneNo": {
                    "U": {
                        "1": "1A",
                        "2": "1B",
                        "3": "1C",
                    }
                }
            }
        }
        self.table = {
            "1300069": {
                "U": {
                    "30": _vector(**{"2": 20, "3": 100}),
                    "50": _vector(**{"2": 40, "3": 100}),
                },
                "UTL": {
                    "20": _vector(**{"1": 10}),
                    "40": _vector(**{"1": 30}),
                },
            }
        }

    def test_timebase_audit_does_not_change_stage_clock_or_conflicts(self):
        start = 1794326400
        received = {
            start + 100.1: [{"CrossId": "1300069", "curStageNo": "1", "time": start * 1000},
                           {"CrossId": "1300069", "curStageNo": "2", "time": (start + 1) * 1000}],
            start + 101.1: [{"CrossId": "1300069", "curStageNo": "2", "time": (start + 2) * 1000}],
        }
        stages, report = normalize_runtime_extend("1300069", received)
        self.assertEqual(stages, {start + 100: "-1", start + 101: "2"})
        self.assertEqual(report["coverage_ratio"], 0.5)
        self.assertEqual(report["observed_seconds"], 2)
        audit = report["timebase"]
        self.assertEqual(audit["timestamp_basis"], "mapping_key")
        self.assertEqual(audit["comparison_time_field"], "payload.time")
        self.assertEqual(audit["comparison_time_semantics"], "unverified_payload_timestamp")
        self.assertEqual(audit["payload_time_valid_records"], 3)
        self.assertEqual(audit["payload_time_observed_seconds"], 3)
        self.assertEqual(audit["payload_time_span_seconds"], 3)
        self.assertEqual(audit["key_minus_payload_time_min_seconds"], 99)
        self.assertEqual(audit["key_minus_payload_time_max_seconds"], 100)

    def test_time_audit_includes_invalid_stage_records_for_matching_road(self):
        start = 1794326400
        stages, report = normalize_runtime_extend("1300069", {
            start: [{"CrossId": "1300069", "curStageNo": "bad", "time": (start - 5) * 1000},
                    {"CrossId": "another", "curStageNo": "1", "time": (start - 100) * 1000},
                    "invalid payload"],
        })
        self.assertEqual(stages, {})
        self.assertEqual(report["observed_seconds"], 1)
        self.assertEqual(report["coverage_ratio"], 0)
        self.assertEqual(report["invalid_stage_records"], 1)
        self.assertEqual(report["timebase"]["payload_time_valid_records"], 1)
        self.assertEqual(report["timebase"]["key_minus_payload_time_min_seconds"], 5)
        self.assertEqual(report["timebase"]["key_minus_payload_time_max_seconds"], 5)
        self.assertEqual(report["timebase"]["payload_scope"], "matching_road_with_valid_mapping_key")

    def test_source_window_excludes_unusable_times_without_mixing_clocks(self):
        start = 1794971100
        packets = {
            start + 4: [
                {"curStageNo": "1", "time": start * 1000},
                {"curStageNo": "2"},
                {"curStageNo": "2", "time": (start + 30) * 1000},
                {"curStageNo": "2", "time": (start - 700) * 1000},
                {"curStageNo": "2", "time": "bad"},
            ],
            start + 5: [{"curStageNo": "2", "time": (start + 1) * 1000}],
        }
        stages, report = normalize_runtime_extend("1700240", packets, prefer_source_time=True)
        self.assertEqual(stages, {start: "1", start + 1: "2"})
        self.assertEqual(report["timebase"]["payload_time_excluded_records"], 4)
        stages, report = normalize_runtime_extend(
            "1700240", {start: {"curStageNo": "1", "time": "bad"}}, prefer_source_time=True,
        )
        self.assertEqual(stages, {})
        self.assertEqual(report["timebase"]["timestamp_basis"], "payload.time")
        self.assertEqual(report["coverage_ratio"], 0.0)

    def test_unconfigured_stage_cannot_pass_full_window_quality(self):
        for stage in (0, 99):
            with self.subTest(stage=stage):
                result = allocate_from_runtime_data(
                    "1300069", {}, _extend("1300069", [stage] * 600),
                    experience_table=self.table,
                    cross_info={"1300069": {"phase": {"1": "U", "3": "LR"}}},
                )
                runtime = result["runtime_input"]
                self.assertFalse(runtime["quality_passed"])
                self.assertEqual(runtime["extend"]["coverage_ratio"], 0)
                self.assertEqual(runtime["extend"]["unconfigured_stage_records"], 600)
                self.assertEqual(runtime["extend"]["observed_seconds"], 600)

    def test_invalid_stage_edges_remain_in_full_window_denominator(self):
        result = allocate_from_runtime_data(
            "1300069", {}, _extend("1300069", [0] * 80 + [1] * 520),
            experience_table=self.table,
            cross_info={"1300069": {"phase": {"1": "U"}, "Cycle": [[1]]}},
        )
        runtime = result["runtime_input"]
        self.assertEqual(runtime["extend"]["span_seconds"], 600)
        self.assertEqual(runtime["normalization_mode"], "full_10min_window")
        self.assertFalse(runtime["quality_passed"])
        self.assertAlmostEqual(runtime["extend"]["coverage_ratio"], 520 / 600, places=6)

    def test_distant_invalid_stage_does_not_expand_valid_window(self):
        stages, report = normalize_runtime_extend(
            "1300069", {1000: {"curStageNo": "1"}, 1001: {"curStageNo": "1"},
                        10**9: {"curStageNo": "99"}}, valid_stages={"1"},
        )
        self.assertEqual(stages, {1000: "1", 1001: "1"})
        self.assertEqual(report["span_seconds"], 2)
        self.assertEqual(report["observed_seconds"], 2)
        self.assertEqual(report["out_of_window_invalid_stage_seconds"], 1)
        self.assertEqual(report["unconfigured_stage_records"], 1)

    def test_all_invalid_stages_report_sparse_observations_without_expansion(self):
        stages, report = normalize_runtime_extend(
            "1300069", {1000: {"curStageNo": "99"}, 10**9: {"curStageNo": "99"}},
            valid_stages={"1"},
        )
        self.assertEqual(stages, {})
        self.assertEqual(report["span_seconds"], 10**9 - 1000 + 1)
        self.assertEqual(report["observed_seconds"], 2)
        self.assertEqual(report["coverage_ratio"], 0)

    def test_unconfigured_stage_breaks_inheritance_and_configured_zero_is_valid(self):
        stages, report = normalize_runtime_extend(
            "1300069", {1000: {"curStageNo": "1"}, 1001: {"curStageNo": "0"},
                        1003: {"curStageNo": "1"}}, valid_stages={"1"},
        )
        self.assertEqual(stages, {1000: "1", 1001: "-1", 1002: "-1", 1003: "1"})
        self.assertEqual(report["coverage_ratio"], 0.5)
        result = allocate_from_runtime_data(
            "1300069", {}, _extend("1300069", [0] * 600),
            experience_table=self.table, cross_info={"1300069": {"phase": {"0": "U"}}},
        )
        self.assertTrue(result["runtime_input"]["quality_passed"])

    def test_invalid_or_missing_payload_clock_cannot_change_selection(self):
        missing = _extend("1300069", [1] * 600)
        malformed = _extend("1300069", [1] * 600)
        for index, records in enumerate(malformed.values()):
            records[0]["time"] = [None, "invalid", 10**400][index % 3]
        for records in missing.values():
            records[0].pop("time")
        kwargs = {"experience_table": self.table,
                  "cross_info": {"1300069": {"phase": {"1": "U"}, "LaneNo": {"U": {"2": "1B"}}}}}
        flow = {"1000": {"pass": {"U": _runtime_vector(**{"2": 15})}}}
        baseline = allocate_from_runtime_data("1300069", flow, missing, **kwargs)
        result = allocate_from_runtime_data("1300069", flow, malformed, **kwargs)
        for field in ["time_vector", "decisions", "flow_10min"]:
            self.assertEqual(result[field], baseline[field])
        self.assertEqual(result["runtime_input"]["quality_passed"], baseline["runtime_input"]["quality_passed"])
        audit = result["runtime_input"]["extend"]["timebase"]
        self.assertEqual(audit["payload_time_missing_records"], 200)
        self.assertEqual(audit["payload_time_invalid_records"], 400)

    def test_aggregates_timestamp_pass_map(self):
        values, stats = aggregate_10min_flow({
            "100": {"pass": {"U": _runtime_vector(**{"2": 3})}},
            "200": {"pass": {"U": _runtime_vector(**{"2": 4})}},
        })

        self.assertEqual(values["U"][2], 7)
        self.assertEqual(len(values["U"]), 10)
        self.assertEqual(stats["input_mode"], "timestamp_pass_map")

    def test_controlled_lane_demand_ignores_uncontrolled_right_turn(self):
        result = allocate_green_times(
            "1300069",
            {"U": _vector(**{"2": 15, "3": 999}), "UTL": _vector(**{"1": 8})},
            self.table,
            self.cross_info,
        )

        self.assertEqual(result["times"]["U"], 30)
        self.assertEqual(result["decisions"]["U"]["requested_flow"], 15)
        self.assertEqual(result["decisions"]["U"]["lane_indexes"], [2])
        self.assertEqual(result["decisions"]["U"]["status"], "matched_capacity_threshold")

    def test_left_turn_and_inactive_direction_are_explicit(self):
        result = allocate_green_times(
            "1300069",
            {"U": _vector(**{"2": 0}), "UTL": _vector(**{"1": 25})},
            self.table,
            self.cross_info,
            active_directions={"U": True, "UTL": True},
            left_turn_extra_seconds=6,
        )

        self.assertEqual(result["times"]["UTL"], 46)
        self.assertEqual(result["times"]["D"], 0)
        self.assertEqual(result["decisions"]["D"]["status"], "inactive")
        self.assertEqual(len(result["time_vector"]), 10)
        self.assertEqual(len(result["direction_time_vector"]), 8)

    def test_over_capacity_uses_the_largest_available_table_time(self):
        result = allocate_green_times(
            "1300069",
            {"U": _vector(**{"2": 50})},
            self.table,
            self.cross_info,
        )

        decision = result["decisions"]["U"]
        self.assertEqual(result["times"]["U"], 50)
        self.assertEqual(decision["status"], "over_capacity_at_max_time")

    def test_over_capacity_ignores_zero_capacity_tail_only_for_online_roads(self):
        points = {"47": [0, 54], "70": [0, 38], "74": [0, 0]}
        for road, expected_time, capacity in [("1700125", 70, 38), ("1300069", 74, 0)]:
            with self.subTest(road=road):
                result = allocate_green_times(
                    road, {"U": [0, 44]}, {road: {"U": points}},
                    {road: {"LaneNo": {"U": {"1": "2A"}}}},
                    active_directions={"U"}, zero_demand_fallback=True,
                )
                decision = result["decisions"]["U"]
                self.assertEqual(decision["status"], "over_capacity_at_max_time")
                self.assertEqual(decision["selected_green_time"], expected_time)
                self.assertEqual(decision["capacity_at_selected_time"], capacity)
                self.assertEqual(decision["experience_point_count"], 3)
                self.assertEqual(decision["experience_profile"]["positive_capacity_points"], 2)

    def test_partial_points_cannot_supply_threshold_or_over_capacity_time(self):
        road = "1700036"
        cross = {road: {"LaneNo": {"D": {"1": "1B", "2": "1B", "3": "1A", "4": "1C"}}}}
        points = {"40": [0, 0, 60], "49": [0, 48, 62], "50": [0, 0, 60]}
        for demand, status in [(40, "matched_capacity_threshold"), (90, "over_capacity_at_max_time")]:
            with self.subTest(demand=demand):
                result = allocate_green_times(
                    road, {"D": [0, 0, demand]}, {road: {"D": points}}, cross, active_directions={"D"},
                )
                decision = result["decisions"]["D"]
                self.assertEqual(decision["lane_indexes"], [1, 2])
                self.assertEqual(decision["status"], status)
                self.assertEqual(decision["table_green_time"], 49)
                self.assertEqual(decision["capacity_at_selected_time"], 110)
                self.assertEqual(decision["experience_point_count"], 3)
                self.assertEqual(decision["experience_profile"]["positive_capacity_points"], 1)
                self.assertEqual(decision["experience_profile"]["unverified_lane_points"], 2)

    def test_zero_demand_keeps_short_time_without_claiming_a_capacity_match(self):
        road = "1700036"
        result = allocate_green_times(
            road, {"D": [0, 0, 0]}, {road: {"D": {"20": [0, 0, 60]}}},
            {road: {"LaneNo": {"D": {"1": "1B", "2": "1B"}}}},
            active_directions={"D"}, zero_demand_fallback=True,
        )
        self.assertEqual(result["times"]["D"], 20)
        self.assertEqual(result["decisions"]["D"]["status"], "zero_demand_minimum_time")

    def test_explicitly_sampled_zero_lane_can_supply_direction_capacity(self):
        road = "1700036"
        cross = {road: {"LaneNo": {"D": {"1": "1B", "2": "1B"}}}}
        table = {road: {"D": {"50": [0, 0, 60]}}}
        for lanes, expected in [([2], "fallback_missing_experience_points"), ([1, 2], "matched_capacity_threshold")]:
            with self.subTest(lanes=lanes):
                result = allocate_green_times(
                    road, {"D": [0, 0, 40]}, table, cross, active_directions={"D"},
                    seeded_point_lane_masks={"1700036/D/50": lanes},
                )
                decision = result["decisions"]["D"]
                self.assertEqual(decision["status"], expected)
                if lanes == [1, 2]:
                    self.assertEqual(decision["table_green_time"], 50)
                    self.assertEqual(decision["capacity_at_selected_time"], 60)

    def test_partial_point_cannot_be_borrowed_by_related_or_other_direction(self):
        road = "1700036"
        cross = {road: {"LaneNo": {"D": {"1": "1B", "2": "1B", "3": "1A"}, "U": {"1": "1B"}}}}
        result = allocate_green_times(
            road, {"DTL": [0, 0, 0, 33], "U": [0, 51]}, {road: {"D": {"50": [0, 0, 60]}}},
            cross, active_directions={"DTL", "U"},
        )
        for direction in ("DTL", "U"):
            with self.subTest(direction=direction):
                decision = result["decisions"][direction]
                self.assertEqual(decision["fallback_source"], "safe_fallback_time")
                self.assertEqual(decision["selected_green_time"], 30)

    def test_partial_point_does_not_protect_phase_from_observed_cycle_cold_start(self):
        road = "1700036"
        cross = {road: {
            "phase": {"6": "R", "5": "U", "8": "L", "7": "D"}, "Cycle": [[6, 5, 8, 7]],
            "LaneNo": {"D": {"1": "1B", "2": "1B", "3": "1A", "4": "1C"},
                       "U": {"1": "1B"}, "L": {"1": "1B"}, "R": {"1": "1B"}},
        }}
        programs = {road: {"2": {"phase": ["R", "U", "L", "D"],
                                 "min_pass_time": [35] * 4, "max_pass_time": [150] * 4}}}
        flow = {1200: {"pass": {"D": [0, 0, 40], "L": [0, 5], "R": [0, 8], "U": [0, 8]}}}
        extend = {1000 + t: [{"CrossId": road, "curStageNo": ("6", "5", "8", "7")[t // 40 % 4]}]
                  for t in range(600)}
        result = allocate_from_runtime_data(
            road, flow, extend, experience_table={road: {"D": {"50": [0, 0, 60]}}},
            cross_info=cross, road_info=programs, zero_demand_fallback=True,
        )
        self.assertTrue(result["runtime_input"]["quality_passed"])
        audit = result["runtime_input"]["cold_start"]
        self.assertEqual(audit["cold_phase_indexes"], [0, 1, 2, 3])
        self.assertEqual(audit["allocated_phase_times"], [35, 35, 35, 55])
        self.assertEqual(result["decisions"]["D"]["status"], "cold_start_observed_cycle")
        self.assertEqual(result["times"]["D"], 55)

    def test_moved_lanes_cannot_supply_own_related_or_road_fallback(self):
        road = "1700262"
        cross = {road: {"LaneNo": {"U": {"5": "1B", "7": "1A"}, "D": {"5": "1B"}}}}
        table = {road: {"U": {"42": [0, 0, 41]}, "D": {"43": [0, 0, 41]}}}
        result = allocate_from_runtime_data(
            road, {1000: {"pass": {"U": _vector(**{"5": 1, "7": 1})}}}, {},
            experience_table=table, cross_info=cross, zero_demand_fallback=True,
        )
        for direction in ("U", "UTL"):
            decision = result["decisions"][direction]
            self.assertEqual(decision["requested_flow"], 1)
            self.assertEqual(decision["status"], "fallback_missing_experience_points")
            self.assertEqual(decision["fallback_source"], "safe_fallback_time")
            self.assertEqual(decision["selected_green_time"], 30)
        self.assertEqual(result["runtime_input"]["cold_start"]["status"],
                         "insufficient_stable_stage_feedback")

    def test_positive_fallback_uses_donor_lanes_and_preserves_related_priority(self):
        road = "1700240"
        cross = {road: {"LaneNo": {"U": {"1": "1B", "2": "1A"}, "D": {"3": "1B"}}}}
        table = {road: {"D": {"55": [0, 0, 0, 8], "70": [0, 5]},
                        "UTL": {"60": [0, 6]}}}
        for related, expected_time, source in [
            (False, 55, "road_max_available_time"), (True, 40, "related_direction:UTL"),
        ]:
            with self.subTest(related=related):
                if related:
                    table[road]["UTL"]["40"] = [0, 0, 9]
                result = allocate_green_times(
                    road, {"U": [0, 3]}, table, cross, active_directions={"U"},
                )
                self.assertEqual(result["times"]["U"], expected_time)
                self.assertEqual(result["decisions"]["U"]["fallback_source"], source)

    def test_zero_demand_keeps_short_zero_capacity_point(self):
        result = allocate_green_times(
            "1700125", {"U": [0, 0]}, {"1700125": {"U": {"20": [0, 0]}}},
            {"1700125": {"LaneNo": {"U": {"1": "2A"}}}},
            active_directions={"U"}, zero_demand_fallback=True,
        )
        self.assertEqual(result["times"]["U"], 20)
        self.assertEqual(result["decisions"]["U"]["status"], "zero_demand_minimum_time")

    def test_runtime_three_argument_input_uses_full_window_flow(self):
        cross_info = {
            "1300069": {
                "phase": {"1": "U"},
                "LaneNo": {"U": {"1": "1A", "2": "1B"}},
                "Cycle": [],
            }
        }
        flow = {
            "1000": {"pass": {"U": _runtime_vector(**{"2": 7})}},
            "1599": {"pass": {"U": _runtime_vector(**{"2": 8})}},
        }
        extend = {
            1000.1: [{"CrossId": "1300069", "curStageNo": "1"}],
            1599.1: [{"CrossId": "1300069", "curStageNo": "1"}],
        }

        result = allocate_from_runtime_data(
            "1300069",
            flow,
            extend,
            experience_table=self.table,
            cross_info=cross_info,
        )

        self.assertEqual(result["runtime_input"]["normalization_mode"], "full_10min_window")
        self.assertEqual(result["flow_10min"]["U"][2], 15)
        self.assertEqual(result["decisions"]["U"]["requested_flow"], 15)
        self.assertEqual(result["times"]["U"], 30)
        self.assertEqual(len(result["time_vector"]), 10)

    def test_runtime_left_turn_reads_1a_lane_from_base_direction(self):
        cross_info = {
            "1300069": {
                "phase": {"1": "U"},
                "LaneNo": {"U": {"1": "1A", "2": "1B"}},
                "Cycle": [],
            }
        }
        flow = {
            "1000": {"pass": {"U": _runtime_vector(**{"1": 8})}},
        }
        extend = _extend("1300069", [1] * 600)

        result = allocate_from_runtime_data(
            "1300069",
            flow,
            extend,
            experience_table=self.table,
            cross_info=cross_info,
        )

        self.assertEqual(result["decisions"]["UTL"]["requested_flow"], 8)
        self.assertEqual(result["decisions"]["UTL"]["lane_indexes"], [1])
        self.assertEqual(result["times"]["UTL"], 20)

    def test_extend_is_evidence_and_cannot_zero_flow_direction(self):
        cross_info = {
            "1300069": {
                "phase": {"1": "U", "2": "UDL", "3": "LR"},
                "LaneNo": {
                    "U": {"1": "1A", "2": "1B"},
                    "L": {"2": "1B"},
                    "R": {"2": "1B"},
                },
                "Cycle": [],
            }
        }
        table = {
            "1300069": {
                "U": {"30": _vector(**{"2": 20})},
                "UTL": {"20": _vector(**{"1": 10})},
                "L": {"30": _vector(**{"2": 20})},
                "R": {"30": _vector(**{"2": 20})},
            }
        }
        # The stage stream only reports LR. U still has real flow and must
        # remain active; extend is evidence, not a flow-direction gate.
        flow = {
            "1000": {"pass": {"U": _runtime_vector(**{"1": 4, "2": 5})}},
        }
        extend = _extend("1300069", [3] * 600)

        result = allocate_from_runtime_data(
            "1300069",
            flow,
            extend,
            experience_table=table,
            cross_info=cross_info,
        )

        self.assertEqual(result["runtime_input"]["extend_directions"], ["L", "R"])
        self.assertEqual(
            result["runtime_input"]["flow_directions"],
            ["U", "UTL"],
        )
        self.assertGreater(result["times"]["U"], 0)
        self.assertGreater(result["times"]["UTL"], 0)
        self.assertGreater(result["times"]["L"], 0)
        self.assertGreater(result["times"]["R"], 0)

    def test_missing_table_point_uses_nonzero_safe_fallback(self):
        cross_info = {
            "1300069": {
                "phase": {},
                "LaneNo": {"U": {"2": "1B"}},
                "Cycle": [],
            }
        }
        flow = {
            "1000": {"pass": {"U": _runtime_vector(**{"2": 3})}},
        }
        extend = _extend("1300069", [1] * 600)

        result = allocate_from_runtime_data(
            "1300069",
            flow,
            extend,
            experience_table={"1300069": {}},
            cross_info=cross_info,
            safe_fallback_green_time=27,
        )

        decision = result["decisions"]["U"]
        self.assertEqual(result["times"]["U"], 27)
        self.assertEqual(decision["status"], "fallback_missing_experience_points")
        self.assertEqual(decision["fallback_source"], "safe_fallback_time")

    def test_extend_active_uncontrolled_direction_uses_safe_time(self):
        result = allocate_green_times(
            "1700125",
            {"U": _vector(**{"1": 50})},
            {"1700125": {"U": {"22": _vector(**{"1": 20})}}},
            {"1700125": {"LaneNo": {"U": {"1": "3A"}}}},
            active_directions={"U"},
            safe_fallback_green_time=26,
        )

        decision = result["decisions"]["U"]
        self.assertEqual(result["times"]["U"], 26)
        self.assertEqual(decision["requested_flow"], 0)
        self.assertEqual(
            decision["status"],
            "fallback_no_controlled_capacity_lanes",
        )
        self.assertEqual(decision["fallback_source"], "safe_fallback_time")
        self.assertEqual(decision["excluded_non_capacity_lanes"], {"1": "3A"})

    def test_direction_vector_order_is_fixed_and_legacy_slots_are_reserved(self):
        result = allocate_green_times(
            "1300069",
            {"U": _vector(**{"2": 1})},
            self.table,
            self.cross_info,
        )

        self.assertEqual(
            result["direction_time_vector"],
            [
                result["times"][direction]
                for direction in ("U", "D", "L", "R", "UTL", "DTL", "LTL", "RTL")
            ],
        )
        self.assertEqual(
            result["time_vector"][-2:],
            [0, 0],
        )

    def test_partial_runtime_window_scales_complete_cycles_to_10min(self):
        cross_info = {
            "1300069": {
                "phase": {"1": "U", "2": "U", "9": "P"},
                "LaneNo": {"U": {"1": "1A", "2": "1B"}},
                "Cycle": [[1, 2]],
            }
        }
        # Stage 9 on both edges makes the two 1->2 cycles fully bounded.
        stages = [9] + [1] * 5 + [2] * 5 + [1] * 5 + [2] * 5 + [9]
        extend = _extend("1300069", stages)
        flow = {
            "1005": {"pass": {"U": _runtime_vector(**{"2": 1})}},
            "1021": {"pass": {"U": _runtime_vector(**{"2": 99})}},
        }

        result = allocate_from_runtime_data(
            "1300069",
            flow,
            extend,
            experience_table=self.table,
            cross_info=cross_info,
        )

        runtime = result["runtime_input"]
        self.assertTrue(runtime["quality_passed"])
        self.assertEqual(runtime["normalization_mode"], "complete_cycle_scaled_to_10min")
        self.assertEqual(runtime["cycle"]["selected_cycle_count"], 2)
        self.assertEqual(runtime["cycle"]["selected_seconds"], 20)
        self.assertEqual(runtime["normalization_factor"], 30.0)
        self.assertEqual(runtime["flow_selection"]["selected_records"], 1)
        self.assertEqual(result["flow_10min"]["U"][2], 30)
        self.assertEqual(result["times"]["U"], 50)

    def test_partial_boundary_cycle_is_not_treated_as_complete(self):
        cross_info = {
            "1300069": {
                "phase": {"1": "U", "2": "D"},
                "LaneNo": {"U": {"2": "1B"}},
                "Cycle": [[2, 1]],
            }
        }
        # Like the attached sample: it starts in 1 and ends in 1, so 2->1
        # touches the right data boundary and is not a complete cycle.
        extend = _extend("1300069", [1] * 5 + [2] * 5 + [1] * 5)
        flow = {
            "1006": {"pass": {"U": _runtime_vector(**{"2": 3})}},
        }

        result = allocate_from_runtime_data(
            "1300069",
            flow,
            extend,
            experience_table=self.table,
            cross_info=cross_info,
        )

        runtime = result["runtime_input"]
        self.assertFalse(runtime["quality_passed"])
        self.assertEqual(
            runtime["normalization_mode"],
            "partial_window_unscaled_no_complete_cycle",
        )
        self.assertEqual(runtime["normalization_factor"], 1.0)
        self.assertEqual(result["flow_10min"]["U"][2], 3)

    def test_chuli_shuju_new_returns_legacy_vector(self):
        cross_info = {
            "1300069": {
                "phase": {"1": "U"},
                "LaneNo": {"U": {"2": "1B"}},
                "Cycle": [],
            }
        }
        flow = {
            "1000": {"pass": {"U": _runtime_vector(**{"2": 15})}},
        }
        extend = _extend("1300069", [1] * 600)

        schedule = chuli_shuju_new(
            "1300069",
            flow,
            extend,
            experience_table=self.table,
            cross_info=cross_info,
        )

        self.assertEqual(schedule[0], 30)
        self.assertEqual(len(schedule), 10)


if __name__ == "__main__":
    unittest.main()
