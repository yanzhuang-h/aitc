"""CFG06：经正式协调入口产生旧帧，重发前按当前浮动配置复核。"""

import io
import json
import os
import time
from contextlib import redirect_stdout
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
from lib import Global_intersection_coordinate as control, floating_value
from lib.platform_flow_coverage import sensor_layout_digest
from lib.platform_registration import build_registry
from phase_check import PeriodDispatchGuard, verify_flow_frame
from runtime.registration import RoadAdmission


ROAD = "1700035"
BEIJING = ZoneInfo("Asia/Shanghai")
# 北京周一，UTC 周日。00:00 槽的最后两秒。
NOW = datetime(2026, 11, 23, 0, 9, 58, tzinfo=BEIJING).timestamp()


def rule(offset, start="00:00", end="00:00", day="yes", road=ROAD):
    return {"Cross_id": road, "Change_id": "1", "IS_work_day": day, "time_during_start": start,
            "time_during_end": end, "phase_offset": [offset, 0]}


class PlatformFloatingGuardTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.path = root / "floating_value.json"
        loader = floating_value._load_floating_value
        self.enterContext(patch.object(floating_value, "_load_floating_value",
                                       side_effect=lambda *args: loader(self.path)))
        period = {"start": "00:00", "end": "24:00", "phase_times": [60, 42]}
        state = {"phase": ["LR", "U"], "min_pass_time": [20, 35], "max_pass_time": [90, 100],
                 "controller_periods": {"workday": [period], "weekend": [period]}}
        self.roads = roads = {ROAD: {"1": state}}
        self.enterContext(patch.dict(os.environ, AITC_CONFIG_ROOT=""))
        for name in ("schedule.json", "bounds.json"):
            (root / name).write_text("{}", encoding="utf-8")
        fixtures = tuple(root / name for name in ("cross.json", "road.json", "schedule.json", "bounds.json"))
        self.enterContext(patch("runtime.registration._paths", return_value=fixtures))
        self.enterContext(patch("runtime.registration.get_intersection_result_config", return_value={}))
        (root / "road.json").write_text(json.dumps(roads), encoding="utf-8")
        (root / "cross.json").write_text(json.dumps({ROAD: {}}), encoding="utf-8")
        self.enterContext(patch.object(paths, "ROAD_INFO_PATH", root / "road.json"))
        self.enterContext(patch.object(paths, "CONTROLLER_TIMETABLE_PATH", root / "schedule.json"))
        self.enterContext(patch("phase_check.CROSS_INFO_PATH", root / "cross.json"))
        self.enterContext(patch("phase_check._load_road_info_config", return_value=roads))
        self.enterContext(patch("phase_check.get_intersection_result_config", return_value={}))
        self.enterContext(patch("lib.road_state._load_road_state", return_value={}))
        self.enterContext(patch.object(control, "video_flow_road", {int(ROAD)}))
        self.enterContext(patch.object(control, "inter_road_state", {}))
        self.enterContext(patch.object(control, "intern_road_id", set()))
        self.enterContext(patch.object(control, "load_enabled_green_wave_corridors", return_value=[]))
        self.write(rule(3))

    def write(self, *records):
        # 用真实 JSON 文件和原缓存失效路径，原子替换模拟同槽更新。
        new = self.path.with_suffix(".new")
        new.write_text(json.dumps(records), encoding="utf-8")
        new.replace(self.path)

    def decide(self, now=NOW, delay=0):
        ctx = {"flow_observed_until": {}}
        with patch("time.time", return_value=now) as clock, redirect_stdout(io.StringIO()):
            def advance(values, *args):
                clock.return_value += delay
                return values

            with patch.object(control, "apply_special_intersection_adjustments", side_effect=advance):
                plans = control.coordinate_flow_roads({ROAD: [0] * 10}, {ROAD: ctx}, {}, {})
        permit = ctx["flow_dispatch"]
        permit["flow_layout_sha256"] = sensor_layout_digest({})
        plan = {"id": ROAD, "programID": plans[ROAD][9],
                "phase": [{"duration": value} for value in plans[ROAD][:2]]}
        return plan, permit

    def test_batch_clock_is_beijing_and_legacy_keeps_host_calendar(self):
        self.write(rule(3), rule(4, "16:00", "16:00", "no", "1300068"),
                   rule(5, road="1300068"))
        for zone, legacy_seconds in (("UTC", 64), ("Asia/Shanghai", 65)):
            with self.subTest(zone=zone):
                try:
                    with patch.dict(os.environ, TZ=zone):
                        time.tzset()
                        plan, permit = self.decide(delay=10)
                        self.assertEqual([p["duration"] for p in plan["phase"]], [63, 42])
                        self.assertEqual(permit["configured_reason"], "floating_value")
                        with self.assertRaisesRegex(ValueError, "floating_value_changed"):
                            verify_flow_frame(ROAD, plan, permit, NOW + 10)
                        legacy = floating_value.apply_floating_value(
                            {"1300068": [60, 42] + [0] * 7 + [1]}, current_time=NOW)
                        self.assertEqual(legacy["1300068"][0], legacy_seconds)
                        mixed = {r: [60, 42] + [0] * 7 + [1] for r in (ROAD, "1300068")}
                        with patch("time.time", return_value=NOW):
                            final, report = control.finalize_plan_values(
                                mixed, road_info=self.roads, platform_timestamp=NOW)
                        self.assertEqual([final[ROAD][0], final["1300068"][0]], [63, legacy_seconds])
                        platform, historic = report["modifications"]
                        self.assertEqual(platform["beijing_slot"], "00:00")
                        self.assertEqual(platform["floating_rule"]["date"], "2026-11-23")
                        self.assertNotIn("floating_rule", historic)
                finally:
                    time.tzset()

    def test_same_program_rejected_after_last_slot_or_midnight(self):
        for now, active in ((NOW, rule(3)), (NOW - 600, rule(3, "23:50", "23:50", "no"))):
            with self.subTest(now=now):
                self.write(active)
                plan, permit = self.decide(now)
                self.assertEqual(permit["checked_greens"], [63, 42])
                verify_flow_frame(ROAD, plan, permit, now + 1)
                with self.assertRaisesRegex(ValueError, "floating_value_changed"):
                    verify_flow_frame(ROAD, plan, permit, now + 2)

    def test_changed_or_withdrawn_rule_blocks_inflight_and_retry(self):
        self.write(rule(1), rule(3))
        plan, permit = self.decide()
        self.assertEqual(permit["checked_greens"], [63, 42])
        frame = {"additional": {"tlLogic": plan}}
        store = ResultWarehouse()
        guard = PeriodDispatchGuard(store.flow_permission)
        for batch, update in (("edited", [rule(4)]), ("revoked", [])):
            with self.subTest(batch=batch):
                self.write(rule(3), rule(7, road="1300068"))
                store.replace([frame], batch_id=batch, flow_permissions={ROAD: permit})
                self.assertTrue(guard.allows(frame, batch, checked_at=NOW))
                self.write(*update)
                self.assertIsNone(guard.select_frame(frame, batch, checked_at=NOW + 1))
                self.write(rule(3))
                self.assertFalse(guard.allows(frame, batch, checked_at=NOW + 1))

    def test_valid_rule_survives_next_slot_and_clipping(self):
        self.write(rule(40, end="00:10"))
        plan, permit = self.decide()
        self.assertEqual(permit["checked_greens"], [90, 42])
        verify_flow_frame(ROAD, plan, permit, NOW + 2)
        self.write(rule(41, end="00:10"))
        with self.assertRaisesRegex(ValueError, "floating_value_changed"):
            verify_flow_frame(ROAD, plan, permit, NOW + 3)

    def test_new_slot_invalidates_previously_unadjusted_frame(self):
        self.write(rule(3, "00:10", "00:10"))
        plan, permit = self.decide()
        self.assertEqual(permit["mode"], "reference")
        self.assertNotIn("floating_rule", permit)
        verify_flow_frame(ROAD, plan, permit, NOW + 1)
        with self.assertRaisesRegex(ValueError, "floating_value_changed"):
            verify_flow_frame(ROAD, plan, permit, NOW + 2)

    def test_no_net_effect_preserves_reference_and_later_real_change_invalidates(self):
        self.roads[ROAD]["1"]["max_pass_time"][0] = 60
        paths.ROAD_INFO_PATH.write_text(json.dumps(self.roads), encoding="utf-8")
        plan, permit = self.decide()
        self.assertEqual([s["duration"] for s in plan["phase"]], [60, 42])
        self.assertEqual(permit["mode"], "reference")
        self.assertNotIn("floating_rule", permit)
        verify_flow_frame(ROAD, plan, permit, NOW)
        self.write()
        verify_flow_frame(ROAD, plan, permit, NOW + 1)
        self.write(rule(-3))
        with self.assertRaisesRegex(ValueError, "floating_value_changed"):
            verify_flow_frame(ROAD, plan, permit, NOW + 1)

    @staticmethod
    def admission(store, published):
        registry = build_registry([ROAD], {ROAD}, {}, {}, {}, {}, {}, {})
        manager = RoadAdmission(SimpleNamespace(road_registry=registry), store)
        if published:
            if not manager.publish(1, {ROAD}):
                raise AssertionError("scope publication failed")
            with manager.activate():
                if not manager.permits(ROAD, NOW):
                    raise AssertionError("scope activation failed")
        return manager

    def test_grant_deadline_or_slot_crossed_while_waiting_for_snapshot(self):
        for case, delay in (("expiry", 1), ("slot", 2), ("same", 0)):
            with self.subTest(guard=case), patch("time.time", return_value=NOW) as clock:
                plan, permit = self.decide()
                store = ResultWarehouse()
                manager = self.admission(store, False)
                self.assertTrue(manager.publish(1, {ROAD}, expires_at=NOW + (1 if case == "expiry" else 60)))
                with manager.activate():
                    self.assertTrue(manager.permits(ROAD, NOW))
                store.replace([{"additional": {"tlLogic": plan}}], batch_id="A", flow_permissions={ROAD: permit})
                guard = manager.select_with(PeriodDispatchGuard(store.flow_permission).select_frame)
                dispatch = store.broadcast_snapshot()
                original = dispatch.review
                sender = ResultSender(select_frame=guard, frame_allowed=manager.before_send)
                sender.dispatch_current = manager.dispatch_current
                sock = Mock()

                def review(*args, **kwargs):
                    result = original(*args, **kwargs)
                    if kwargs.get("selected") is not None:
                        self.assertEqual(result[0], "current")
                        clock.return_value = NOW + delay
                    return result

                with patch.object(dispatch, "review", side_effect=review):
                    sender.send_batch([sock], dispatch.results, batch_id="A", dispatch=dispatch)
                self.assertEqual(clock.return_value, NOW + delay)
                self.assertEqual(sock.sendall.call_count, int(case == "same"))

    def test_final_check_after_serialization_and_old_frame_retry(self):
        # 真实 ResultSender，仅替换 socket。改动发生在选帧后、网络发送之前。
        for published in (False, True):
            for action in ("withdraw", "edit", "next_slot", "unrelated", "activate"):
                with self.subTest(guard=("published_" if published else "base_") + action):
                    self.write(*([] if action == "activate" else [rule(3)]))
                    plan, permit = self.decide()
                    frame = {"additional": {"tlLogic": plan}}
                    store = ResultWarehouse()
                    manager = self.admission(store, published)
                    store.replace([frame], batch_id="old", flow_permissions={ROAD: permit})
                    guard = manager.select_with(PeriodDispatchGuard(store.flow_permission).select_frame)
                    sock = Mock()
                    with patch("time.time", return_value=NOW) as clock:
                        def recheck(payload, batch):
                            if action == "withdraw":
                                self.write()
                            elif action == "edit":
                                self.write(rule(4))
                            elif action == "next_slot":
                                clock.return_value = NOW + 2
                            elif action == "unrelated":
                                self.write(rule(3), rule(1, road="1300068"))
                            else:
                                self.write(rule(3))
                            return manager.before_send(payload, batch)

                        final_check = Mock(side_effect=recheck)
                        sender = ResultSender(writer=Mock(), select_frame=guard, frame_allowed=final_check)
                        self.assertEqual(sender.send_batch([sock], [frame], batch_id="old"), [])
                        final_check.assert_called_once_with(frame, "old")
                    if action == "unrelated":
                        sock.sendall.assert_called_once()
                        self.assertIs(store.flow_permission(ROAD, "old"), permit)
                    else:
                        sock.sendall.assert_not_called()
                        self.assertIsNone(store.flow_permission(ROAD, "old"))
                        self.write(rule(3))
                        self.assertIsNone(guard(frame, "old", checked_at=NOW + 1))

    def test_stale_failure_cannot_withdraw_a_later_batch(self):
        plan, permit = self.decide()
        frame = {"additional": {"tlLogic": plan}}
        store = ResultWarehouse()
        manager = self.admission(store, True)
        store.replace([frame], batch_id="old", flow_permissions={ROAD: permit})
        newer = dict(permit)

        def simultaneous_commit(*args):
            manager.commit_batch([frame], {ROAD: newer}, "new", {})
            raise ValueError("floating_value_changed")

        with patch("runtime.registration.verify_floating_frame", side_effect=simultaneous_commit):
            self.assertFalse(manager.before_send(frame, "old"))
        self.assertIs(store.flow_permission(ROAD, "new"), newer)
        with patch("time.time", return_value=NOW):
            self.assertTrue(manager.before_send(frame, "new"))

    def test_slot_changes_during_last_read_recheck_at_new_slot(self):
        for end, allowed in (("00:00", False), ("00:10", True)):
            with self.subTest(end=end):
                self.write(rule(3, end=end))
                plan, permit = self.decide()
                frame = {"additional": {"tlLogic": plan}}
                store = ResultWarehouse()
                manager = self.admission(store, False)
                store.replace([frame], batch_id="old", flow_permissions={ROAD: permit})
                load = floating_value._load_floating_value
                with patch("time.time", return_value=NOW) as clock:
                    def delayed_read():
                        clock.return_value = NOW + 2
                        return load()

                    with patch.object(floating_value, "_load_floating_value", side_effect=delayed_read) as reads:
                        self.assertEqual(manager.before_send(frame, "old"), allowed)
                        self.assertEqual(reads.call_count, 2)
                self.assertEqual(store.flow_permission(ROAD, "old") is permit, allowed)
