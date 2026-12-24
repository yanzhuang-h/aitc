"""平台同步的分时配时在最终选中方案上生效。"""

import json
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from lib.control_functions.global_processors.flow_control import process_flow_intersection
from lib.control_functions.global_processors.phase_adapter import phase_flow_evidence
from lib.data_ANS.flow_allocator_shadow import select_pilot_schedule
from lib.controller_timetable import validate_controller_periods
from phase_check import PeriodDispatchGuard, _load_road_info_config, phase_check
from safety.service import ControlSafetyEngine


def period(start, end, *times):
    return {"start": start, "end": end, "phase_times": list(times)}


def timestamp(clock):
    return datetime.fromisoformat(clock + "+08:00").timestamp()


class ControllerTimetableTests(TestCase):
    def setUp(self):
        self.periods = {"workday": [period("07:00", "09:30", 58, 42), period("09:30", "11:00", 36, 40)],
                        "weekend": [period("23:30", "06:15", 40, 36)]}
        self.config = {"phase": ["LR", "U"], "min_pass_time": [20, 35], "max_pass_time": [100, 100],
                       "controller_periods": self.periods}
        self.plans = {"1": self.config}
        self.vector = [53, 0, 28, 28] + [0] * 6

    def plan(self, clock="2026-11-27T08:00", *, vector=None, movements=None, forced="1", cold=None,
             evidence_vector=None, issue=None):
        vector = self.vector if vector is None else vector
        evidence = {"direction_vector": self.vector if evidence_vector is None else evidence_vector,
                    "movement_flows": {"L": 65, "R": 0} if movements is None else movements,
                    "input_issue": issue}
        plan, audit = process_flow_intersection(
            "1700035", vector, self.plans, int(clock[11:13]), lambda _, default: forced, lambda _: {},
            decision_timestamp=timestamp(clock), cold_start_phase_plan=cold, flow_evidence=evidence,
        )
        self.assertTrue(audit["success"], audit)
        return plan[:2], audit

    def test_current_program_partial_flow_reference_and_recovery(self):
        times, audit = self.plan()
        self.assertEqual(times, [58, 42])
        self.assertEqual(audit["missing_movements"], {"1": ["R"], "2": ["U"]})
        self.assertEqual(audit["timing_source"], "controller_period")
        self.assertEqual(self.plan(movements={"L": 65, "R": 30, "U": 9})[0], [28, 53])
        self.assertEqual(self.plan(vector=[0] * 10)[0], [58, 42])
        self.assertEqual(self.plan(movements={"L": 65, "R": 30, "U": 9},
                                   issue="insufficient_stable_stage_feedback")[0], [58, 42])
        # Coordinate can change the candidate before flow processing.
        self.assertEqual(self.plan(vector=[43, 0, 39, 39] + [0] * 6)[0], [39, 43])

    def test_unobserved_approach_distinguishes_single_release_from_dedicated_left(self):
        self.assertEqual(phase_flow_evidence("R", {"RTL": 20}), (20, []))
        self.assertEqual(phase_flow_evidence("LR", {"L": 20}), (20, ["R"]))
        self.assertEqual(phase_flow_evidence("UDL", {"UTL": 15}), (15, ["DTL"]))

    def test_period_boundaries_calendar_and_clear(self):
        for clock, expected in (("2026-11-27T06:59", [28, 53]), ("2026-11-27T07:00", [58, 42]),
                                ("2026-11-27T09:29", [58, 42]), ("2026-11-27T09:30", [36, 40]),
                                ("2026-11-28T08:00", [28, 53]), ("2026-11-28T23:30", [40, 36]),
                                ("2026-11-29T06:14", [40, 36]), ("2026-11-29T06:15", [28, 53]),
                                ("2026-10-01T23:30", [40, 36]), ("2026-10-02T06:14", [40, 36])):
            with self.subTest(clock=clock):
                self.assertEqual(self.plan(clock)[0], expected)
        del self.config["controller_periods"]
        self.assertEqual(self.plan()[0], [28, 53])

    def test_friday_night_period_continues_on_saturday_and_no_evidence_uses_reference(self):
        self.periods["workday"].append(period("23:00", "02:15", 64, 36))
        plan, report = process_flow_intersection(
            "1700035", self.vector, self.plans, 1, lambda _, state: state, lambda _: {},
            decision_timestamp=timestamp("2026-11-28T01:30"),
        )
        self.assertEqual(plan[:2], [64, 36])
        self.assertEqual(report["controller_period"]["day_type"], "workday")
        self.assertEqual(report["reference_reason"], "flow_evidence_unavailable")

    def test_forced_program_uses_own_reference_and_effective_bounds(self):
        self.plans["2"] = {**self.config, "phase": ["U", "LR"], "platform_max_pass_time": [45, 100],
                           "controller_periods": {"workday": [period("07:00", "09:30", 55, 25)]}}
        times, audit = self.plan(forced="2")
        self.assertEqual(times, [45, 35])
        self.assertEqual(audit["controller_period"]["phase_times"], [55, 25])
        del self.plans["2"]["controller_periods"]
        self.assertNotEqual(self.plan(forced="2")[1].get("timing_source"), "controller_period")

    def test_full_flow_with_no_experience_uses_reference_budget_in_program_order(self):
        cold = {"phase_names": ["U", "LR"], "program_ids": ["1"], "phase_times": [53, 28],
                "flow_weights": [10, 70], "direction_vector": self.vector}
        times, audit = self.plan(movements={"U": 10, "L": 70, "R": 20}, cold=cold)
        self.assertEqual(times, [65, 35])
        self.assertEqual(audit["allocated_budget"], 100)
        self.assertEqual(audit["timing_source"], "controller_period_flow_budget")

    def test_repeated_stages_keep_the_controller_split_when_only_movement_totals_are_known(self):
        self.plans["1"] = {**self.config, "phase": ["LR", "RL"]}
        cold = {"phase_names": ["LR", "RL"], "program_ids": ["1"], "phase_times": [45, 45],
                "flow_weights": [70, 70], "direction_vector": self.vector}
        times, audit = self.plan(movements={"L": 70, "R": 20}, cold=cold)
        self.assertEqual(times, [58, 42])
        self.assertEqual(audit["reference_reason"], "repeated_phase_movements")

    def test_nonpilot_cold_start_keeps_reference_when_a_stage_has_zero_flow_weight(self):
        now = timestamp("2026-12-08T14:42")
        config = {"phase": ["U", "L"], "min_pass_time": [25, 25], "max_pass_time": [100, 100]}
        slot = {**period("09:30", "16:30", 50, 35), "program": "3", "stage_numbers": ["5", "8"]}
        vector = [25, 0, 60] + [0] * 7
        feedback = {"phase_names": ["U", "L"], "phase_times": [25, 60], "program_ids": ["3"],
                    "direction_vector": vector}

        idle = {"phase_names": ["U", "L"], "valid_until": now + 30,
                "stages": [{}, {"idle_seconds": 10, "service_floor_seconds": 30}]}

        queued = {"phase_names": ["U", "L"], "valid_until": now + 30,
                  "stages": [{"residual_queue": True, "receiving_clear": True, "stage_seconds": 50}, {}]}

        for weights, service, limit, expected, source in (
            ([1, 0], None, None, [50, 35], "controller_period"),
            ([1, 1], None, None, [43, 42], "controller_period_flow_budget"),
            ([1, 0], idle, None, [50, 32], "phase_service"),
            ([1, 0], queued, None, [50, 35], "controller_period"),
            ([1, 0], queued, 88, [53, 35], "phase_service"),
        ):
            with self.subTest(weights=weights, source=source, limit=limit):
                with patch("lib.control_functions.global_processors.flow_control.uses_fine_turn", return_value=False):
                    state = dict(config)
                    if limit is not None:
                        state["controller_periods"] = {"workday": [{**period("09:30", "16:30", 50, 35),
                                                                     "max_total_green": limit}]}
                    programs = {"3": state}
                    evidence = {"direction_vector": vector, "movement_flows": dict(zip(("U", "L"), weights)),
                                "phase_service": service}
                    plan, audit = process_flow_intersection(
                        "1700035", vector, programs, 14, lambda _, state: state, lambda _: {},
                        cold_start_phase_plan={**feedback, "flow_weights": weights},
                        flow_evidence=evidence,
                        decision_timestamp=now, observed_until={"U": now + 50, "L": now + 50},
                        resolved_timetable=(programs, slot),
                    )
                    self.assertEqual(plan[:2], expected)
                    self.assertEqual(plan[9], 3)
                    self.assertEqual(audit["flow_dispatch"]["mode"],
                                     "phase_service" if source == "phase_service" else "observed_flow")
                    self.assertEqual(audit["timing_source"], source)
                    if 0 in weights:
                        self.assertEqual(audit["reference_reason"], "zero_phase_flow_weight")

    def test_selector_carries_only_selected_candidate_evidence_to_dispatch(self):
        record = {"selected_schedule": self.vector, "status": "ok", "selected_schedule_source": "new",
                  "cold_start": {"status": "usable_experience_preserved"},
                  "decisions": {"L": {"lane_indexes": [1], "requested_flow": 65},
                                "R": {"lane_indexes": [1], "requested_flow": 0},
                                "U": {"lane_indexes": [], "requested_flow": 0}}}
        coordinate = {}
        with patch("lib.data_ANS.flow_allocator_shadow.record_shadow_comparison", return_value=record), \
                patch("lib.data_ANS.flow_allocator_shadow._pilot_mode", return_value="new"):
            vector = select_pilot_schedule("1700035", [0] * 10, {}, {}, coordinate_set=coordinate)
        plan, audit = process_flow_intersection(
            "1700035", vector, self.plans, 8, lambda _, state: state, lambda _: {},
            flow_evidence=coordinate["platform_flow_evidence"], decision_timestamp=timestamp("2026-11-27T08:00"),
        )
        self.assertEqual(plan[:2], [58, 42])
        self.assertEqual(audit["missing_movements"], {"1": ["R"], "2": ["U"]})

    def test_peak_floor_repairs_incident_and_stale_broadcast_at_boundary(self):
        road = "1700035"
        hour = timestamp("2026-11-27T07:00")
        self.periods["workday"][0]["min_phase_times"] = [45, 35]
        static = {road: {"1": {"0": [20, 100], "1": [40, 100]}}}
        dispatcher = ControlSafetyEngine(config_supplier=lambda: static, phase_check=phase_check)
        original = [20, 42] + [0] * 7 + [1]

        def frame(intersection, *times):
            return {"additional": {"tlLogic": {"id": intersection, "programID": 1,
                    "phase": [{"duration": t} for t in times]}}}

        guard = PeriodDispatchGuard()

        def eligible(frames, *, checked_at, batch_id=None):
            return [f for f in frames if guard.allows(f, batch_id, checked_at=checked_at)]

        old, current, other = frame(road, 20, 42), frame(road, 45, 42), frame("1300069", 20, 42)
        with patch("phase_check._load_road_info_config", return_value={road: self.plans}), \
                patch("phase_check.get_intersection_result_config", return_value=static), \
                patch("phase_check.time.time", return_value=hour):
            final, reports = dispatcher.finalize({road: original})
            self.assertEqual(final[road][:2], [45, 42])
            self.assertEqual(original[:2], [20, 42])
            self.assertEqual(reports[road]["controller_period"]["min_phase_times"], [45, 35])
            self.assertEqual(eligible([old, other], checked_at=hour-1), [old, other])
            self.assertEqual(eligible([old, other], checked_at=hour), [other])
            later = timestamp("2026-11-27T10:00")
            self.assertEqual(eligible([old, other], checked_at=later), [other])
            self.assertEqual(eligible([old, other], checked_at=later, batch_id="new"), [old, other])
            self.assertEqual(eligible([current, other], checked_at=hour), [current, other])
            self.assertEqual(eligible([frame(road), other], checked_at=hour), [other])
            static[road]["1"]["0"] = [20, 40]
            final, reports = dispatcher.finalize({road: original})
            self.assertEqual(final[road], [0] * 10)
            self.assertIn("invalid_period_phase_bounds", reports[road]["fallback_reason"])
            self.assertEqual(eligible([current, other], checked_at=hour), [other])

    def test_fixed_reference_and_missing_reference_report(self):
        self.periods["workday"][0]["mode"] = "reference"
        flows = {"L": 45, "R": 30, "U": 10}
        self.assertEqual(self.plan(vector=[25] * 4 + [0] * 6, movements=flows)[0], [58, 42])
        self.assertEqual(self.plan(movements=flows)[1]["reference_reason"], "scheduled_reference")
        self.assertEqual(self.plan("2026-11-27T09:30", movements=flows)[0], [28, 53])
        self.periods["workday"][0] = {"start": "07:00", "end": "09:30", "min_phase_times": [45, 35]}
        self.assertEqual(self.plan()[1]["reference_unavailable"]["missing_movements"], {"1": ["R"], "2": ["U"]})
        static = {"1700035": {"1": {"0": [50, 100]}}}
        with patch("phase_check._load_road_info_config", return_value={"1700035": self.plans}):
            final, _ = phase_check({"1700035": [20, 42] + [0] * 7 + [1]}, config_snapshot=static,
                                   checked_at=timestamp("2026-11-27T07:00"))
            self.assertEqual(final["1700035"][:2], [50, 42])

    def test_floor_validation_at_sync(self):
        for extra in ({"min_phase_times": [45]}, {"min_phase_times": [-1, 35]},
                      {"min_phase_times": [True, 35]}, {"min_phase_times": [45, 35], "phase_times": None}, {"min_phase_times": [101, 35]},
                      {"min_phase_times": [45, 35], "phase_times": [40, 42]},
                      {"mode": "reference", "min_phase_times": [45, 35]},
                      {"mode": "reference", "phase_times": [30, 15]},
                      {"mode": "reference", "phase_times": [101, 35]}, {"mode": "invalid"}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                validate_controller_periods({"workday": [{"start": "07:00", "end": "09:30", **extra}]},
                                            2, [100, 100])

    def test_invalid_config_refresh_retains_last_readable_peak_rules(self):
        with TemporaryDirectory() as temp:
            file = Path(temp) / "road_info.json"
            original = {"1700035": self.plans}
            file.write_text(json.dumps(original))
            with patch("app.paths.ROAD_INFO_PATH", file):
                self.assertEqual(_load_road_info_config(), original)
                file.write_text('{"1700035":')
                self.assertEqual(_load_road_info_config(), original)
                file.write_text(json.dumps({"1700035": {"1": {"controller_periods": "invalid"}}}))
                self.assertEqual(_load_road_info_config(), original)
                file.write_text("{}")
                self.assertEqual(_load_road_info_config(), {})

    def test_sync_rejects_fixed_reference_outside_current_server_bounds(self):
        from lib.road_info_functions import _normalize_road_info
        fields = {**self.config, "platform_max_pass_time": [100, 100],
                  "platform_min_pass_time": [20, 35], "phase_weight": [1, 1]}
        fields["controller_periods"] = {"workday": [{**period("07:00", "09:00", 58, 42),
                                                      "mode": "reference"}]}
        with patch("phase_check.get_intersection_result_config",
                   return_value={"1700035": {"1": {"0": [20, 50]}}}), self.assertRaises(ValueError):
            _normalize_road_info({"Cross_id": "1700035", "road_info": {"1": fields}})
