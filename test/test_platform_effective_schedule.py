"""独立实例的授权由夹具提供。使用真实双表编译、许可、安全检查、组帧和本机 socketpair。"""

import json
import socket
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from app import paths
from datahub.result_sender import ResultSender
from datahub.result_warehouse import ResultWarehouse
from lib import cross_info_functions, intersection_strategy as strategy
from lib.AITC_tool import Get_time_map
from lib.Global_intersection_coordinate import _apply_forced_state
from lib._local_json_store import write_json_object
from lib.control_functions.global_processors.flow_control import process_flow_intersection
from lib.intersection_strategy import platform_scope
from lib.nacos_config_sync import NacosControllerTimetableSync
from lib.platform_registration import build_registry
from lib.platform_timetable import resolve_timetable
from phase_check import PeriodDispatchGuard, phase_check, verify_flow_frame
from runtime.result_formatter import format_result
from safety.service import ControlSafetyEngine
from tools.plan_consistency_check import audit_no_flow


ROAD = "9900742"
T9 = datetime(2026, 11, 25, 9, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
STATE = {"phase": ["LR", "UD"], "min_pass_time": [20, 20], "max_pass_time": [90, 90]}


def stages(a, b):
    return [{"seqNo": 2, "stageNo": 12, "stageTime": b}, {"seqNo": 1, "stageNo": 11, "stageTime": a}]


class EffectiveScheduleTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.path = root / "snapshot.json"
        self.cross_path = root / "cross.json"
        self.road_path = root / "road.json"
        self.overrides = root / "overrides.json"
        self.overrides.write_bytes(b"{}")
        self.enterContext(patch.object(strategy, "_PLAN_OVERRIDES_PATH", self.overrides))
        self.enterContext(patch.object(paths, "CONTROLLER_TIMETABLE_PATH", self.path))
        self.enterContext(patch.object(paths, "ROAD_INFO_PATH", self.road_path))
        self.enterContext(patch.object(cross_info_functions, "CROSS_INFO_PATH", self.cross_path))
        self.enterContext(patch("phase_check.get_intersection_result_config", return_value={}))
        self.enterContext(patch("lib.nacos_config_sync._shared", return_value=False))
        self.rules = {}
        self.enterContext(patch("lib.road_state._load_road_state", return_value=self.rules))
        self.states = {"4": STATE, "6": STATE, "0": STATE}
        self.cross = {"phase": {"11": "LR", "12": "UD"}, "Cycle": [[11, 12]],
                      "jtll_ddbh": {str(i + 401): d for i, d in enumerate("LRUD")},
                      "LaneNo": {d: {"1": "1B"} for d in "LRUD"}}
        write_json_object(self.road_path, {ROAD: self.states})
        write_json_object(self.cross_path, {ROAD: self.cross})
        self.registry = build_registry([], {ROAD}, {}, {ROAD: self.cross}, {ROAD: self.states}, {}, {}, {})
        self.assertEqual(self.registry.active_ids, (ROAD,))
        self.assertFalse(strategy.uses_platform_phase_timing(ROAD))
        self.enterContext(platform_scope(self.registry.active_platform_ids, revision="test-1"))
        self.assertTrue(strategy.uses_platform_phase_timing(ROAD))
        self.assertIsNone(strategy.program_id_override(ROAD))
        self.assertEqual(Get_time_map(ROAD), {})
        self.plans = {ROAD: {"4": stages(48, 35), "6": stages(39, 42), "0": stages(40, 40)}}
        self.schedules = {ROAD: {"1": {"07:00": "4_0", "09:00": "6_0"}}}
        self.sync = NacosControllerTimetableSync(self.path)
        self.unsafe = Mock(side_effect=AssertionError("禁止回退至旧小时表"))
        self.gate = ControlSafetyEngine(config_supplier=dict, phase_check=phase_check, fallback_loader=self.unsafe)
        self.assertTrue(self.sync_tables())

    def sync_tables(self):
        plan, day = ({"content": json.dumps(value)} for value in (self.plans, self.schedules))
        with patch.object(self.sync, "_get_config", side_effect=[plan, day, plan]):
            return self.sync.sync_once()

    def decide(self, now, observed=None):
        audit = {}
        return process_flow_intersection(
            ROAD, [0] * 10, self.states, 8,
            lambda rid, state: _apply_forced_state(rid, state, {rid: self.states},
                                                   decision_timestamp=now, audit=audit),
            self.unsafe, observed_until=observed or {}, decision_timestamp=now, timetable_audit=audit,
        )

    def frame(self, now):
        plan, report = self.decide(now)
        permit = report["flow_dispatch"]
        self.assertEqual(permit["mode"], "reference", report)
        with patch("time.time", return_value=now):
            finalized, checks = self.gate.finalize({ROAD: plan})
        self.assertEqual(checks[ROAD]["bounds_check"]["status"], "checked")
        payload = format_result(
            ROAD, finalized[ROAD], [], [], flow_permission=permit,
            lambdas_module=SimpleNamespace(location_to_intersection_lambda=dict(self.registry.detector_routes)),
        )
        return payload, permit

    def test_switch_in_one_process_rechecks_old_batch_and_receives_both_real_frames(self):
        warehouse = ResultWarehouse()
        guard = PeriodDispatchGuard(warehouse.flow_permission)
        sender = ResultSender(select_frame=guard.select_frame)
        left, right = socket.socketpair()
        with left, right:
            right.settimeout(2)

            def send(now):
                frames, batch = warehouse.snapshot_with_batch()
                with patch("time.time", return_value=now):
                    self.assertEqual(sender.send_batch([left], frames, batch_id=batch), [])

            for now, number, seconds in ((T9 - 1, 4, [48, 35]), (T9, 6, [39, 42])):
                payload, permit = self.frame(now)
                self.assertEqual(permit["platform_schedule"]["program"], str(number))
                self.assertEqual(permit["program"], str(number))
                warehouse.replace([payload], batch_id=f"test-{number}", flow_permissions={ROAD: permit})
                send(now)
                frame = json.loads(right.recv(65536))["additional"]["tlLogic"]
                self.assertEqual((frame["id"], frame["programID"]), (ROAD, number))
                self.assertEqual([p["duration"] for p in frame["phase"]], seconds)
                if number == 4:
                    send(T9)
                    right.setblocking(False)
                    with self.assertRaises(BlockingIOError):
                        right.recv(1)
                    right.settimeout(2)
        self.assertEqual(self.overrides.read_bytes(), b"{}")

    def test_selection_and_zero_policy_recompile_identical_documents(self):
        self.schedules[ROAD]["2"] = {"00:00": "0"}
        self.assertIsNone(resolve_timetable(ROAD, self.states, T9, {})[1].get("adaptive_program"))
        with self.assertRaisesRegex(ValueError, "no usable periods"):
            self.sync_tables()
        with platform_scope([ROAD], schedule_ids={ROAD: 1}):
            self.assertTrue(self.sync_tables())
            frame, permit = self.frame(T9)
            self.assertFalse(self.sync_tables())
        with platform_scope([ROAD]):
            self.assertIsNone(self.decide(T9)[0])  # 多调度快照不能沿用默认调度。
        with platform_scope([ROAD], schedule_ids={ROAD: 2}):
            self.assertIsNone(self.decide(T9)[0])
            self.assertTrue(self.sync_tables())
            self.assertEqual(self.frame(T9)[0]["additional"]["tlLogic"]["programID"], 0)
            with self.assertRaisesRegex(ValueError, "controller_schedule_changed"):
                verify_flow_frame(ROAD, frame["additional"]["tlLogic"], permit, T9)
            self.plans[ROAD]["0"] = stages(0, 80)
            self.schedules[ROAD]["2"]["10:00"] = "4"
            self.assertTrue(self.sync_tables())
            self.assertIsNone(self.decide(T9)[0])
        with platform_scope([ROAD], schedule_ids={ROAD: 2}, zero_ids=[ROAD]):
            self.assertTrue(self.sync_tables())
            payload, permit = self.frame(T9)
            plan = payload["additional"]["tlLogic"]
            self.assertEqual([p["duration"] for p in plan["phase"]], [0, 80])
            verify_flow_frame(ROAD, plan, permit, T9)
        self.assertTrue(self.overrides.exists())

    def test_ambiguous_only_does_not_reuse_old_basis_or_remove_a_healthy_neighbor(self):
        self._ambiguous_interval(keep_neighbor=False)

    def test_ambiguous_among_usable_roads_also_blocks_prior_frame_until_recovery(self):
        self._ambiguous_interval(keep_neighbor=True)

    def test_missing_selected_schedule_rejects_new_road_and_preserves_legacy_snapshot(self):
        legacy = "1700344"
        self.plans[legacy] = self.plans[ROAD]
        day = {"00:00": "6"}
        for selected, replacement in (("1", {"2": day}), ("2", {"1": day, "3": day})):
            explicit = {legacy: "1"}
            if selected != "1":
                explicit[ROAD] = selected
            with self.subTest(guard=f"selected_{selected}"), platform_scope({ROAD, legacy}, schedule_ids=explicit):
                original = {ROAD: {selected: day}, legacy: {"1": day}}
                self.schedules = original
                self.assertTrue(self.sync_tables())
                payload, permit = self.frame(T9)
                frame = payload["additional"]["tlLogic"]
                old = self.path.read_bytes()
                # 空表、坏时间及同号坏方案不可视为所选调度被移除。
                for damaged in ({}, {"3": {"bad": "6"}}, {"1": day, "3": {}}, {selected: {"00:00": "404"}}):
                    self.schedules = {ROAD: damaged}
                    with self.assertRaisesRegex(ValueError, "no usable periods"):
                        self.sync_tables()
                    self.assertEqual(self.path.read_bytes(), old)
                    verify_flow_frame(ROAD, frame, permit, T9)
                self.schedules = {ROAD: replacement, legacy: {"2": day}}
                with self.assertRaisesRegex(ValueError, "no usable periods"):
                    self.sync_tables()
                saved = json.loads(self.path.read_bytes())
                self.assertEqual(saved["roads"][legacy], json.loads(old)["roads"][legacy])
                self.assertEqual(saved["roads"][ROAD], [])
                self.assertEqual(self.decide(T9)[1]["flow_dispatch"]["reason"], "selected_schedule_missing")
                with self.assertRaisesRegex(ValueError, "controller_schedule_changed"):
                    verify_flow_frame(ROAD, frame, permit, T9 + 1)
                self.schedules = original
                self.assertTrue(self.sync_tables())
                self.assertEqual(self.frame(T9 + 2)[1]["program"], "6")

    def _ambiguous_interval(self, *, keep_neighbor):
        other = "9900743"
        self.enterContext(platform_scope({ROAD, other}))
        write_json_object(self.cross_path, {ROAD: self.cross, other: self.cross})
        self.plans[other] = dict(self.plans[ROAD])
        neighbor = {"1": {"00:00": "4"}}
        self.schedules[other] = neighbor
        self.assertTrue(self.sync_tables())
        old_table = self.path.read_bytes()
        old_frame, permit = self.frame(T9)
        warehouse = ResultWarehouse()
        warehouse.replace([old_frame], batch_id="old", flow_permissions={ROAD: permit})
        guard = PeriodDispatchGuard(warehouse.flow_permission)
        # 短暂不可达、双表读取期间方案改变均不构成可信的撤销或多调度证据。
        with patch.object(self.sync, "_get_config", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            self.sync.sync_once()
        self.schedules[ROAD]["2"] = {"00:00": "4"}
        if not keep_neighbor:
            del self.schedules[other]
        docs = [{"content": json.dumps(x)} for x in (self.plans, self.schedules, {})]
        with patch.object(self.sync, "_get_config", side_effect=docs), self.assertRaisesRegex(ValueError, "changed"):
            self.sync.sync_once()
        self.assertEqual(self.path.read_bytes(), old_table)
        self.assertTrue(guard.allows(old_frame, "old", checked_at=T9))
        self.assertEqual(self.decide(T9)[0][9], 6)

        if keep_neighbor:
            self.assertTrue(self.sync_tables())
        else:
            with self.assertRaisesRegex(ValueError, "no usable periods"):
                self.sync_tables()
            invalid = json.loads(self.path.read_bytes())
            self.assertEqual(invalid["roads"][other], json.loads(old_table)["roads"][other])
            self.assertEqual(invalid["roads"][ROAD], [])
            self.assertEqual(set(invalid["issues"][ROAD]["rejected_revisions"]),
                             {self.sync.data_id, self.sync.schedule_id})
            saved = self.path.stat().st_ino
            with self.assertRaisesRegex(ValueError, "no usable periods"):
                self.sync_tables()
            self.assertEqual(self.path.stat().st_ino, saved)
        self.assertFalse(guard.allows(old_frame, "old", checked_at=T9 + 1))
        # 重新创建复核器，无内存黑名单时也须拒绝。
        self.assertFalse(PeriodDispatchGuard(warehouse.flow_permission).allows(old_frame, "old", checked_at=T9 + 1))
        for now in (T9 + 1, T9 + 15 * 3600):
            plan, audit = self.decide(now, {d: now + 60 for d in "LRUD"})
            self.assertIsNone(plan)
            self.assertEqual(audit["flow_dispatch"]["reason"], "ambiguous_schedule")
            self.assertEqual(resolve_timetable(other, self.states, now)[1]["program"], "4")
        # 后续拉取超时不能复活旧表。恢复到第一次完全一致的源，再次编译后方可计算。
        with patch.object(self.sync, "_get_config", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            self.sync.sync_once()
        self.assertIsNone(self.decide(T9 + 2)[0])
        self.schedules[other] = neighbor
        del self.schedules[ROAD]["2"]
        self.assertTrue(self.sync_tables())
        self.assertFalse(guard.allows(old_frame, "old", checked_at=T9 + 3))
        self.assertEqual(self.frame(T9 + 3)[1]["program"], "6")
        self.assertEqual(self.decide(T9 + 15 * 3600)[1]["flow_dispatch"]["reason"], "schedule_gap")
        self.assertEqual(self.frame(T9 + 24 * 3600)[1]["program"], "6")

    def test_gap_direction_conflict_missing_flow_and_bad_sync_are_distinct(self):
        good = self.path.read_bytes()
        with patch.object(self.sync, "_get_config", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            self.sync.sync_once()
        self.assertEqual(self.path.read_bytes(), good)
        self.assertEqual(self.decide(T9)[1]["flow_dispatch"]["mode"], "reference")
        self.assertEqual(self.decide(T9 + 15 * 3600)[1]["flow_dispatch"]["reason"], "schedule_gap")
        write_json_object(self.cross_path, {ROAD: {**self.cross, "phase": {"11": "UD", "12": "LR"}}})
        self.assertEqual(self.decide(T9)[1]["flow_dispatch"]["reason"], "direction_conflict")
        write_json_object(self.cross_path, {ROAD: self.cross})
        self.schedules[ROAD]["1"]["09:00"] = "7"
        self.assertTrue(self.sync_tables())
        self.assertIsNone(self.decide(T9)[0])
        self.plans[ROAD]["7"] = stages(52, 40)
        self.states = {"4": STATE}
        self.assertTrue(self.sync_tables())
        plan, report = self.decide(T9, {d: T9 + 60 for d in "LRUD"})
        self.assertEqual(plan[9], 7)
        self.assertEqual(report["flow_dispatch"]["mode"], "reference")
        self.assertEqual(report["timetable"]["bounds_program"], "4")
        self.assertIsNone(report["timetable"]["adaptive_program"])
        self.assertTrue(report["timetable"]["fixed_only"])

    def test_new_manual_rule_invalidates_a_previous_frame_without_manual_metadata(self):
        payload, permit = self.frame(T9)
        self.assertNotIn("manual_program", permit)
        self.rules[ROAD] = [{"Start_time": "09:00", "end_time": "09:01", "zhuangtai": 4}]
        with self.assertRaisesRegex(ValueError, "manual_program_changed"):
            verify_flow_frame(ROAD, payload["additional"]["tlLogic"], permit, T9 + 1)

    def test_implicit_schedule_requires_evidence_and_does_not_leak_between_scopes(self):
        snapshot = json.loads(self.path.read_bytes())
        snapshot.pop("schedule_counts")
        write_json_object(self.path, snapshot)
        self.assertIsNone(self.decide(T9)[0])
        with platform_scope([ROAD], schedule_ids={ROAD: 1}):
            self.assertEqual(self.decide(T9)[0][9], 6)
            del snapshot["roads"][ROAD][1]["schedule_id"]
            write_json_object(self.path, snapshot)
            self.assertIsNone(self.decide(T9)[0])
        with platform_scope([]):
            self.assertFalse(strategy.uses_platform_phase_timing(ROAD))
        self.assertTrue(strategy.uses_platform_phase_timing(ROAD))

    def test_manual_cross_midnight_inclusive_end_minute_and_expiry(self):
        self.rules[ROAD] = [{"Start_time": "23:55", "end_time": "09:00", "zhuangtai": 4}]
        period = {"start": "00:00", "end": "24:00", "mode": "reference", "phase_times": [48, 35]}
        self.states["4"] = {**STATE, "controller_periods": {"workday": [period], "weekend": [period]}}
        write_json_object(self.road_path, {ROAD: self.states})
        self.assertEqual(self.decide(T9 - 8 * 3600)[0][9], 4)
        frame, permit = self.frame(T9 + 59)
        self.assertEqual((permit["platform_schedule"]["program"], permit["manual_program"]), ("6", "4"))
        verify_flow_frame(ROAD, frame["additional"]["tlLogic"], permit, T9 + 59)
        with self.assertRaisesRegex(ValueError, "manual_program_changed"):
            verify_flow_frame(ROAD, frame["additional"]["tlLogic"], permit, T9 + 60)
        self.assertEqual(self.decide(T9 + 60)[0][9], 6)

    def test_audit_and_safety_do_not_invent_hourly_fallback(self):
        report = audit_no_flow(self.schedules, self.plans, {ROAD: self.cross}, {ROAD: self.states},
                               "2026-11-25", roads=[ROAD], static_rules={})
        self.assertEqual(report["summary"]["missing_default_roads"], [])
        self.assertEqual([row["program"] for row in report["slots"]], [None, "4", "6"])
        self.assertTrue(all(row["default_program"] is None for row in report["slots"]))
        _, checks = self.gate.finalize({ROAD: [0] * 10})
        self.assertEqual(checks[ROAD]["fallback_source"], "no_action")
        self.unsafe.assert_not_called()

    def test_external_config_snapshot_recheck_withdrawal_and_recovery(self):
        import os
        from app import config_store as store
        from runtime.registration import RoadAdmission

        # 真实外置文件事务及重检回调，只有 Nacos 网络请求由夹具替代。
        root = self.path.parent
        config = root / "config"
        inputs = {"lib/cross_info.json": {ROAD: self.cross}, "lib/road_info.json": {ROAD: self.states},
                  "lib/floating_value.json": []}
        for name in store.REQUIRED:
            path = config / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(inputs.get(name, {})))
        self.path = root / store.CONTROLLER
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.enterContext(patch.dict(os.environ, AITC_CONFIG_ROOT=str(config)))
        self.enterContext(patch("lib.nacos_config_sync._shared", return_value=True))
        self.enterContext(patch.object(paths, "DATA_ROOT", root))
        self.enterContext(patch.object(paths, "CONTROLLER_TIMETABLE_PATH", self.path))
        self.enterContext(patch.object(paths, "ROAD_INFO_PATH", config / "lib/road_info.json"))
        self.enterContext(patch.object(cross_info_functions, "CROSS_INFO_PATH", config / "lib/cross_info.json"))
        self.enterContext(patch.object(paths, "INTERSECTION_RESULT_CONFIG_PATH",
                                       config / "intersection_result_config.json"))
        self.enterContext(patch("runtime.registration.get_intersection_result_config", return_value={}))
        store.snapshot(config, root, "install")
        self.sync = NacosControllerTimetableSync(self.path)
        self.assertTrue(self.sync_tables())
        empty = build_registry([], set(), {}, {}, {}, {}, {}, {})
        warehouse = ResultWarehouse()
        live = RoadAdmission(SimpleNamespace(road_registry=empty), warehouse)
        self.assertTrue(live.publish(1, dedicated_source=True))
        self.sync.platform_scope = live.compilation_scope
        self.sync.registration_changed = live.recheck
        with live.activate():
            self.assertTrue(live.permits(ROAD, T9), live.active.issues)
            frame, permit = self.frame(T9)
            warehouse.replace([frame], batch_id="old", flow_permissions={ROAD: permit})
        before = store.current_id()
        original = self.schedules
        self.schedules = {ROAD: {"2": {"00:00": "4"}}}
        with self.assertRaisesRegex(ValueError, "no usable periods"):
            self.sync_tables()
        suspended = store.current_id()
        self.assertNotEqual(before, suspended)
        self.assertFalse(live.permits(ROAD, T9))
        self.assertIsNone(warehouse.flow_permission(ROAD, "old"))
        with live.activate():
            self.assertFalse(live.permits(ROAD, T9))
        self.schedules = original
        self.assertTrue(self.sync_tables())
        self.assertNotEqual(store.current_id(), suspended)
        self.assertFalse(live.permits(ROAD, T9))
        with live.activate():
            self.assertTrue(live.permits(ROAD, T9), live.active.issues)
            self.assertEqual(self.frame(T9)[1]["program"], "6")
        self.assertIsNone(warehouse.flow_permission(ROAD, "old"))
