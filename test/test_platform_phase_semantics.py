"""平台相位标签的逐路口归一：只登记现场已核实的含义。"""

import copy
import json
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from lib import platform_timetable as table
from lib._local_json_store import write_json_object
from lib.control_functions.global_processors.flow_control import process_flow_intersection
from lib.data_ANS.flow_time_allocator import _phase_active_directions
from lib.data_ANS.phase_definitions import PHASE_DIRECTION_MAP
from lib.data_ANS.platform_phase_semantics import (
    canonical_cross_config, canonical_phase, canonical_program, canonical_programs,
)
from lib.data_ANS.raw_feedback_normalizer import _direction_green_times
from lib.platform_registration import platform_additions
from lib.road_groups import TONGZHOU
from phase_check import _road_info_plan_rules, verify_flow_frame
from runtime.registration import _precheck
from tools.plan_consistency_check import audit_no_flow

REPO = Path(__file__).resolve().parents[1]
ROAD = "2702736"
BEIJING = ZoneInfo("Asia/Shanghai")


def _configs():
    cross = json.loads((REPO / "lib/cross_info.json").read_bytes())[ROAD]
    programs = json.loads((REPO / "lib/road_info.json").read_bytes())[ROAD]
    return cross, programs


class PlatformPhaseSemanticsTests(TestCase):
    def test_rtl_is_a_known_capacity_movement(self):
        self.assertEqual(PHASE_DIRECTION_MAP["RTL"], ("RTL",))
        self.assertEqual(canonical_phase(ROAD, "RL"), "RTL")
        self.assertEqual(canonical_phase(ROAD, "LL"), "RTL")
        self.assertEqual(canonical_phase(ROAD, "U"), "U")
        self.assertEqual(canonical_phase("1700452", "RL"), "RL")
        self.assertIsInstance(canonical_phase(ROAD, None), type(None))

    def test_canonicalization_does_not_mutate_the_source_config(self):
        cross, programs = _configs()
        original_programs = copy.deepcopy(programs)
        original_cross = copy.deepcopy(cross)
        canonical = canonical_programs(ROAD, programs)
        canonical_cross = canonical_cross_config(ROAD, cross)
        self.assertEqual(programs, original_programs)
        self.assertEqual(cross, original_cross)
        self.assertEqual(canonical["3"]["phase"][:5], ["UD", "U", "RTL", "UD", "RTL"])
        self.assertEqual(canonical_cross["phase"]["11"], "RTL")
        self.assertEqual(canonical_cross["phase"]["10"], "RTL")
        self.assertEqual(cross["phase"]["11"], "LL")
        other = {"1": {"phase": ["RL"]}}
        self.assertIs(canonical_programs("1700452", other), other)

    def test_platform_registration_accepts_2702736_and_all_tongzhou_roads(self):
        cross = json.loads((REPO / "lib/cross_info.json").read_bytes())
        road_info = json.loads((REPO / "lib/road_info.json").read_bytes())
        programs = {road: 2 for road in sorted(TONGZHOU)}
        additions, issues = platform_additions(programs, set(), cross, road_info, {}, {})
        self.assertEqual(issues, {})
        self.assertEqual(set(additions), set(TONGZHOU))
        self.assertEqual(additions[ROAD][110048], (ROAD, "R"))
        self.assertEqual(additions[ROAD][110049], (ROAD, "D"))
        self.assertEqual(additions[ROAD][110050], (ROAD, "U"))

    def test_resolve_timetable_returns_canonical_2702736_program(self):
        cross, raw_programs = _configs()
        stages = ["1", "5", "10", "9", "11"]
        greens = [42, 25, 25, 25, 25]
        rows = [dict(seqNo=index + 1, stageNo=stage, stageTime=green)
                for index, (stage, green) in enumerate(zip(stages, greens))]
        snapshot = table.compile_timetable({ROAD: {"3": rows}}, {ROAD: {"1": {"00:00": "3"}}})
        now = datetime(2026, 12, 24, 8, 30, tzinfo=BEIJING).timestamp()

        def load(path):
            if str(path) == str(table.paths.CONTROLLER_TIMETABLE_PATH):
                return snapshot
            return {ROAD: cross}

        with patch.object(table, "load_json_cached", side_effect=load):
            matched, slot = table.resolve_timetable(ROAD, raw_programs, now)
        self.assertEqual(slot["program"], "3")
        state = matched["3"]
        self.assertEqual(state["phase"][:5], ["UD", "U", "RTL", "UD", "RTL"])
        from lib.control_functions.global_processors.phase_adapter import phase_bounds
        _, lows, highs = phase_bounds(state)
        self.assertEqual(lows, [25, 25, 20, 25, 25])
        self.assertEqual(highs, [150, 150, 150, 150, 150])
        # 原始配置不被就地修改。
        self.assertEqual(raw_programs["3"]["phase"][2], "RL")
        self.assertEqual(raw_programs["3"]["phase"][4], "LL")

        plan, report = process_flow_intersection(
            ROAD, [0] * 10, raw_programs, 8, lambda _, state: state, Mock(),
            decision_timestamp=now, observed_until={"U": now + 60},
            flow_evidence={"direction_vector": [0] * 10},
            resolved_timetable=(matched, slot),
        )
        self.assertIsNotNone(plan, report)
        self.assertEqual(plan[:5], greens)
        self.assertEqual(plan[9], 3)
        self.assertTrue(report["success"])
        self.assertEqual(report["flow_dispatch"]["mode"], "reference")
        self.assertEqual(report["timing_source"], "fine_turn")

    def test_phase_check_rules_accept_raw_road_info(self):
        from lib.control_functions.global_processors.phase_adapter import phase_bounds
        _, programs = _configs()
        rules = _road_info_plan_rules(ROAD, "3", road_info={ROAD: programs})
        _, lows, highs = phase_bounds(canonical_program(ROAD, programs["3"]))
        self.assertEqual(rules, {str(i): [low, high] for i, (low, high) in enumerate(zip(lows, highs))})

    def test_feedback_and_allocator_read_canonical_phase_map(self):
        cross, _ = _configs()
        canonical = canonical_cross_config(ROAD, cross)
        cycle = {"items": [
            {"stage": "10", "duration": 25},
            {"stage": "11", "duration": 30},
            {"stage": "5", "duration": 20},
        ]}
        totals = _direction_green_times([cycle], canonical)
        self.assertEqual(totals["RTL"], 55)
        self.assertEqual(totals["U"], 20)
        self.assertEqual(totals["L"], 0)
        self.assertEqual(_phase_active_directions(canonical, ["10", "11"]), {"RTL"})
        self.assertEqual(_phase_active_directions(canonical, ["5"]), {"U", "UTL"})


class StageIdentityTests(TestCase):
    """不是由 Nacos 表自证。使用库内原始 road_info 和独立现场周期作为物理依据。"""

    def setUp(self):
        self.cross, self.states = _configs()
        self.original = copy.deepcopy((self.cross, self.states))
        self.now = datetime(2026, 12, 24, 8, 30, tzinfo=BEIJING).timestamp()
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(table.paths, "CONTROLLER_TIMETABLE_PATH", root / "table.json"))
        self.enterContext(patch.object(table.paths, "ROAD_INFO_PATH", root / "road.json"))
        self.enterContext(patch.object(table.cross_info_functions, "CROSS_INFO_PATH", root / "cross.json"))
        self.enterContext(patch("phase_check.get_intersection_result_config", return_value={}))
        self.enterContext(patch("lib.road_state._load_road_state", return_value={}))

    def _compare(self, stages, expected_issue=None, *, cross=None, states=None):
        cross = cross or self.cross
        states = states or self.states
        greens = [42, 26, 21, 27, 29]
        plans = {ROAD: {"3": [dict(seqNo=i, stageNo=n, stageTime=g)
                             for i, (n, g) in enumerate(zip(stages, greens), start=1)]}}
        schedule = {ROAD: {"1": {"00:00": "3"}}}
        snapshot = table.compile_timetable(plans, schedule)
        write_json_object(table.paths.CONTROLLER_TIMETABLE_PATH, snapshot)
        write_json_object(table.paths.ROAD_INFO_PATH, {ROAD: states})
        write_json_object(table.cross_info_functions.CROSS_INFO_PATH, {ROAD: cross})
        row, = audit_no_flow(schedule, plans, {ROAD: cross}, {ROAD: states}, "2026-12-24",
                             roads=[ROAD], static_rules={})["slots"]
        issue = _precheck(ROAD, {ROAD: cross}, {ROAD: states}, snapshot, {})
        audit = {}
        resolved = table.resolve_timetable(ROAD, states, self.now, audit=audit)
        plan, report = process_flow_intersection(
            ROAD, [0] * 10, states, 8, lambda _, program: program, lambda _: {},
            decision_timestamp=self.now, observed_until={}, resolved_timetable=resolved,
            timetable_audit=audit,
        )
        if expected_issue:
            self.assertEqual((row["status"], row["reason"]), ("blocked", expected_issue))
            self.assertIn(expected_issue, issue)
            self.assertEqual(audit["issue"], expected_issue)
            self.assertIsNone(resolved[1])
            self.assertIsNone(plan)
            self.assertEqual(report["flow_dispatch"]["mode"], "withheld")
            return
        self.assertIsNone(issue)
        self.assertEqual((row["status"], row["checked_green"]), ("same", greens))
        self.assertEqual(resolved[1]["stage_numbers"], list(map(str, stages)))
        self.assertEqual(plan[:5], greens)
        permission = report["flow_dispatch"]
        self.assertEqual(permission["mode"], "reference")
        frame = {"id": ROAD, "programID": 3, "phase": [{"duration": g} for g in greens]}
        verify_flow_frame(ROAD, frame, permission, self.now)
        return frame, permission

    def test_independent_stage_identity_before_capacity_alias(self):
        self.assertEqual(self.states["3"]["phase"][:5], ["UD", "U", "RL", "UD", "LL"])
        self.assertEqual([self.cross["phase"][n] for n in ("10", "11")], ["RL", "LL"])
        frame, permission = self._compare([1, 5, 10, 9, 11])
        for changed, reason in (
            ([1, 5, 11, 9, 10], "physical_stage_label_mismatch"),
            ([1, 5, 10, 9, 10], "physical_stage_label_mismatch"),
            ([9, 5, 10, 1, 11], "physical_stage_order_mismatch"),
            ([1, 5, 10, 1, 11], "physical_stage_order_mismatch"),
        ):
            with self.subTest(stages=changed):
                self._compare(changed, reason)
                with self.assertRaisesRegex(ValueError, "controller_schedule_changed"):
                    verify_flow_frame(ROAD, frame, permission, self.now)
        self._compare([1, 5, 10, 9, 11])
        self.assertEqual((self.cross, self.states), self.original)

    def test_alias_case_and_padding_cannot_hide_swapped_physical_stages(self):
        cross, states = copy.deepcopy(self.original)
        cross["phase"].update({"10": " rl ", "11": "ll "})
        names = states["3"]["phase"]
        names[2], names[4] = "rl", " ll "
        frame, permission = self._compare([1, 5, 10, 9, 11], cross=cross, states=states)
        for changed in ([1, 5, 11, 9, 10], [1, 5, 10, 9, 10]):
            with self.subTest(stages=changed):
                self._compare(changed, "physical_stage_label_mismatch", cross=cross, states=states)
                with self.assertRaisesRegex(ValueError, "controller_schedule_changed"):
                    verify_flow_frame(ROAD, frame, permission, self.now)

    def test_both_raw_sources_required_and_legal_repeated_movement_preserved(self):
        stages = [1, 5, 10, 9, 11]
        self._compare(stages, "missing_physical_stage_evidence", cross={**self.cross, "Cycle": []})
        self._compare(stages, "missing_physical_stage_evidence", states=canonical_programs(ROAD, self.states))
        self._compare(stages, "missing_physical_stage_evidence", cross=canonical_cross_config(ROAD, self.cross))
        self._compare(stages, "ambiguous_physical_stage_chain",
                      cross={**self.cross, "Cycle": [stages, [9, 5, 10, 1, 11]]})
        self._compare(stages, "physical_stage_label_mismatch",
                      cross={**self.cross, "phase": {**self.cross["phase"], "11": "RL", "10": "LL"}})
        # 同一进口的 UD 重复；只有独立原链明确为该次序时才接受，绝不按相位名称去重。
        self._compare([1, 5, 10, 1, 11], cross={**self.cross, "Cycle": [[1, 5, 10, 1, 11]]})
