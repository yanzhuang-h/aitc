"""经确认的零秒是阶段位置，须保留到 TCP 报文。"""

import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from datahub import ResultSender, ResultWarehouse
from lib import platform_timetable as table
from lib.control_functions.global_processors.flow_control import process_flow_intersection
from lib.platform_flow_coverage import sensor_layout_digest
from phase_check import PeriodDispatchGuard, phase_check, verify_flow_frame
from runtime.result_formatter import format_result
from safety.service import ControlSafetyEngine


class SkippedStageTests(TestCase):
    def test_sender_keeps_zero_and_other_stages(self):
        cases = [
            ("1700267", "8", ["5", "1", "2", "6", "8"], ["U", "LR", "UD", "L", "R"]),
            ("2709471", "7", ["9", "1", "7", "3"], ["UD", "UD", "D", "LR"]),
            ("1700295", "6", ["5", "1", "6"], ["U", "UD", "R"]),
            ("2702794", "11", ["10", "3", "4", "1", "2"], ["LR", "LR", "LRL", "UD", "UDL"]),
            ("2702794", "12", ["10", "3", "4", "1", "5", "2"], ["LR", "LR", "LRL", "UD", "U", "UDL"]),
            ("2702794", "13", ["10", "3", "8", "4", "1", "2"], ["LR", "LR", "L", "LRL", "UD", "UDL"]),
        ]
        for case in cases:
            with self.subTest(road=case[0], program=case[1]):
                self.check_sender(*case)

    def check_sender(self, road, program, stages, names):
        size = len(stages)
        greens = [0, 150] + list(range(60, 60 + size - 2))
        expected = [0, 100, *greens[2:]]
        rows = [dict(seqNo=i, stageNo=s, stageTime=t) for i, (s, t) in
                enumerate(zip(stages, greens), 1)]
        snapshot = table.compile_timetable({road: {program: rows}}, {road: {"1": {"00:00": f"{program}_61"}}})
        states = {road: {program: dict(phase=names, min_pass_time=[20]*size, max_pass_time=[100]*size)}}
        maps = {road: {"phase": dict(zip(stages, names))}}
        static = {road: {program: {str(i): [20, 200] for i in range(size)}}}
        now = 1800000000
        def load(path):
            return snapshot if path == table.paths.CONTROLLER_TIMETABLE_PATH else maps
        with (patch.object(table, "load_json_cached", side_effect=load),
              patch("phase_check._load_road_info_config", return_value=states),
              patch("phase_check.get_intersection_result_config", return_value=static),
              patch("time.time", return_value=now)):
            times, report = process_flow_intersection(road, [0]*10, states[road], 8,
                lambda _, state: state, Mock(), observed_until={}, decision_timestamp=now,
                static_programs=static[road])
            self.assertEqual(times[:size], expected)
            engine = ControlSafetyEngine(config_supplier=lambda: static, phase_check=phase_check)
            final, _ = engine.finalize({road: times})
            payload = format_result(road, final[road], [], [],
                                    lambdas_module=SimpleNamespace(location_to_intersection_lambda={}))
            guard = PeriodDispatchGuard(lambda *args: report["flow_dispatch"])
            sock = Mock()
            ResultSender(frame_allowed=guard.allows).send_batch([sock], [payload], batch_id="test")
            sock.sendall.assert_called_once()
            wire = sock.sendall.call_args.args[0]
            self.assertIn(b'"duration"', wire)
            start, end = wire.index(b"{"), wire.rindex(b"}")
            plan = json.loads(wire[start:end+1])["additional"]["tlLogic"]
            self.assertEqual(plan["programID"], int(program))
            self.assertEqual([p["duration"] for p in plan["phase"]], expected)
            demand = [30, 20, 40, 50] + [0]*6
            adaptive, audit = process_flow_intersection(
                road, demand, states[road], 8, lambda _, state: state, Mock(),
                observed_until=dict.fromkeys(("L", "R", "U", "D", "LTL", "RTL", "UTL", "DTL"), now + 60), decision_timestamp=now,
                static_programs=static[road])
            self.assertEqual(audit["flow_dispatch"]["mode"], "observed_flow")
            self.assertEqual(adaptive[0], 0)
            self.assertTrue(all(0 < value <= 100 for value in adaptive[1:size]))
        self.assertNotIn("_skip_first_stage", states[road][program])

    def test_only_explicit_first_zero_in_tongzhou_is_a_placeholder(self):
        for road, times in (("1300069", [0, 60]), ("1700035", [0]), ("1700035", [60, 0]),
                            ("1700035", [0, 0, 60]), ("1700035", [0, 60, 0]),
                            ("1700035", [0, -1]), ("1700035", [None, 60]), ("1700035", [False, 60])):
            rows = [dict(seqNo=i, stageNo=i, stageTime=t) for i, t in enumerate(times, 1)]
            with self.subTest(road=road, times=times), self.assertRaises(ValueError):
                table._plan_stages(rows, road, "2")
        rows = [dict(seqNo=2, stageNo=7, stageTime="60"), dict(seqNo=1, stageNo=8, stageTime="0")]
        self.assertEqual(table._plan_stages(rows, "1700035", "2"), (["8", "7"], [0, 60]))
        for duplicate in (8, "08"):
            with self.subTest(duplicate=duplicate), self.assertRaises(ValueError):
                table._plan_stages([dict(rows[0], stageNo=duplicate), rows[1]], "1700035", "2")
        self.assertFalse(table.leading_zero(["8", "8"], [0, 60]))

    def test_zero_without_local_program_stays_fixed_even_when_another_program_uses_the_chain(self):
        road, program, now = "1700233", "8", 1800000000
        rows = [dict(seqNo=i, stageNo=str(i), stageTime=t) for i, t in enumerate([0, 40, 30], 1)]
        plans = {road: {program: rows, "1": [dict(rows[0], stageTime=40), *rows[1:]]}}
        snapshot = table.compile_timetable(plans, {road: {"1": {"00:00": program}}})
        states = {"1": dict(phase=["L", "LR", "UD"], min_pass_time=[10]*3, max_pass_time=[90]*3)}
        cross = {road: {"phase": {"1": "L", "2": "LR", "3": "UD"}}}
        static = {program: {str(i): [15, 90] for i in range(3)}}
        def load(path):
            return snapshot if path == table.paths.CONTROLLER_TIMETABLE_PATH else cross
        with (patch.object(table, "load_json_cached", side_effect=load),
              patch("phase_check._load_road_info_config", return_value={road: states}),
              patch("phase_check.get_intersection_result_config", return_value={road: static}),
              patch("time.time", return_value=now)):
            # 整口未登记不能用一张平台表取得控制权限。
            self.assertEqual(table.resolve_timetable(road, {}, now), ({}, None))
            for seen in ({}, dict.fromkeys("LRUD", now + 60)):
                times, report = process_flow_intersection(
                    road, [70] * 10, states, 8, lambda _, state: state, Mock(),
                    observed_until=seen, decision_timestamp=now, static_programs=static)
                self.assertEqual(times, [0, 40, 30] + [0]*6 + [8])
                permit = report["flow_dispatch"]
                self.assertEqual(permit["mode"], "reference")
                self.assertTrue(permit["platform_schedule"]["fixed_only"])
                self.assertNotIn("adaptive_program", permit["platform_schedule"])
                final, _ = ControlSafetyEngine(config_supplier=lambda: {road: static},
                                               phase_check=phase_check).finalize({road: times})
                payload = format_result(road, final[road], [], [],
                                        lambdas_module=SimpleNamespace(location_to_intersection_lambda={}))
                frame = payload["additional"]["tlLogic"]
                self.assertEqual([p["duration"] for p in frame["phase"]], [0, 40, 30])
                guard = PeriodDispatchGuard(lambda *args: permit)
                self.assertTrue(guard.allows(payload, "valid", checked_at=now))
                self.assertFalse(guard.allows(payload, "expired", checked_at=permit["valid_until"]))
            self.assertNotIn(program, states)
            with self.assertRaises(ValueError):
                verify_flow_frame(road, frame, permit, now, states=states, static={"1": [45, 60]})
            snapshot["roads"][road][0]["phase_times"][0] = 20
            self.assertFalse(guard.allows(payload, "changed", checked_at=now))

    def test_shortened_observation_without_cold_start_bounds_keeps_reference(self):
        from lib.data_ANS import flow_allocator_shadow as shadow

        road, now = "2709471", 1800000000
        state = {"phase": ["UD", "UD", "D", "LR"], "min_pass_time": [20]*4,
                 "max_pass_time": [100]*4, "_skip_first_stage": True}
        slot = {"program": "7", "start": "00:00", "end": "24:00",
                "stage_numbers": ["9", "1", "7", "3"], "phase_times": [0, 100, 60, 80]}
        record = {"status": "ok", "selected_schedule_source": "new", "quality_passed": True,
                  "selected_schedule": [30]*4 + [0]*6, "decisions": {},
                  "cold_start": {"status": "no_matching_program_bounds"}}
        context = {}
        with (patch.object(shadow, "_pilot_mode", return_value="new"),
              patch.object(shadow, "_target_road_ids", return_value={road}),
              patch.object(shadow, "record_shadow_comparison", return_value=record)):
            vector = shadow.select_pilot_schedule(road, [0]*10, {}, {}, coordinate_set=context)
        states = {"7": state}
        with patch("lib.control_functions.global_processors.flow_control.uses_fine_turn", return_value=False):
            times, report = process_flow_intersection(
                road, vector, states, 8, lambda _, state: state, Mock(),
                flow_evidence=context["platform_flow_evidence"],
                observed_until=dict.fromkeys("LRUD", now + 60), decision_timestamp=now,
                resolved_timetable=(states, slot))
        self.assertEqual(times[:4], slot["phase_times"])
        self.assertEqual(report["reference_reason"], "no_matching_program_bounds")

    def test_fixed_completion_requires_full_mappings_exact_chain_and_feasible_limits(self):
        road, now = "1700174", 1800000000
        rows = [dict(seqNo=i, stageNo=str(i), stageTime=t) for i, t in enumerate([0, 40, 30], 1)]
        snapshot = table.compile_timetable({road: {"6": rows}}, {road: {"1": {"00:00": "6"}}})
        states = {"1": dict(phase=["L", "R"], min_pass_time=[10]*2, max_pass_time=[90]*2)}
        mapping = {"1": "L", "2": "LR", "3": "UD"}
        def load(path):
            return snapshot if path == table.paths.CONTROLLER_TIMETABLE_PATH else {road: {"phase": mapping}}
        with patch.object(table, "load_json_cached", side_effect=load):
            for bad in (None, "", "LL"):
                with self.subTest(bad=bad), patch.dict(mapping, {"3": bad}):
                    self.assertIsNone(table.resolve_timetable(road, states, now)[1])
            for bad in (None, {road: []}, {road: {"6": ["1", "3", "2"]}}):
                with self.subTest(chains=bad), patch.dict(snapshot, stage_chains=bad):
                    self.assertIsNone(table.resolve_timetable(road, states, now)[1])
            times, report = process_flow_intersection(
                road, [0] * 10, states, 8, lambda _, state: state, Mock(),
                observed_until={}, decision_timestamp=now, static_programs={"6": {"1": [45, 60]}})
            self.assertIsNone(times)
            self.assertEqual(report["flow_dispatch"]["mode"], "withheld")

    def test_skipped_movement_needs_no_flow_but_its_stage_must_still_match(self):
        road, now = "1700455", 1800000000
        rows = [dict(seqNo=i, stageNo=str(i), stageTime=t) for i, t in enumerate([0, 40, 30], 1)]
        snapshot = table.compile_timetable({road: {"7": rows}}, {road: {"1": {"00:00": "7"}}})
        states = {"7": dict(phase=["U", "L", "R"], min_pass_time=[0, 20, 20], max_pass_time=[0, 90, 90])}
        cross = {road: {"phase": {"1": "U", "2": "L", "3": "R"}}}
        def load(path):
            return snapshot if path == table.paths.CONTROLLER_TIMETABLE_PATH else cross
        with (patch.object(table, "load_json_cached", side_effect=load),
              patch("phase_check._load_road_info_config", return_value={road: states})):
            times, report = process_flow_intersection(
                road, [50] * 10, states, 8, lambda _, state: state, Mock(),
                observed_until={"L": now + 50, "R": now + 60}, decision_timestamp=now)
            self.assertEqual(times[0], 0)
            self.assertEqual(report["flow_dispatch"]["mode"], "observed_flow")
            self.assertEqual(report["flow_dispatch"]["phases"], ["U", "L", "R"])
            self.assertEqual(report["flow_dispatch"]["valid_until"], now + 50)
            # 模拟发布后、下一批替换前重新检查观测。U 只在零秒首段出现。
            permit = dict(report["flow_dispatch"], checked_greens=times[:3],
                          flow_layout_sha256=sensor_layout_digest(cross[road]))
            payload = format_result(road, times, [], [], flow_permission=permit,
                                    lambdas_module=SimpleNamespace(location_to_intersection_lambda={}))
            store = ResultWarehouse()
            store.replace([payload], batch_id="old", flow_permissions={road: permit})
            store.withdraw_unobserved({road: {"L": now + 50, "R": now + 60}}, now + 1)
            self.assertEqual(store.snapshot_with_batch(), ([payload], "old"))
            guard = PeriodDispatchGuard(store.flow_permission)
            with (patch("phase_check.load_json_cached", return_value=cross),
                  patch("phase_check.get_intersection_result_config", return_value={})):
                self.assertTrue(guard.allows(payload, "old", checked_at=now + 1))
            store.withdraw_unobserved({road: {"R": now + 60}}, now + 2)
            self.assertEqual(store.snapshot(), [])
            self.assertIsNone(store.flow_permission(road, "old"))
            for wrong in ("D", None):
                if wrong:
                    cross[road]["phase"]["1"] = wrong
                else:
                    del cross[road]["phase"]["1"]
                self.assertIsNone(table.resolve_timetable(road, states, now)[1])
                checked = phase_check({road: times}, config_snapshot={}, checked_at=now)[1]
                self.assertEqual(checked[road]["check_status"], 2)
            snapshot["roads"][road][0].pop("start")
            self.assertFalse(table.skips_leading_stage(road, "7", now))

    def test_warehouse_requires_a_verified_zero_at_both_ends(self):
        road, now = "1700455", 1800000000
        slot = {"start": "00:00", "end": "24:00", "program": "7",
                "stage_numbers": ["1", "2", "3"], "phase_times": [0, 40, 30]}
        permit = {"mode": "observed_flow", "program": "7", "platform_schedule": slot,
                  "valid_until": now + 50, "phases": ["U", "L", "R"], "checked_greens": [0, 35, 35]}
        for key, changes, retain in (
            (road, {}, True),  # 允许正秒阶段的自适应调整。
            ("1300069", {}, False),
            (road, {"mode": "withheld"}, False),
            (road, {"valid_until": now}, False),
            (road, {"valid_until": None}, False),
            (road, {"checked_greens": None}, False),
            (road, {"checked_greens": [20, 35, 35]}, False),
            (road, {"checked_greens": [20, 35, 35],
                    "platform_schedule": dict(slot, phase_times=[25, 40, 30])}, False),
            (road, {"checked_greens": [0, 0, 70]}, False),
            (road, {"phases": ["U", "R"]}, False),
            (road, {"platform_schedule": None}, False),
            (road, {"platform_schedule": dict(slot, program="8")}, False),
            (road, {"platform_schedule": dict(slot, controller_program="8")}, False),
            (road, {"platform_schedule": dict(slot, schedule_id="2")}, False),
            (road, {"platform_schedule": dict(slot, start=None)}, False),
            (road, {"platform_schedule": dict(slot, fixed_only=True)}, False),
            (road, {"platform_schedule": dict(slot, phase_times=[20, 40, 30])}, False),
            (road, {"platform_schedule": dict(slot, stage_numbers=["1", "2", "2"])}, False),
            (road, {"platform_schedule": dict(slot, end="00:01")}, False),
        ):
            with self.subTest(road=key, changes=changes):
                store = ResultWarehouse()
                current = {**permit, **changes}
                frame = {"id": key, "programID": 7, "phase": [
                    {"duration": g} for g in current["checked_greens"] or [0, 35, 35]]}
                store.replace([{"additional": {"tlLogic": frame}}], batch_id="old", flow_permissions={key: current})
                store.withdraw_unobserved({key: {"L": now + 60, "R": now + 60}}, now)
                self.assertEqual(bool(store.snapshot()), retain)
                self.assertEqual(store.flow_permission(key, "old") is not None, retain)
