"""通州同放方向、分时总量、陈旧证据和实际发送报文的回归。"""

import io
import json
from contextlib import redirect_stdout
from datetime import datetime
from unittest import TestCase
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from datahub.result_sender import ResultSender
from datahub.result_warehouse import ResultWarehouse
from lib.controller_timetable import validate_controller_periods
from lib.control_functions.global_processors.flow_control import process_flow_intersection
from lib.control_functions.global_processors.phase_demand import _partial_reference_adjustable, adjust_phase_service
from lib.intersection_strategy import program_id_override
from lib.platform_flow_coverage import flow_dispatch_permission, sensor_layout_digest
from lib.platform_timetable import match_timetable_slot
from phase_check import PeriodDispatchGuard, phase_check, verify_flow_frame


ROAD = "1700035"
MORNING = datetime(2026, 11, 27, 8, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
AFTERNOON = MORNING + 5 * 3600
STATE = {"phase": ["LR", "U"], "min_pass_time": [20, 35], "max_pass_time": [120, 100]}
REFERENCE = {"start": "00:00", "end": "24:00", "phase_times": [60, 42], "max_total_green": 110}
IDLE = {"idle_seconds": 14, "service_floor_seconds": 30}
WAITING = {"residual_queue": True, "receiving_clear": True, "stage_seconds": 64}


def decide(
    *,
    road=ROAD,
    now=MORNING,
    row=REFERENCE,
    observed=("L", "R", "U"),
    stages=(IDLE, IDLE),
    phase_names=None,
    evidence_end=None,
    allowed=True,
    vector=None,
    static=None,
):
    config = dict(STATE)
    if row is not None:
        config["controller_periods"] = {"workday": [row]}
    vector = list(vector or ([50, 0, 48, 48] + [0] * 6))
    evidence = {
        "direction_vector": vector,
        "movement_flows": {d: 12 for d in observed},
        "phase_service": {
            "phase_names": phase_names or ["LR", "U"],
            "stages": list(stages),
            "valid_until": now + 60 if evidence_end is None else evidence_end,
        },
    }
    program = str(program_id_override(road))
    plan, report = process_flow_intersection(
        road,
        vector,
        {program: config},
        8,
        lambda _, selected: selected,
        Mock(),
        flow_evidence=evidence,
        decision_timestamp=now,
        observed_until={d: now + 50 for d in observed},
        allow_phase_adjustment=allowed,
        static_programs={program: static} if static else None,
    )
    return plan[:2] if plan else None, report["flow_dispatch"], config


class PhaseDemandTests(TestCase):
    def _short_feedback(self, *, slot_changes=None, service_changes=None, observed="LRU", recent_gap=None,
                        static=None, fixed=False):
        slot = {"program": "7", "start": "00:00", "end": "24:00",
                "stage_numbers": ["1", "2", "3"], "phase_times": [0, 60, 42]}
        config = {"phase": ["LR", "LR", "U"], "min_pass_time": [10, 20, 25], "max_pass_time": [90] * 3}
        programs, slot = match_timetable_slot(
            ROAD, {} if fixed else {"7": config}, AFTERNOON, {"stage_chains": {ROAD: {"7": slot["stage_numbers"]}}},
            slot, {"phase": {"1": "LR", "2": "LR", "3": "U"}}, {},
        )
        evidence = dict.fromkeys(observed, AFTERNOON + 60)
        permission = flow_dispatch_permission("7", programs["7"], evidence, AFTERNOON, schedule=slot, static=static)
        service = {"phase_names": ["U", "LR"], "stage_numbers": ["3", "2"],
                   "stages": [WAITING, IDLE], "valid_until": AFTERNOON + 30}
        permission["platform_schedule"] = {**slot, **(slot_changes or {})}
        return adjust_phase_service(slot["phase_times"], programs["7"], static, permission,
                                    {**service, **(service_changes or {})}, evidence, AFTERNOON, recent_gap=recent_gap)

    def test_short_feedback_aligns_names_and_stage_numbers_and_keeps_full_bound_indices(self):
        greens, proof = self._short_feedback(static={"1": [59, 90], "2": [20, 43]})
        self.assertEqual(greens, [0, 59, 43])
        self.assertEqual(proof["baseline_greens"], [0, 60, 42])
        self.assertEqual(proof["phases"], ["LR", "LR", "U"])
        self.assertEqual(proof["valid_until"], AFTERNOON + 30)
        self.assertIsNone(self._short_feedback(fixed=True))
        self.assertIsNone(self._short_feedback(slot_changes={"fixed_only": True}))

    def test_short_feedback_rejects_ambiguous_stale_or_unmatched_stage_evidence(self):
        for changes in (
            {"stage_numbers": None}, {"stage_numbers": ["3", "1"]}, {"stage_numbers": ["2", "3"]},
            {"phase_names": ["LR", "LR"]}, {"valid_until": AFTERNOON},
            {"phase_names": ["LR", "LR", "U"], "stages": [IDLE, IDLE, WAITING],
             "stage_numbers": ["1", "2", "3"]},
        ):
            with self.subTest(changes=changes):
                self.assertIsNone(self._short_feedback(service_changes=changes))
        for changes in ({"program": "8"}, {"phase_times": [10, 60, 42]}, {"phase_times": [0, 0, 42]}):
            with self.subTest(changes=changes):
                self.assertIsNone(self._short_feedback(slot_changes=changes))

    def test_short_feedback_excludes_placeholder_from_recent_gap_release_count(self):
        queue = {**WAITING, "receiving_clear": False, "queue_discharge_until": {"L": AFTERNOON + 20}}
        greens, proof = self._short_feedback(
            observed="U", service_changes={"stages": [IDLE, queue]},
            recent_gap={"L": {"valid_until": AFTERNOON + 22, "green": 62}},
        )
        self.assertEqual(greens, [0, 62, 39])
        self.assertEqual(proof["historical_movements"], ["L"])
        self.assertEqual(proof["valid_until"], AFTERNOON + 20)

    def test_partial_coverage_reference_plan_uses_observed_stage_feedback(self):
        row = {**REFERENCE, "mode": "reference"}
        # 整口有实测时参考方案保持原表。
        self.assertEqual(decide(row=row, observed=("L", "R", "U"))[0], [60, 42])
        # 只缺一个方向时，已观测阶段的排队反馈仍可加时，未观测阶段留在参考值。
        greens, proof, _ = decide(row=row, observed=("L",), stages=(WAITING, {}))
        self.assertEqual(greens, [63, 42])
        self.assertEqual(proof["mode"], "phase_service")
        self.assertEqual(proof["baseline_mode"], "reference")
        self.assertEqual(proof["baseline_greens"], [60, 42])
        self.assertEqual(proof["adjustment_basis"], "partial_reference")
        self.assertEqual(proof["checked_greens"], [63, 42])

    def test_partial_reference_adjustment_needs_missing_and_unfixed_program(self):
        permission = {"mode": "reference", "program": "5", "phases": ["LR", "U"],
                      "missing_approaches": ["R"], "platform_schedule": {"program": "5"}}
        self.assertTrue(_partial_reference_adjustable(permission, {"L": MORNING + 50}, MORNING))
        self.assertFalse(_partial_reference_adjustable(permission, {}, MORNING))
        self.assertFalse(_partial_reference_adjustable(
            {**permission, "missing_approaches": []}, {"L": MORNING + 50}, MORNING))
        self.assertFalse(_partial_reference_adjustable(
            {**permission, "platform_schedule": {"program": "5", "fixed_only": True}},
            {"L": MORNING + 50}, MORNING))

    def test_partial_peak_uses_verified_period_and_only_adds_on_real_queue(self):
        row = {**REFERENCE, "reference_source": "verified_history"}
        self.assertEqual(decide(row=row, observed=("L",))[0], [60, 42])
        for stage in ({**WAITING, "receiving_clear": False}, {"residual_queue": True}, IDLE):
            self.assertEqual(decide(row=row, observed=("L",), stages=(stage, {}))[0], [60, 42])
        greens, proof, _ = decide(row=row, observed=("L",), stages=(WAITING, WAITING))
        self.assertEqual(greens, [63, 42])
        self.assertEqual(proof["baseline_greens"], [60, 42])
        self.assertEqual(proof["period"]["reference_source"], "verified_history")
        self.assertEqual(proof["valid_until"], MORNING + 50)
        self.assertEqual(
            decide(
                row={k: v for k, v in row.items() if k != "max_total_green"},
                observed=("L",),
                stages=(WAITING, {}),
            )[0],
            [60, 42],
        )
        self.assertEqual(decide(row=row, observed=(), stages=(WAITING, WAITING))[0], [60, 42])
        self.assertIsNone(decide(row=None, observed=("L",))[0])

    def test_first_and_later_enrollments_use_the_same_peak_and_off_peak_rules(self):
        for road in ("1700125", "1700057", "2702794"):
            with self.subTest(road=road):
                self.assertEqual(decide(road=road, observed=("L",), stages=(WAITING, {}))[0], [63, 42])
                self.assertEqual(decide(road=road, now=AFTERNOON, row=None)[0], [45, 47])
                self.assertIsNone(decide(road=road, row=None, observed=("L",))[0])

    def test_off_peak_shortens_only_observed_stages_and_respects_total_and_stage_floors(self):
        plan, proof, _ = decide(now=AFTERNOON, row=None)
        self.assertEqual(plan, [45, 47])
        self.assertEqual(proof["mode"], "phase_service")
        self.assertEqual(decide(now=MORNING, row=None)[0], [48, 50])
        self.assertEqual(decide(now=AFTERNOON, observed=("L", "U"))[0], [60, 39])
        self.assertEqual(
            decide(
                now=AFTERNOON, observed=("L", "U"), stages=(IDLE, {**IDLE, "service_floor_seconds": 41})
            )[0],
            [60, 41],
        )
        self.assertEqual(decide(now=AFTERNOON, observed=("L", "U"), static={"1": [41, 100]})[0], [60, 41])
        self.assertEqual(
            decide(
                now=AFTERNOON,
                row=None,
                vector=[35, 0, 25, 25] + [0] * 6,
                stages=({**IDLE, "service_floor_seconds": 20}, {}),
            )[0],
            [25, 35],
        )
        self.assertEqual(decide(now=AFTERNOON, row={**REFERENCE, "traffic_period": "peak"})[0], [48, 50])

    def test_off_peak_can_transfer_unused_green_to_a_waiting_stage(self):
        greens, proof, _ = decide(now=AFTERNOON, row=None, stages=(IDLE, WAITING))
        self.assertEqual(greens, [45, 53])
        self.assertEqual(sum(greens), sum(proof["baseline_greens"]))
        self.assertEqual(
            decide(now=AFTERNOON, row=None, stages=(WAITING, IDLE), phase_names=["U", "LR"])[0], greens
        )

    def test_inactive_and_ambiguous_evidence_preserves_existing_control(self):
        for kwargs in (
            {"allowed": False},
            {"evidence_end": AFTERNOON},
            {"phase_names": ["U", "U"]},
            {"phase_names": ["unknown", "LR"]},
            {"stages": [{**IDLE, "service_floor_seconds": None}, {}]},
        ):
            plan, proof, _ = decide(now=AFTERNOON, row=None, **kwargs)
            self.assertEqual((plan, proof["mode"]), ([48, 50], "observed_flow"))
        self.assertEqual(decide(now=AFTERNOON, row={**REFERENCE, "mode": "reference"})[0], [60, 42])

    def test_repeated_sends_recheck_approved_row_band_expiry_layout_and_checked_greens(self):
        greens, proof, config = decide(observed=("L",), stages=(WAITING, {}))
        layout = {"jtll_ddbh": {"101": "L"}, "LaneNo": {}, "phase": {"1": "LR"}}
        proof["flow_layout_sha256"] = sensor_layout_digest(layout)
        frame = {"id": ROAD, "programID": 1, "phase": [{"duration": g} for g in greens]}
        with patch("phase_check.load_json_cached", return_value={ROAD: layout}):
            verify_flow_frame(ROAD, frame, proof, MORNING + 1, states={"1": config}, static={})
            for now, state, plan in (
                (MORNING + 50, config, frame),
                (MORNING + 1, {**config, "controller_periods": {}}, frame),
                (MORNING + 1, config, {**frame, "phase": [{"duration": 61}, {"duration": 42}]}),
                (
                    MORNING + 1,
                    {**config, "controller_periods": {"workday": [{**REFERENCE, "max_total_green": 105}]}},
                    frame,
                ),
            ):
                with self.assertRaises(ValueError):
                    verify_flow_frame(ROAD, plan, proof, now, states={"1": state}, static={})
            with self.assertRaises(ValueError):
                verify_flow_frame(
                    ROAD, frame, proof, MORNING + 1, states={"1": config}, static={"0": [20, 61]}
                )
        with (
            patch("phase_check.load_json_cached", return_value={ROAD: {**layout, "phase": {"1": "U"}}}),
            self.assertRaises(ValueError),
        ):
            verify_flow_frame(ROAD, frame, proof, MORNING + 1, states={"1": config}, static={})

    def test_configured_operator_offset_takes_precedence_at_normal_coordinator(self):
        from lib import Global_intersection_coordinate as control

        vector = [50, 0, 48, 48] + [0] * 6
        evidence = {
            "direction_vector": vector,
            "movement_flows": {"L": 12, "R": 12, "U": 12},
            "phase_service": {
                "phase_names": ["LR", "U"],
                "stages": [IDLE, IDLE],
                "valid_until": AFTERNOON + 20,
            },
        }
        with (
            patch.object(control, "video_flow_road", {int(ROAD)}),
            patch.object(control, "inter_road_state", {}),
            patch.object(control, "intern_road_id", set()),
            patch.object(
                control, "apply_special_intersection_adjustments", side_effect=lambda plans, *args: plans
            ),
            patch.object(control, "load_enabled_green_wave_corridors", return_value=[]),
            patch("time.time", return_value=AFTERNOON),
            redirect_stdout(io.StringIO()),
        ):
            for offset, expected, mode in ((0, [45, 47], "phase_service"), (7, [55, 50], "observed_flow")):
                ctx = {
                    "flow_observed_until": dict.fromkeys(("L", "R", "U"), AFTERNOON + 90),
                    "platform_flow_evidence": evidence,
                }
                manual = {
                    "Cross_id": ROAD,
                    "Change_id": "1",
                    "IS_work_day": "yes",
                    "time_during_start": "00:00",
                    "time_during_end": "23:50",
                    "phase_offset": [offset, 0],
                }
                with (
                    self.subTest(offset=offset),
                    patch("lib.floating_value._load_floating_value", return_value=[manual]),
                ):
                    final = control.coordinate_flow_roads({ROAD: vector.copy()}, {ROAD: ctx}, {}, {})
                    self.assertEqual((final[ROAD][:2], ctx["flow_dispatch"]["mode"]), (expected, mode))

    def test_slow_send_uses_only_the_still_valid_baseline_from_this_batch(self):
        greens, proof, config = decide(now=AFTERNOON, row=None, evidence_end=AFTERNOON + 5)
        layout = {"jtll_ddbh": {"101": "L"}, "LaneNo": {}, "phase": {"1": "LR"}}
        proof["flow_layout_sha256"] = sensor_layout_digest(layout)
        stages = [{"duration": green} for green in greens]
        frame = {"additional": {"tlLogic": {"id": ROAD, "programID": 1, "phase": stages}}}
        store = ResultWarehouse()
        store.replace([frame], batch_id="original", flow_permissions={ROAD: proof})
        writer, client = Mock(), Mock()
        guard = PeriodDispatchGuard(store.flow_permission)
        sender = ResultSender(writer=writer, select_frame=guard.select_frame)
        with (
            patch("phase_check.load_json_cached", return_value={ROAD: layout}),
            patch("phase_check._load_road_info_config", return_value={ROAD: {"1": config}}),
            patch("phase_check.get_intersection_result_config", return_value={}),
            patch("phase_check.time.time", return_value=AFTERNOON + 6),
        ):
            sender.send_batch([client], [frame], batch_id="original")
            sent = json.loads(client.sendall.call_args.args[0])
            self.assertEqual([s["duration"] for s in sent["additional"]["tlLogic"]["phase"]], [48, 50])
            self.assertNotIn("AITC_TIMING_SOURCE", sent)
            logged = writer.write_send_result.call_args.args[0]
            self.assertEqual(logged["AITC_TIMING_SOURCE"], "phase_service_expired_baseline")
            self.assertEqual(logged["AITC_DECISION_BATCH_ID"], "original")
            self.assertEqual([s["duration"] for s in stages], [45, 47])
            self.assertFalse(guard.allows(frame, "original"))
            self.assertIsNone(guard.select_frame(frame, "original", checked_at=AFTERNOON + 51))
            store.replace([], batch_id="replacement")
            self.assertIsNone(guard.select_frame(frame, "original"))

    def test_period_limit_applies_even_without_service_observations(self):
        row = {"start": "07:00", "end": "09:00", "max_total_green": 80, "min_phase_times": [35, 35]}
        config = {**STATE, "controller_periods": {"workday": [row]}}
        with patch("phase_check._load_road_info_config", return_value={ROAD: {"1": config}}):
            checked, report = phase_check(
                {ROAD: [70, 60] + [0] * 7 + [1]}, config_snapshot={}, checked_at=MORNING
            )
        self.assertEqual(sum(checked[ROAD][:2]), 80)
        self.assertGreaterEqual(min(checked[ROAD][:2]), 35)
        self.assertEqual(report[ROAD]["check_status"], 0)
        for change in (
            {"traffic_period": "other"},
            {"reference_source": "guessed"},
            {"max_total_green": True},
            {"max_total_green": 90},
            {"min_phase_times": [65, 40]},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_controller_periods({"workday": [{**REFERENCE, **change}]}, 2, [120, 100], [20, 35])
