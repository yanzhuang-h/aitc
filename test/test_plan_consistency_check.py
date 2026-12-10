"""时段表核对工具的判定测试。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.plan_consistency_check import audit, main, summarize  # noqa: E402

ROAD = "1700125"
CROSS = {ROAD: {"phase": {"1": "LR", "2": "UD"}}}
SCHEDULE = {ROAD: {"1": {"00:00": "2_2", "07:00": "3_2"}}}


def plan(stage_times):
    return {ROAD: {"2": [{"seqNo": str(i + 1), "stageNo": str(i + 1),
                         "stageTime": str(time)}
                        for i, time in enumerate(stage_times)],
                   "3": [{"seqNo": "1", "stageNo": "1", "stageTime": "45"},
                         {"seqNo": "2", "stageNo": "2", "stageTime": "40"}]}}


def road_info(**overrides):
    program = {"phase": ["LR", "UD"], "min_pass_time": [50, 40],
               "platform_max_pass_time": [90, 80], **overrides}
    return {ROAD: {"2": program,
                   "3": {"phase": ["LR", "UD"], "min_pass_time": [20, 20],
                         "platform_max_pass_time": [90, 90]}}}


class PlanConsistencyCheckTest(unittest.TestCase):
    def test_aligned_program_reports_no_difference(self):
        report = audit(SCHEDULE, plan([60, 50]), CROSS, road_info())
        self.assertEqual(report["aligned"], [{"road": ROAD, "program": "2"},
                                             {"road": ROAD, "program": "3"}])
        self.assertEqual(report["below_min"], [])
        self.assertEqual(report["roads"], 1)

    def test_real_green_below_minimum_is_reported(self):
        report = audit(SCHEDULE, plan([45, 50]), CROSS, road_info())
        self.assertEqual(report["below_min"],
                         [{"road": ROAD, "program": "2", "phase": "LR",
                           "real": 45, "min": 50}])

    def test_real_green_above_maximum_is_reported(self):
        report = audit(SCHEDULE, plan([60, 95]), CROSS, road_info())
        self.assertEqual(report["above_max"],
                         [{"road": ROAD, "program": "2", "phase": "UD",
                           "real": 95, "max": 80}])

    def test_stage_order_mismatch_skips_range_check(self):
        info = road_info()
        info[ROAD]["2"]["phase"] = ["UD", "LR"]
        report = audit(SCHEDULE, plan([10, 10]), CROSS, info)
        self.assertEqual(report["stage_order"][0]["configured"], ["UD", "LR"])
        self.assertEqual(report["below_min"], [])

    def test_program_used_by_schedule_but_missing_from_config(self):
        report = audit(SCHEDULE, plan([60, 50]), CROSS,
                       {ROAD: {"3": road_info()[ROAD]["3"]}})
        self.assertEqual(report["missing_program"],
                         [{"road": ROAD, "program": "2"}])

    def test_roads_without_platform_program_are_skipped(self):
        report = audit(SCHEDULE, plan([60, 50]), CROSS, {})
        self.assertEqual(report["roads"], 0)

    def test_summarize_keeps_counts_and_samples(self):
        text = summarize(audit(SCHEDULE, plan([45, 50]), CROSS, road_info()))
        self.assertIn("方案缺失 0", text)
        self.assertIn("[低于最小绿]", text)
        self.assertIn(ROAD, text)

    def test_main_writes_report_from_files(self):
        with tempfile.TemporaryDirectory() as folder:
            paths = {}
            for name, payload in (("schedule", SCHEDULE), ("plans", plan([60, 50])),
                                  ("cross", CROSS), ("roads", road_info())):
                path = Path(folder) / f"{name}.json"
                path.write_text(json.dumps(payload), encoding="utf-8")
                paths[name] = str(path)
            self.assertEqual(main(["--schedule", paths["schedule"],
                                   "--plans", paths["plans"],
                                   "--cross-info", paths["cross"],
                                   "--road-info", paths["roads"]]), 0)


if __name__ == "__main__":
    unittest.main()
