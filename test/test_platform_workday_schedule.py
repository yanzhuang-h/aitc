"""54 号补充。合成双表与方向经验命中证据，仅验证选表、配时、许可和逐帧校验。"""

from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo

from app import paths
from lib import cross_info_functions
from lib._local_json_store import write_json_object
from lib.control_functions.global_processors.flow_control import process_flow_intersection
from lib.platform_flow_coverage import sensor_layout_digest
from lib.platform_timetable import compile_timetable
from phase_check import verify_flow_frame


def at_noon(day):
    return datetime.fromisoformat(day + "T12:00").replace(tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()


class PlatformWorkdayScheduleTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(paths, "CONTROLLER_TIMETABLE_PATH", root / "table.json"))
        self.enterContext(patch.object(cross_info_functions, "CROSS_INFO_PATH", root / "cross.json"))
        self.enterContext(patch("phase_check.CROSS_INFO_PATH", root / "cross.json"))
        self.enterContext(patch("lib.road_state._load_road_state", return_value={}))
        self.enterContext(patch.dict("os.environ", AITC_FLOW_ALLOCATOR_PILOT_MODE="new",
                                     AITC_FLOW_ALLOCATOR_PILOT_ROADS="1700035,1700269",
                                     AITC_FLOW_ALLOCATOR_SHADOW_ENABLED="1", AITC_APPROVED_FINE_TURN_PATH=""))
        # 例外口的调度 2 放在末位，普通口的调度 1 也放在末位，防止按字典顺序选取。
        schedules = {"1700269": {"1": {"00:00": "6"}, "2": {"00:00": "4"}},
                     "1700035": {"2": {"00:00": "4"}, "1": {"00:00": "6"}}}
        plans = {"4": [{"seqNo": 1, "stageNo": 11, "stageTime": 50},
                       {"seqNo": 2, "stageNo": 12, "stageTime": 35}],
                 "6": [{"seqNo": 1, "stageNo": 11, "stageTime": 45},
                       {"seqNo": 2, "stageNo": 12, "stageTime": 40}]}
        table = compile_timetable({r: plans for r in schedules}, schedules)
        write_json_object(paths.CONTROLLER_TIMETABLE_PATH, table)
        self.cross = {r: {"phase": {"11": "U", "12": "L"}, "Cycle": [[11, 12]],
                          "jtll_ddbh": {str(i): "U", str(i + 1): "L"},
                          "LaneNo": {"U": {"1": "1B"}, "L": {"1": "1B"}}}
                      for r, i in (("1700035", 991210), ("1700269", 991220))}
        write_json_object(cross_info_functions.CROSS_INFO_PATH, self.cross)
        self.states = {p: {"phase": ["U", "L"], "min_pass_time": [20, 20],
                           "max_pass_time": [90, 90]} for p in plans}

    def decide(self, road="1700269", day="2026-11-25", observed="", target=0):
        now = at_noon(day)
        vector = [target] + [0] * 9
        evidence = {"direction_vector": vector, "experience_revision": "synthetic",
                    "movement_flows": {"U": 12}, "matched_green_times": {"U": target}} if target else {}
        plan, report = process_flow_intersection(
            road, vector, self.states, 12, lambda _, program: program, lambda _: self.fail("旧小时表"),
            flow_evidence=evidence, decision_timestamp=now,
            observed_until={d: now + 60 for d in observed},
        )
        permit = report["flow_dispatch"]
        if plan is not None:
            frame = {"id": road, "programID": plan[9], "phase": [{"duration": n} for n in plan[:2]]}
            permit["flow_layout_sha256"] = sensor_layout_digest(self.cross[road])
            verify_flow_frame(road, frame, permit, now, states=self.states)
        return plan, permit

    def test_workday_weekend_and_national_day_keep_road_specific_workday_selection(self):
        for day in ("2026-11-25", "2026-11-28", "2026-10-01"):
            for road, dispatch, program, greens in (("1700269", "2", 4, [50, 35]),
                                                    ("1700035", "1", 6, [45, 40])):
                with self.subTest(day=day, road=road):
                    plan, permit = self.decide(road, day)
                    self.assertEqual((permit["platform_schedule"]["schedule_id"], plan[9]), (dispatch, program))
                    self.assertEqual((plan[:2], permit["mode"]), (greens, "reference"))

    def test_same_program_changes_with_evidence_and_repeats_identically(self):
        for target in (55, 70):
            first = self.decide(observed="UL", target=target)
            self.assertEqual(first, self.decide(observed="UL", target=target))
            plan, permit = first
            self.assertEqual((plan[9], plan[:2], permit["mode"]), (4, [target, 35], "observed_flow"))
        plan, permit = self.decide(observed="U", target=65)
        self.assertEqual((plan[9], plan[:2], permit["mode"]), (4, [65, 35], "phase_service"))

    def test_missing_flow_uses_valid_reference_and_blocks_infeasible_cycle_only(self):
        plan, permit = self.decide()
        self.assertEqual((plan[9], plan[:2], permit["mode"]), (4, [50, 35], "reference"))
        self.states["4"]["max_pass_time"] = [25, 25]
        plan, permit = self.decide()
        self.assertIsNone(plan)
        self.assertEqual((permit["mode"], permit["reason"]), ("withheld", "invalid_controller_reference"))
        self.assertEqual(self.decide("1700035")[0][9], 6)
