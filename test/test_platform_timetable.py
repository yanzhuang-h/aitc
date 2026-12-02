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
        self.assertEqual(self.decide()[1]["flow_dispatch"]["reason"], "invalid_controller_reference")
        self.states["4"] = dict(STATE, controller_periods={"workday": [
            {"start": "08:00", "end": "08:45", "min_phase_times": [62, 35]}]})
        self.assertIsNone(self.decide()[0])
        self.states["4"] = dict(STATE, controller_periods={"workday": [
            {"start": "08:00", "end": "08:45", "max_total_green": 100}]})
        self.assertIsNone(self.decide()[0])
        del self.states["4"]
        plan, report = self.decide()
        self.assertEqual(plan[9], 4)
        self.assertTrue(report["flow_dispatch"]["platform_schedule"]["fixed_only"])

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
        self.assertIsNone(self.decide()[0])

    def test_partial_flow_keeps_the_scheduled_number_until_an_adjustment_is_justified(self):
        self.states.pop("4")
        self.plans[ROAD]["1"] = list(STAGES)
        self.publish()
        self.states["1"] = dict(STATE, controller_periods={"workday": [
            {"start": "07:00", "end": "09:00", "max_total_green": 110}]})
        service = {"valid_until": FIXED_TIME + 60, "phase_names": ["LR", "U"],
                   "stages": [{"residual_queue": True, "receiving_clear": True, "stage_seconds": 61}, {}]}

        def decide(expiry, *, force=None):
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

    def test_real_pipeline_publishes_and_rechecks_a_fixed_timetable_program(self):
        from test.fixtures.v2_acceptance import acceptance_application
        from test.fixtures.v2_baseline_controller import isolated_runtime

        with isolated_runtime(), acceptance_application() as (app, _):
            pipeline = app.decision_pipeline
            payloads = pipeline.run_once()
            payload = next(p for p in payloads if p["additional"]["tlLogic"]["id"] == ROAD)
            plan = payload["additional"]["tlLogic"]
            self.assertEqual((plan["programID"], [p["duration"] for p in plan["phase"]]), (4, [61, 42]))
            warehouse = pipeline.result_warehouse
            _, batch = warehouse.snapshot_with_batch()
            guard = PeriodDispatchGuard(warehouse.flow_permission)
            self.assertTrue(guard.allows(payload, batch, checked_at=FIXED_TIME))
            self.day["07:00"] = "8"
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
