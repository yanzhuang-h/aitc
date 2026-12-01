"""两表同步、路口命中与实际发送复核。测试只使用临时配置。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from app import paths
from datahub.config_sync import ConfigSyncManager
from lib import cross_info_functions
from lib._local_json_store import write_json_object
from lib.control_functions.global_processors.flow_control import process_flow_intersection
from lib.nacos_config_sync import NacosControllerTimetableSync
from lib.platform_timetable import compile_timetable, scheduled_period_at
from phase_check import verify_flow_frame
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
        self.assertIsNone(self.decide()[0])

    def test_full_flow_retains_dynamic_mode_and_weekend_uses_schedule_one(self):
        observed = {movement: FIXED_TIME + 9000 for movement in ("L", "R", "U")}
        _, report = self.decide(observed=observed)
        self.assertEqual(report["flow_dispatch"]["mode"], "observed_flow")
        self.assertEqual(report["flow_dispatch"]["valid_until"], FIXED_TIME + 1800)
        plan, _ = self.decide(now=FIXED_TIME + 3 * 86400)
        self.assertEqual(plan[-1], 4)

    def test_pair_is_atomic_and_only_selected_sync_task_starts_in_test_mode(self):
        with patch.dict("os.environ", {"NACOS_CONTROLLER_NAMESPACE": "test-id",
                                      "AITC_CONFIG_SYNC_TASKS": "controller_timetable"}):
            manager = ConfigSyncManager()
            self.assertEqual(list(manager.tasks), ["controller_timetable"])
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
