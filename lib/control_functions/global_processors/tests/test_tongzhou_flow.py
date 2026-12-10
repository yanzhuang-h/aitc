import json
from pathlib import Path
import unittest

from lib.intersection_strategy import PLATFORM_PHASE_ROAD_IDS, program_id_override
from lib.road_groups import TONGZHOU_19, TONGZHOU_49, road_group
from lib.control_functions.global_processors.flow_control import (
    process_flow_intersection, select_flow_control_state,
)
from lib.control_functions.global_processors.phase_adapter import (
    allocate_phase_times, phase_bounds,
)

ROOT = Path(__file__).resolve().parents[4]


def config(phases, lows=None, highs=None):
    return {"phase": phases + [0] * (10-len(phases)),
            "min_pass_time": lows or [5] * len(phases),
            "max_pass_time": highs or [200] * len(phases)}


class TongzhouFlowTests(unittest.TestCase):
    def test_batch_membership_matches_onboarding_registry(self):
        registered = json.loads((ROOT / "lib/plan_id_overrides.json").read_text())
        self.assertTrue((TONGZHOU_19 | TONGZHOU_49) <= registered.keys())
        self.assertEqual(PLATFORM_PHASE_ROAD_IDS, {rid for rid, entry in registered.items()
                                                  if isinstance(entry, dict) and "program_id" in entry})
        self.assertEqual(len(TONGZHOU_19), 19)
        self.assertTrue(TONGZHOU_19.isdisjoint(TONGZHOU_49))
        self.assertEqual(road_group("1700125"), "tongzhou")
        self.assertEqual(road_group(1700267), "tongzhou")
        self.assertIsNone(road_group("1300069"))

    def test_platform_ids_are_not_legacy_direction_selectors(self):
        states = {"1": config(["UD", "LR"]), "2": config(["U", "D", "LR"])}
        for direction in ("U", "D", "L", "R"):
            demand = dict.fromkeys(("U", "D", "L", "R"), 0)
            demand[direction] = 100
            self.assertEqual(select_flow_control_state("1700267", demand, states, 17), "1")

    def test_all_registered_configs_select_existing_default_and_convert(self):
        roads = json.loads((ROOT / "lib/road_info.json").read_text())
        for rid in sorted(PLATFORM_PHASE_ROAD_IDS):
            with self.subTest(road=rid):
                source = [80, 60, 100, 70, 20, 15, 25, 20, 0, 0]
                if str(program_id_override(rid)) not in roads[rid]:
                    # 重编方案号后，缺时段表时继续接收观测，不能猜一个新编号发送。
                    result, report = process_flow_intersection(
                        rid, source, roads[rid], 17, lambda road, state: state,
                        lambda road: {}, observed_until={})
                    self.assertIsNone(result)
                    self.assertEqual(report["flow_dispatch"]["mode"], "withheld")
                    continue
                result, report = process_flow_intersection(
                    rid, source, roads[rid], 17,
                    lambda road, state: state, lambda road: {})
                self.assertTrue(report["success"], report)
                program = program_id_override(rid)
                self.assertEqual(report["state"], str(program))
                phases, lows, highs = phase_bounds(roads[rid][str(program)])
                self.assertEqual(len(result), 10)
                self.assertEqual(result[9], program)
                self.assertEqual(result[len(phases):9], [0] * (9-len(phases)))
                for value, low, high in zip(result, lows, highs):
                    self.assertLessEqual(low, value)
                    self.assertLessEqual(value, high)
                self.assertEqual(source, [80, 60, 100, 70, 20, 15, 25, 20, 0, 0])

    def test_single_release_and_shared_phase_do_not_duplicate_demand(self):
        times, report = allocate_phase_times(
            {"U": 80, "D": 60, "UTL": 20}, config(["U", "UD"]))
        self.assertEqual(times, [20, 60])
        self.assertEqual(report["served_movement_times"], {"U": 80, "D": 60, "UTL": 20})
        self.assertEqual(report["unmet_movement_times"], {})

    def test_platform_order_controls_output(self):
        times, _ = allocate_phase_times(
            {"U": 40, "D": 30, "L": 80, "R": 70}, config(["LR", "UD"]))
        self.assertEqual(times, [80, 40])

    def test_repeated_phases_share_total_demand(self):
        times, _ = allocate_phase_times(
            {"L": 100, "R": 80}, config(["LR", "LR"]))
        self.assertEqual(times, [50, 50])

    def test_dedicated_left_and_single_release_use_training_incidence(self):
        times, report = allocate_phase_times(
            {"R": 55, "L": 25, "RTL": 90, "LTL": 40},
            config(["LR", "R", "LRL"]))
        self.assertEqual(sum(times), 115)
        self.assertEqual(times[0], 25)
        self.assertGreaterEqual(times[0] + times[1], 55)
        self.assertGreaterEqual(times[1] + times[2], 90)
        self.assertGreaterEqual(times[2], 40)
        self.assertEqual(report["unmet_movement_times"], {})

    def test_uses_tighter_platform_max_and_reports_unserved_demand(self):
        state = config(["UD"], [10], [200])
        state["platform_max_pass_time"] = [50]
        times, report = allocate_phase_times({"U": 100, "D": 80}, state)
        self.assertEqual(times, [50])
        self.assertEqual(report["unmet_movement_times"], {"U": 50, "D": 30})

    def test_invalid_phase_layout_or_bounds_fails_explicitly(self):
        for state in (config(["UNKNOWN"]), config(["UD", 0, "LR"]),
                      config(["UD"], [60], [50])):
            with self.subTest(state=state), self.assertRaises(ValueError):
                phase_bounds(state)

    def test_forced_program_is_honored_and_uses_its_own_order(self):
        roads = {"1": config(["UD", "LR"]), "2": config(["LR", "UD"])}
        plan, report = process_flow_intersection(
            "1700267", [40,30,80,70,0,0,0,0,0,0], roads, 17,
            lambda road, state: "2", lambda road: {})
        self.assertTrue(report["success"])
        self.assertEqual(plan[:2], [80,40])
        self.assertEqual(plan[9], 2)

    def test_empty_candidate_uses_bounded_default_timetable(self):
        plan, report = process_flow_intersection(
            "2705189", [0]*10, {"1": config(["LR", "UD"])}, 17,
            lambda road, state: state, lambda road: {"17": [30,40]+[0]*8})
        self.assertEqual(plan, [30,40]+[0]*7+[1])
        self.assertEqual(report["fallback"], "time_schedule")

    def test_forced_program_never_reuses_different_layout_timetable(self):
        plan, report = process_flow_intersection(
            "2705189", [0]*10,
            {"1": config(["LR", "UD"]), "2": config(["U", "D", "LR"])}, 17,
            lambda road, state: "2", lambda road: self.fail("wrong program timetable"))
        self.assertTrue(report["success"])
        self.assertEqual(plan[:3], [20,20,20])
        self.assertEqual(report["fallback"], "forced_program_minimums")

    def test_output_program_resolution_preserves_selected_platform_program(self):
        from lib.intersection_strategy import resolve_output_program_id
        self.assertEqual(resolve_output_program_id("1700267", 2), 2)
        self.assertEqual(resolve_output_program_id("1700267", 0), 0)

    def test_forced_program_layout_survives_actual_payload_formatting(self):
        import Lambdas
        from runtime.result_formatter import format_result
        states = {"1": config(["UD", "LR"]), "2": config(["LR", "UD"])}
        plan, report = process_flow_intersection(
            "1700267", [40,30,80,70,0,0,0,0,0,0], states, 17,
            lambda road, state: "2", lambda road: {})
        self.assertTrue(report["success"])
        payload = format_result("1700267", plan, [0]*4, [], lambdas_module=Lambdas)
        logic = payload["additional"]["tlLogic"]
        self.assertEqual(logic["programID"], 2)
        self.assertEqual([phase["duration"] for phase in logic["phase"]], [80,40])

    def test_invalid_program_does_not_return_direction_vector(self):
        plan, report = process_flow_intersection(
            "2705189", [30]*8+[0,0], {"1": config(["UD", "LR"])}, 17,
            lambda road, state: "9", lambda road: {})
        self.assertTrue(report["success"])
        self.assertEqual(plan, [30,30]+[0]*7+[1])
        self.assertEqual(report["fallback"], "validated_default_minimums")
        self.assertIn("missing", report["error"])

    def test_phase_aliases_and_pedestrian_phase_are_supported(self):
        for phases in (["DU", "RL", "P"], ["UD1", "UD2", "LR1", "LR2"]):
            times, audit = allocate_phase_times({"U":80,"D":60,"L":60,"R":50}, config(phases))
            self.assertTrue(all(5 <= t <= 200 for t in times))
            self.assertEqual(audit["unmet_movement_times"], {})

    def test_bounded_cycle_completion_is_not_overwritten_by_legacy_completion(self):
        from lib.control_functions.global_processors.finalization import complete_minimum_cycle, finalize_plan_values
        state = config(["UD", "LR"], [5,5], [20,20])
        times, audit = allocate_phase_times({}, state)
        self.assertEqual(times, [20,20])
        self.assertEqual(audit["unmet_minimum_cycle_seconds"], 20)
        plans = {"1700267": times+[0]*7+[1]}
        self.assertEqual(complete_minimum_cycle(plans)["1700267"][:2], [20,20])
        plans["1700267"][0] = 100
        plans, _ = finalize_plan_values(plans, road_info={"1700267":{"1":state}})
        self.assertEqual(plans["1700267"][:2], [20,20])

    def test_first_batch_1700125_uses_its_registered_bounds(self):
        from test.fixtures.v2_baseline_controller import replay_config
        roads = replay_config("road_info")
        plan, report = process_flow_intersection(
            "1700125", [30,30,4,4,0,0,30,30,0,0], roads["1700125"], 16,
            lambda road, state: state, lambda road: {})
        self.assertEqual(plan[:3], [55,32,40])
        self.assertEqual(report["state"], "0")
        self.assertEqual(report["road_group"], "tongzhou")


    def test_first_batch_floating_adjustment_is_clamped_and_recorded(self):
        from unittest.mock import patch
        from lib.control_functions.global_processors.finalization import finalize_plan_values

        plans = {"1700125": [98.9, 32.1, 40.8] + [0] * 7}
        state = config(["LR", "LRL", "UD"], [55, 32, 40], [98, 55, 50])
        floating_report = {"applied": True}

        def apply_offset(values, return_report):
            self.assertTrue(return_report)
            values["1700125"][0] += 4
            return values, floating_report

        with patch(
            "lib.control_functions.global_processors.finalization.apply_floating_value",
            side_effect=apply_offset,
        ), self.assertLogs("FlowControl", level="INFO") as captured:
            result, report = finalize_plan_values(
                plans, road_info={"1700125": {"0": state}},
            )

        self.assertEqual(result["1700125"], [98, 32, 40] + [0] * 7)
        self.assertIs(report, floating_report)
        record = json.loads(captured.records[0].getMessage().split(" ", 1)[1])
        self.assertEqual(record["road_group"], "tongzhou")
        self.assertEqual(record["state"], "0")
        self.assertEqual(record["phase_names"], ["LR", "LRL", "UD"])
        self.assertEqual(record["output_phase_vector"], result["1700125"])
        self.assertTrue(record["is_final"])
        self.assertEqual(record["bounded_phase_changes"], [{"index": 0, "before": 102, "after": 98}])

    def test_missing_first_batch_program_cannot_borrow_another_program(self):
        from unittest.mock import Mock
        timetable = Mock()
        plan, report = process_flow_intersection(
            "1700125", [60, 32, 40] + [0] * 7, {"9": config(["UD"])}, 8,
            lambda road, state: state, timetable, observed_until={}, decision_timestamp=12345,
        )
        self.assertIsNone(plan)
        self.assertEqual(report["flow_dispatch"]["mode"], "withheld")
        timetable.assert_not_called()

    def test_first_batch_rejects_a_hole_in_the_configured_stage_chain(self):
        from lib.control_functions.global_processors.finalization import finalize_plan_values
        plans = {"1700125": [60, 0, 40] + [0] * 7}
        with self.assertRaises(ValueError):
            finalize_plan_values(plans, road_info={"1700125": {"0": config(["LR", 0, "UD"])}})

if __name__ == "__main__":
    unittest.main()
