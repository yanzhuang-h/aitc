"""两表同步、路口命中与实际发送复核。测试只使用临时配置。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from app import paths
from datahub.config_sync import ConfigSyncManager
from lib import cross_info_functions, intersection_strategy
from lib._local_json_store import write_json_object
from lib.data_ANS.flow_time_allocator import allocate_from_runtime_data
from lib.control_functions.global_processors.flow_control import process_flow_intersection
from lib.nacos_config_sync import NacosControllerTimetableSync
from lib.platform_timetable import compile_timetable, observation_patterns, scheduled_period_at
from phase_check import PeriodDispatchGuard, verify_flow_frame
from test.fixtures.v2_baseline_controller import FIXED_TIME


ROAD = "1700035"
STAGES = [{"seqNo": "2", "stageNo": "102", "stageTime": "42"},
          {"seqNo": "1", "stageNo": "101", "stageTime": "61"}]
STATE = {"phase": ["LR", "U"], "min_pass_time": [20, 35], "max_pass_time": [100, 100]}


class PlatformTimetableTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.snapshot = root / "tables.json"
        self.cross = root / "cross.json"
        self.enterContext(patch.object(paths, "CONTROLLER_TIMETABLE_PATH", self.snapshot))
        self.enterContext(patch.object(cross_info_functions, "CROSS_INFO_PATH", self.cross))
        write_json_object(self.cross, {ROAD: {"phase": {"101": "LR", "102": "U"}}})
        self.plans = {ROAD: {"4": STAGES}}
        self.day = {"07:00": "4_31", "09:00": "8_31"}
        self.schedules = {ROAD: {"1": self.day, "2": {"00:00": "8_31"}}}
        self.states = {"1": STATE, "4": STATE}
        self.publish()

    def publish(self):
        snapshot = compile_timetable(self.plans, self.schedules)
        write_json_object(self.snapshot, snapshot)
        return snapshot

    def decide(self, *, now=FIXED_TIME, observed=None, force=None):
        return process_flow_intersection(
            ROAD, [0] * 10, self.states, 8, lambda _, state: force or state,
            Mock(), decision_timestamp=now, observed_until=observed or {},
        )

    def test_schedule_one_sorts_sequence_and_keeps_boundaries_of_invalid_slots(self):
        self.plans[ROAD]["5"] = [dict(STAGES[0], stageTime=0), STAGES[1]]
        self.plans[ROAD]["6"] = [STAGES[1], STAGES[1]]
        self.day.update({"12:00": "5_11", "14:00": "6_60", "18:00": "4"})
        data = self.publish()
        self.assertEqual([(p["start"], p["end"]) for p in data["roads"][ROAD]],
                         [("07:00", "09:00"), ("18:00", "24:00")])
        self.assertEqual(data["roads"][ROAD][0]["phase_times"], [61, 42])
        self.assertEqual(set(data["issues"][ROAD]), {"09:00", "12:00", "14:00"})
        for now in (FIXED_TIME - 2 * 3600, FIXED_TIME + 1800):
            self.assertIsNone(scheduled_period_at(ROAD, self.states, now))

    def test_registered_schedule_two_drives_decision_and_rejects_a_stale_schedule_one(self):
        from lib.platform_timetable import timetable_periods

        road = "1700269"
        self.plans[road] = {"1": STAGES, "4": STAGES}
        self.schedules[road] = {"1": {"00:00": "1_21"}, "2": {"00:00": "4_21"},
                                "5": {"00:00": "1_21"}}
        write_json_object(self.cross, {road: {"phase": {"101": "LR", "102": "U"}}})
        slot = self.publish()["roads"][road][0]
        self.assertEqual((slot["schedule_id"], slot["program"]), ("2", "4"))
        result, report = process_flow_intersection(
            road, [0] * 10, self.states, 8, lambda _, state: state, Mock(),
            observed_until={}, decision_timestamp=FIXED_TIME,
        )
        permit = report["flow_dispatch"]
        self.assertEqual((result[-1], permit["period"]["schedule_id"]), (4, "2"))
        frame = {"id": road, "programID": 4, "phase": [{"duration": v} for v in result[:2]]}
        verify_flow_frame(road, frame, permit, FIXED_TIME, states=self.states)

        snapshot = self.publish()
        del snapshot["roads"][road][0]["schedule_id"]  # 旧快照只包含调度 1。
        write_json_object(self.snapshot, snapshot)
        self.assertFalse(timetable_periods(road))
        self.assertIsNone(scheduled_period_at(road, self.states, FIXED_TIME))
        with self.assertRaisesRegex(ValueError, "controller_schedule_changed"):
            verify_flow_frame(road, frame, permit, FIXED_TIME, states=self.states)
        del self.schedules[road]["2"]
        snapshot = self.publish()
        self.assertNotIn(road, snapshot["roads"])
        self.assertIn("schedule 2", snapshot["issues"][road]["schedule"])

    def test_synthesized_slot_never_uses_an_approved_fine_turn_base(self):
        static = {"4": {"0": [20, 100], "1": [35, 100]}}
        with patch("lib.platform_timetable.uses_fine_turn", return_value=True), \
                patch("lib.platform_timetable.approved_slot", return_value={"program": "4"}) as approved:
            from lib.platform_timetable import resolve_timetable

            matched, slot = resolve_timetable(ROAD, {"1": STATE}, FIXED_TIME, static)
            self.assertIn("4", matched)
            self.assertEqual(slot["phase_times"], [61, 42])
            approved.assert_not_called()
            resolve_timetable(ROAD, self.states, FIXED_TIME, static)
            approved.assert_called_once()

    def test_missing_flow_uses_same_program_and_final_gate_observes_live_changes(self):
        plan, report = self.decide()
        self.assertEqual(plan, [61, 42, 0, 0, 0, 0, 0, 0, 0, 4])
        permit = report["flow_dispatch"]
        self.assertEqual(permit["period"]["schedule_id"], "1")
        frame = {"id": ROAD, "programID": 4, "phase": [{"duration": v} for v in plan[:2]]}
        verify_flow_frame(ROAD, frame, permit, FIXED_TIME, states=self.states)
        for now in (FIXED_TIME + 1800, FIXED_TIME + 86400):
            with self.assertRaises(ValueError):
                verify_flow_frame(ROAD, frame, permit, now, states=self.states)
        self.plans[ROAD]["4"] = [STAGES[0], dict(STAGES[1], stageTime=62)]
        self.publish()
        with self.assertRaisesRegex(ValueError, "controller_schedule_changed"):
            verify_flow_frame(ROAD, frame, permit, FIXED_TIME, states=self.states)
        self.assertEqual(self.decide()[0][0], 62)

    def test_local_phase_identity_forced_program_and_green_limits(self):
        plan, report = self.decide(force="1")
        self.assertIsNone(plan)
        self.assertEqual(report["state"], "1")
        write_json_object(self.cross, {ROAD: {"phase": {"101": "U", "102": "LR"}}})
        self.assertIsNone(self.decide()[0])
        write_json_object(self.cross, {ROAD: {"phase": {"101": "LR", "102": "U"}}})
        self.states["4"] = dict(STATE, max_pass_time=[55, 100])
        self.assertEqual(self.decide()[0][:2], [55, 42])
        self.states["4"] = dict(STATE, controller_periods={"workday": [
            {"start": "08:00", "end": "08:45", "min_phase_times": [62, 35]}]})
        self.assertEqual(self.decide()[0][:2], [62, 42])
        self.states["4"] = dict(STATE, controller_periods={"workday": [
            {"start": "08:00", "end": "08:45", "max_total_green": 100}]})
        self.assertEqual(self.decide()[0][:2], [58, 42])
        del self.states["4"]
        plan, report = self.decide()
        self.assertEqual(plan[9], 4)
        self.assertTrue(report["flow_dispatch"]["platform_schedule"]["fixed_only"])

    def test_static_limits_and_cycle_minimum_apply_to_the_reference_and_final_frame(self):
        self.plans[ROAD]["4"] = [dict(row, stageTime=25) for row in STAGES]
        self.publish()
        self.states["4"] = dict(STATE, min_pass_time=[20, 20])
        rules = {"0": [20, 80], "1": [20, 80]}

        def decide():
            return process_flow_intersection(
                ROAD, [0] * 10, self.states, 8, lambda _, state: state, Mock(),
                observed_until={}, decision_timestamp=FIXED_TIME, static_programs={"4": rules},
            )

        plan, report = decide()
        permit = report["flow_dispatch"]
        self.assertEqual((plan[:2], plan[9]), ([30, 30], 4))
        self.assertEqual(permit["platform_schedule"]["phase_times"], [25, 25])
        frame = {"id": ROAD, "programID": 4, "phase": [{"duration": v} for v in plan[:2]]}
        verify_flow_frame(ROAD, frame, permit, FIXED_TIME, states=self.states, static=rules)
        rules["0"] = [35.5, 80]
        with self.assertRaises(ValueError):
            verify_flow_frame(ROAD, frame, permit, FIXED_TIME, states=self.states, static=rules)
        self.assertEqual(decide()[0][:2], [36, 25])
        rules.update({"0": [20, 29], "1": [20, 30]})
        self.assertIsNone(decide()[0])
        rules["0"] = [29.2, 29.8]
        self.assertIsNone(decide()[0])

    def test_partial_limits_adjust_only_known_stages_of_a_fixed_only_program(self):
        self.states.pop("4")
        self.plans[ROAD]["4"] = [dict(row, stageTime=25) for row in STAGES]
        self.publish()
        plan, report = process_flow_intersection(
            ROAD, [0] * 10, self.states, 8, lambda _, state: state, Mock(),
            observed_until={}, decision_timestamp=FIXED_TIME,
            static_programs={"4": {"0": [20, 80]}},
        )
        self.assertEqual((plan[:2], plan[9]), ([35, 25], 4))
        permit = report["flow_dispatch"]
        self.assertTrue(permit["platform_schedule"]["fixed_only"])
        frame = {"id": ROAD, "programID": 4, "phase": [{"duration": v} for v in plan[:2]]}
        verify_flow_frame(ROAD, frame, permit, FIXED_TIME, states=self.states, static={"0": [20, 80]})
        plan, report = self.decide()
        self.assertIsNone(plan)
        self.assertEqual((report["state"], report["flow_dispatch"]["reason"]), ("4", "invalid_controller_reference"))

    def test_complete_the_real_program_with_matching_physical_stage_bounds(self):
        self.states.pop("4")
        self.plans[ROAD]["1"] = [dict(s, stageTime=40) for s in STAGES]
        self.plans[ROAD]["2"] = list(STAGES)
        self.states["2"] = dict(STATE, phase=["U", "LR"])
        self.publish()
        for observed in ({}, {"L": FIXED_TIME + 50}):
            plan, report = self.decide(observed=observed)
            permit = report["flow_dispatch"]
            self.assertEqual(plan, [61, 42, 0, 0, 0, 0, 0, 0, 0, 4])
            self.assertEqual((permit["program"], permit["platform_schedule"]["bounds_program"]), ("4", "1"))
            frame = {"id": ROAD, "programID": 4, "phase": [{"duration": v} for v in plan[:2]]}
            verify_flow_frame(ROAD, frame, permit, FIXED_TIME, states=self.states)
        full = {m: FIXED_TIME + 60 for m in ("L", "R", "U")}
        dynamic = self.decide(observed=full)[1]["flow_dispatch"]
        self.assertEqual((dynamic["program"], dynamic["mode"]), ("1", "observed_flow"))
        self.assertEqual(dynamic["platform_schedule"]["controller_program"], "4")
        # 方向名称相同也不能替代另一阶段号。同批旧帧在配置变更后也须失效。
        write_json_object(self.cross, {ROAD: {"phase": {"101": "LR", "102": "U", "103": "LR"}}})
        self.plans[ROAD]["1"][1]["stageNo"] = "103"
        self.publish()
        _, fixed = self.decide(observed=full)
        self.assertEqual(fixed["flow_dispatch"]["mode"], "reference")
        self.assertTrue(fixed["flow_dispatch"]["platform_schedule"]["fixed_only"])
        with self.assertRaisesRegex(ValueError, "controller_schedule_changed"):
            verify_flow_frame(ROAD, frame, permit, FIXED_TIME, states=self.states)
        self.plans[ROAD]["1"] = list(STAGES)
        self.publish()
        self.states["1"] = dict(STATE, min_pass_time=[62, 35])
        plan, report = self.decide()
        self.assertEqual((plan[:2], plan[9]), ([62, 42], 4))
        self.assertTrue(report["flow_dispatch"]["platform_schedule"]["fixed_only"])

    def test_partial_flow_keeps_the_scheduled_number_until_an_adjustment_is_justified(self):
        self.states.pop("4")
        self.plans[ROAD]["1"] = list(STAGES)
        self.publish()
        self.states["1"] = dict(STATE, controller_periods={"workday": [
            {"start": "07:00", "end": "09:00", "max_total_green": 110}]})
        service = {"valid_until": FIXED_TIME + 60, "phase_names": ["LR", "U"],
                   "stages": [{"residual_queue": True, "receiving_clear": True, "stage_seconds": 61}, {}]}

        def decide(expiry, *, force=None):
            with patch("lib.control_functions.global_processors.flow_control.uses_fine_turn", return_value=False):
                return process_flow_intersection(
                    ROAD, [0] * 10, self.states, 8, lambda _, state: force or state, Mock(),
                    decision_timestamp=FIXED_TIME, observed_until={"L": FIXED_TIME + 60},
                    flow_evidence={"direction_vector": [0] * 10, "phase_service": dict(service, valid_until=expiry)},
                )
        plan, report = decide(FIXED_TIME)
        self.assertEqual((plan[:2], plan[9], report["flow_dispatch"]["mode"]), ([61, 42], 4, "reference"))
        plan, report = decide(FIXED_TIME + 60)
        self.assertEqual((plan[:2], plan[9], report["flow_dispatch"]["mode"]), ([64, 42], 1, "phase_service"))
        self.assertEqual(report["flow_dispatch"]["platform_schedule"]["controller_program"], "4")
        self.assertEqual(decide(FIXED_TIME + 60, force="4")[0][9], 4)
        self.states["1"] = dict(STATE, controller_periods={"workday": [
            {"start": "07:00", "end": "09:00", "mode": "reference", "phase_times": [60, 43]}]})
        self.assertIsNone(self.decide()[0])

    def test_recent_interruption_uses_matched_experience_and_expires_back_to_the_same_reference(self):
        from lib.platform_flow_coverage import sensor_layout_digest
        from phase_check import select_flow_frame

        layout = json.loads(self.cross.read_text())[ROAD]
        ctx = {"flow_layout_sha256": sensor_layout_digest(layout), "flow_window_seconds": 600,
               "movement_last_passage": {"L": FIXED_TIME - 599}}
        self.states["4"] = dict(STATE, controller_periods={"workday": [
            {"start": "07:00", "end": "09:00", "max_total_green": 115}]})
        vector = [44, 0, 66, 66] + [0] * 6
        until = FIXED_TIME + 1
        service = {"phase_names": ["LR", "U"], "stage_numbers": ["101", "102"],
                   "stages": [{"residual_queue": True, "stage_seconds": 62,
                               "queue_discharge_until": {"L": until + 12}}, {}],
                   "valid_until": until + 60}

        def decide(now, observed, *, version="table-a", current_service=None, context=None):
            healthy = bool(observed)
            evidence = {"direction_vector": vector if healthy else [0] * 10, "movement_flows": {"L": 10},
                        "experience_revision": version, "input_issue": None if healthy else "runtime_flow_data_empty",
                        "matched_green_times": {"L": 63} if healthy else {}, "phase_service": current_service}
            with patch("lib.control_functions.global_processors.flow_control.uses_fine_turn", return_value=False):
                return process_flow_intersection(
                    ROAD, evidence["direction_vector"], self.states, 8, lambda _, s: s, Mock(),
                    decision_timestamp=now, observed_until=observed, flow_evidence=evidence,
                    history_context=ctx if context is None else context,
                )
        full = {m: until for m in ("L", "R", "U")}
        self.assertEqual(decide(FIXED_TIME, full)[1]["flow_dispatch"]["mode"], "observed_flow")
        history = dict(ctx)
        plan, report = decide(until + 2, {}, current_service=service)
        permit = report["flow_dispatch"]
        self.assertEqual((plan[:2], plan[9], permit["historical_movements"]), ([63, 42], 4, ["L"]))
        self.assertEqual(permit["valid_until"], until + 12)
        permit["flow_layout_sha256"] = ctx["flow_layout_sha256"]
        frame = {"id": ROAD, "programID": 4, "phase": [{"duration": v} for v in plan[:2]]}
        with patch("phase_check.CROSS_INFO_PATH", self.cross):
            verify_flow_frame(ROAD, frame, permit, until + 3, states=self.states)
            restored, _ = select_flow_frame(ROAD, frame, permit, until + 12, states=self.states)
            self.assertEqual([s["duration"] for s in restored["phase"]], [61, 42])
        for options in ({"context": {}}, {"context": {**history, "flow_layout_sha256": "changed"}},
                        {"version": "table-b", "context": dict(history)},
                        {"current_service": dict(service, stage_numbers=["103", "102"]), "context": dict(history)},
                        {"current_service": None, "context": dict(history)}):
            kwargs = {"current_service": service, **options}
            self.assertEqual(decide(until + 3, {}, **kwargs)[0][:2], [61, 42])
        later = until + 104
        _, late = decide(later, {}, current_service={**service, "valid_until": later + 30},
                         context=dict(history))
        self.assertNotIn("recent_flow_gap", late["flow_dispatch"])
        self.assertEqual(late["flow_dispatch"]["mode"], "reference")
        self.assertEqual(decide(until + 4, {m: until + 60 for m in full})[1]["flow_dispatch"]["mode"], "observed_flow")
        self.assertIsNone(decide(FIXED_TIME + 1800, {}, context=dict(history))[0])

    def test_newly_registered_road_only_uses_current_verified_stages(self):
        road = "9876543"
        self.plans[road] = self.plans[ROAD]
        self.schedules[road] = self.schedules[ROAD]
        self.publish()
        write_json_object(self.cross, {road: {"phase": {"101": "LR", "102": "U"}}})
        states = {"1": STATE}
        observed = {k: FIXED_TIME + 60 for k in ("L", "R", "U")}

        def decide(static=None):
            return process_flow_intersection(
                road, [30, 0, 45, 45] + [0] * 6, states, 8, lambda _, s: s, Mock(),
                observed_until=observed, decision_timestamp=FIXED_TIME, static_programs=static,
            )
        self.assertIsNone(scheduled_period_at(road, states, FIXED_TIME))
        with patch.object(intersection_strategy, "PLATFORM_PHASE_ROAD_IDS",
                          intersection_strategy.PLATFORM_PHASE_ROAD_IDS | {road}):
            plan, report = decide()
            permission = report["flow_dispatch"]
            self.assertEqual((plan[:2], plan[9], permission["mode"]), ([61, 42], 4, "reference"))
            self.assertEqual(report["reference_reason"], "fixed_platform_program")
            self.assertEqual(set(states), {"1"})
            frame = {"id": road, "programID": 4, "phase": [{"duration": 61}, {"duration": 42}]}
            verify_flow_frame(road, frame, permission, FIXED_TIME, states=states)
            with self.assertRaises(ValueError):
                verify_flow_frame(road, frame, permission, FIXED_TIME + 1800, states=states)
            with self.assertRaises(ValueError):
                verify_flow_frame(road, frame, permission, FIXED_TIME, states=states, static={"0": [65, 80]})
            limited = decide({"4": {"0": [40, 75]}})[1]["flow_dispatch"]
            self.assertEqual(limited["mode"], "reference")
            adjustable = decide({"4": {"0": [40, 75], "1": [35, 50]}})[1]["flow_dispatch"]
            self.assertEqual((adjustable["mode"], adjustable["program"]), ("observed_flow", "4"))
            write_json_object(self.cross, {road: {"phase": {"101": "LR"}}})
            with self.assertRaises(ValueError):
                verify_flow_frame(road, frame, permission, FIXED_TIME, states=states)

    def test_running_pipeline_uses_only_recent_measured_experience_after_passages_stop(self):
        from datahub.classifier import DataKind
        from lib.data_ANS import flow_allocator_shadow as shadow
        from test.fixtures.v2_acceptance import acceptance_application
        from test.fixtures.v2_baseline_controller import isolated_runtime

        config = {"phase": {"101": "LR", "102": "U"}, "Cycle": [[101, 102]],
                  "jtll_ddbh": {"110128": "L", "110129": "R"},
                  "LaneNo": {"L": {"1": "1B"}, "R": {"1": "1B"}}}
        write_json_object(self.cross, {ROAD: config})
        states_path = self.cross.with_name("road.json")
        self.states["4"] = dict(STATE, controller_periods={"workday": [
            {"start": "07:00", "end": "09:00", "max_total_green": 115}]})
        states = json.loads(paths.ROAD_INFO_PATH.read_text(encoding="utf-8-sig"))
        states[ROAD] = self.states
        write_json_object(states_path, states)
        experience = {ROAD: {"L": {"63": [0, 500, 0, 0, 0, 0, 0]}}}

        with (
            isolated_runtime(mode="new"),
            patch.dict("os.environ", {"AITC_FLOW_ALLOCATOR_PILOT_ROADS": ROAD,
                                      "AITC_FLOW_ALLOCATOR_SHADOW_CROSS_INFO": str(self.cross)}),
            patch.object(paths, "ROAD_INFO_PATH", states_path),
            patch("runtime.decision_pipeline.CROSS_INFO_PATH", self.cross),
            patch("phase_check.CROSS_INFO_PATH", self.cross),
            patch("lib.control_functions.global_processors.flow_control.uses_fine_turn", return_value=False),
            patch.object(shadow, "load_experience_table", return_value=experience),
            acceptance_application() as (app, _),
        ):
            pipeline = app.decision_pipeline
            cache = pipeline.cache
            cycle = [101] * 62 + [102] * 42
            last_stage_time = FIXED_TIME - 600

            def batch(now, *, flow=False, queue=False):
                nonlocal last_stage_time
                first = now - (4 + 2 * len(cycle) + 8) + 1
                for ts in range(last_stage_time + 1, now + 1):
                    stage = cycle[(ts - first - 4) % len(cycle)]
                    cache.add(DataKind.EXTEND, {"CrossId": ROAD, "curStageNo": str(stage),
                                                "time": ts * 1000}, timestamp=ts)
                last_stage_time = now
                if flow:
                    for offset in (10, 60, 116, 165, 215):
                        ts = first + offset
                        cache.add(DataKind.FLOW, {"jtll_ddbh": "110128", "ycsb_cdbh": 1,
                                                 "ts": ts * 1000}, timestamp=ts)
                if queue:
                    for offset, size in ((6, 8), (65, 3), (110, 8), (169, 3), (215, 4)):
                        ts = first + offset
                        cache.add(DataKind.QUEUE, {"jtll_ddbh": "110128", "start_time": ts * 1000,
                                  "car_nums": [{"ycsb_cdbh": 1, "queue": size, "all": 9,
                                                "downstream_blocked": False}]}, timestamp=ts)
                with patch("time.time", return_value=now):
                    payloads = pipeline.run_once()
                plan = next(p["additional"]["tlLogic"] for p in payloads if p["additional"]["tlLogic"]["id"] == ROAD)
                return [p["duration"] for p in plan["phase"]], pipeline.last_coordinate_set[ROAD]

            _, healthy = batch(FIXED_TIME, flow=True)
            self.assertEqual(healthy["platform_flow_evidence"]["matched_green_times"], {"L": 63})
            self.assertEqual(healthy["recent_flow_experience"]["movements"]["L"]["green"], 63)
            gap_at = FIXED_TIME + 6 * len(cycle)  # 过车窗口届满，灯态仍逐秒上报。
            greens, interrupted = batch(gap_at, queue=True)
            self.assertEqual(interrupted["flow_dispatch"]["historical_movements"], ["L"])
            self.assertEqual(greens, [63, 42])
            greens, expired = batch(gap_at + len(cycle), queue=True)
            self.assertEqual(expired["flow_dispatch"]["mode"], "reference")
            self.assertEqual(greens, [61, 42])

    def test_registered_1700035_missing_flow_uses_morning_stages_and_limits(self):
        repo = Path(__file__).resolve().parents[1]
        states = json.loads((repo / "lib/road_info.json").read_bytes())[ROAD]
        cross = json.loads((repo / "lib/cross_info.json").read_bytes())[ROAD]
        write_json_object(self.cross, {ROAD: cross})
        self.plans[ROAD]["4"] = [
            {"seqNo": str(i), "stageNo": stage, "stageTime": green}
            for i, (stage, green) in enumerate(
                [("401", "10"), ("402", "46"), ("403", "34")], start=1)
        ]
        self.publish()
        plan, report = process_flow_intersection(
            ROAD, [0] * 10, states, 8, lambda _, state: state, Mock(),
            decision_timestamp=FIXED_TIME, observed_until={},
        )
        self.assertEqual(report["flow_dispatch"]["mode"], "reference")
        self.assertEqual((plan[-1], plan[:3]), (4, [20, 46, 35]))

    def test_real_pipeline_publishes_and_rechecks_a_fixed_timetable_program(self):
        from test.fixtures.v2_acceptance import acceptance_application
        from test.fixtures.v2_baseline_controller import isolated_runtime

        self.plans[ROAD]["1"] = list(STAGES)
        self.plans[ROAD]["4"] = [dict(stage, stageTime=25) for stage in STAGES]
        self.publish()

        with isolated_runtime(), acceptance_application() as (app, _):
            pipeline = app.decision_pipeline
            payloads = pipeline.run_once()
            payload = next(p for p in payloads if p["additional"]["tlLogic"]["id"] == ROAD)
            plan = payload["additional"]["tlLogic"]
            self.assertEqual((plan["programID"], [p["duration"] for p in plan["phase"]]), (4, [25, 35]))
            warehouse = pipeline.result_warehouse
            _, batch = warehouse.snapshot_with_batch()
            guard = PeriodDispatchGuard(warehouse.flow_permission)
            self.assertTrue(guard.allows(payload, batch, checked_at=FIXED_TIME))
            # 两个原值都会被修正到 35 秒。源表已变更，旧批次仍须失效。
            self.plans[ROAD]["4"][0]["stageTime"] = 24
            self.publish()
            self.assertFalse(guard.allows(payload, batch, checked_at=FIXED_TIME))

    def test_full_flow_retains_dynamic_mode_and_weekend_uses_schedule_one(self):
        observed = {movement: FIXED_TIME + 9000 for movement in ("L", "R", "U")}
        _, report = self.decide(observed=observed)
        self.assertEqual(report["flow_dispatch"]["mode"], "observed_flow")
        self.assertEqual(report["flow_dispatch"]["valid_until"], FIXED_TIME + 1800)
        plan, _ = self.decide(now=FIXED_TIME + 3 * 86400)
        self.assertEqual(plan[-1], 4)

    def test_observation_pattern_belongs_to_one_road_and_a_single_unbroken_slot(self):
        periods = self.publish()["roads"][ROAD]
        phases = {"101": "LR", "102": "U"}
        old = [["7", "8"]]
        self.assertEqual(observation_patterns(old, phases, periods, FIXED_TIME, FIXED_TIME + 60),
                         [*old, ["101", "102"]])
        for start, end in ((FIXED_TIME, FIXED_TIME + 1800), (FIXED_TIME - 86400, FIXED_TIME)):
            self.assertEqual(observation_patterns(old, phases, periods, start, end), old)
        self.assertEqual(observation_patterns(old, {"102": "U"}, periods, FIXED_TIME, FIXED_TIME), old)
        rotated = [["102", "101"]]
        self.assertEqual(observation_patterns(rotated, phases, periods, FIXED_TIME, FIXED_TIME), rotated)
        self.assertEqual(observation_patterns(old, phases, [{}], FIXED_TIME, FIXED_TIME), old)

    def test_only_active_stages_are_expected_in_extend_for_a_confirmed_placeholder(self):
        phases = {"100": "D", "101": "LR", "102": "U"}
        old = [["7", "8"]]
        slot = {"start": "07:00", "end": "09:00", "stage_numbers": list(phases), "phase_times": [0, 60, 50]}

        def detect(row, mapping=phases, end=FIXED_TIME + 60):
            return observation_patterns(old, mapping, [row], FIXED_TIME, end)

        self.assertEqual(detect(slot), [*old, ["101", "102"]])
        self.assertEqual(detect(dict(slot, phase_times=[10, 60, 50])), [list(phases), *old])
        self.assertEqual(detect(slot, {"101": "LR", "102": "U"}), old)
        self.assertEqual(detect(slot, end=FIXED_TIME + 3600), old)
        self.assertEqual(detect(dict(slot, stage_numbers=["101", "102"], phase_times=[0, 60])), old)
        self.assertEqual(detect(slot, {**phases, "100": "LR"}), [*old, ["101", "102"]])
        self.assertEqual(detect(dict(slot, stage_numbers=["101", "101", "102"])), old)
        self.assertEqual(slot["stage_numbers"], list(phases))

    def test_live_cycle_uses_the_scheduled_chain_only_with_source_timestamps(self):
        cross = {ROAD: {"phase": {"101": "LR", "102": "U", "103": "D"}, "Cycle": [[101, 103]]}}
        stream = {FIXED_TIME + i: {"CrossId": ROAD, "curStageNo": str(101 + (i // 12) % 2),
                                   "time": (FIXED_TIME + i) * 1000}
                  for i in range(100)}
        def cycle():
            result = allocate_from_runtime_data(ROAD, {}, stream, experience_table={}, cross_info=cross, road_info={})
            return result["runtime_input"]["cycle"]["selected_cycle_count"]

        self.assertGreaterEqual(cycle(), 2)
        for item in stream.values():
            del item["time"]
        self.assertEqual(cycle(), 0)

    def test_selected_timetable_can_use_the_existing_namespace_and_group(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertNotIn("controller_timetable", ConfigSyncManager().tasks)
        cases = [
            ({}, "public", "DEFAULT_GROUP"),
            ({"NACOS_NAMESPACE": "ops", "NACOS_GROUP": "traffic"}, "ops", "traffic"),
            ({"NACOS_NAMESPACE": "ops", "NACOS_CONTROLLER_NAMESPACE": ""}, "ops", "DEFAULT_GROUP"),
        ]
        for env, namespace, group in cases:
            selected = {"AITC_CONFIG_SYNC_TASKS": "road_state,controller_timetable", **env}
            with self.subTest(env=env), patch.dict("os.environ", selected, clear=True):
                tasks = ConfigSyncManager().tasks
                timetable = tasks["controller_timetable"]
                self.assertEqual((timetable.namespace, timetable.group), (namespace, group))
                self.assertEqual((tasks["road_state"].namespace, tasks["road_state"].group), (namespace, group))
                self.assertEqual(timetable.path, self.snapshot)
                self.assertFalse(timetable.start())

    def test_pair_is_atomic_and_only_selected_sync_task_starts_in_test_mode(self):
        with patch.dict("os.environ", {"NACOS_NAMESPACE": "production-id",
                                      "NACOS_CONTROLLER_NAMESPACE": "test-id",
                                      "AITC_CONFIG_SYNC_TASKS": "controller_timetable"}):
            manager = ConfigSyncManager()
            self.assertEqual(list(manager.tasks), ["controller_timetable"])
            self.assertEqual(manager.tasks["controller_timetable"].namespace, "test-id")
            sync = NacosControllerTimetableSync(self.snapshot)
        plan_doc = {"content": json.dumps(self.plans)}
        schedule_doc = {"content": json.dumps(self.schedules)}
        fetch = Mock(side_effect=[plan_doc, schedule_doc, plan_doc])
        with patch.object(sync, "_get_config", fetch):
            self.assertTrue(sync.sync_once())
        self.assertEqual([call.kwargs["data_id"] for call in fetch.call_args_list],
                         ["crossPlanConfig.json", "crossScheduleConfig.json", "crossPlanConfig.json"])
        good = self.snapshot.read_bytes()
        for replies in ([plan_doc, TimeoutError()], [plan_doc, {"data": None}],
                        [plan_doc, {"content": "{}"}, {"content": "{}"}]):
            with patch.object(sync, "_get_config", side_effect=replies), self.assertRaises((TimeoutError, ValueError)):
                sync.sync_once()
            self.assertEqual(self.snapshot.read_bytes(), good)
        with patch.object(sync, "_get_config", side_effect=[plan_doc, schedule_doc]):
            self.assertFalse(sync.sync_once())
