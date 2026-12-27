"""时段表核对工具的判定测试。"""

from contextlib import redirect_stderr, redirect_stdout
from datetime import date
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.plan_consistency_check import audit, audit_no_flow, main, summarize  # noqa: E402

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


class NoFlowPreflightTests(unittest.TestCase):
    def inspect(self, *, schedule=SCHEDULE, plans=None, cross=CROSS, roads=None, static=None):
        return audit_no_flow(schedule, plans or plan([60, 50]), cross, roads or road_info(),
                             date(2026, 12, 8), roads=[ROAD], static_rules=static or {})

    def test_snapshot_keeps_adjacent_failed_switches_and_gaps(self):
        from lib.platform_timetable import compile_timetable
        schedule = {ROAD: {"1": {"00:00": "2", "19:00": "255", "22:00": "255"}}}
        snapshot = compile_timetable(plan([60, 50]), schedule)

        def inspect():
            return audit_no_flow(None, None, CROSS, road_info(), date(2026, 12, 24),
                                 roads=[ROAD], static_rules={}, timetable=snapshot)
        report = inspect()
        self.assertEqual(report["summary"]["blocked_roads"], [ROAD])
        self.assertEqual(report["summary"]["reasons"], {"missing plan 255": 2})
        self.assertEqual([(s["start"], s["end"], s["program"]) for s in report["slots"]],
                         [("00:00", "19:00", "2"), ("19:00", "22:00", "255"), ("22:00", "24:00", "255")])
        del snapshot["issues"][ROAD]["19:00"]
        row = inspect()["slots"][1]
        self.assertIsNone(row["program"])
        self.assertEqual(row["reason"], "schedule_gap")
        snapshot["roads"][ROAD][0]["end"] = "23:00"
        with self.assertRaisesRegex(ValueError, "重叠"):
            inspect()
        snapshot["roads"][ROAD][0]["schedule_id"] = "2"
        with self.assertRaisesRegex(ValueError, "调度"):
            inspect()

    def test_blocked_proof_keeps_fixed_limits_and_missing_stage_ids(self):
        plans = plan([15, 15])
        info = road_info()
        del info[ROAD]["2"]
        del plans[ROAD]["3"]
        row = self.inspect(plans=plans, roads=info)["slots"][0]
        self.assertEqual(row["status"], "blocked")
        self.assertTrue(row["fixed_only"])
        self.assertEqual((row["raw_total"], row["effective_max_total"], row["shortfall"]), (30, 30, 30))
        limited = self.inspect(roads=road_info(min_pass_time=[10, 10]),
                               static={ROAD: {"2": {"0": [10, 25], "1": [10, 30]}}})["slots"][0]
        self.assertEqual((limited["effective_max_total"], limited["shortfall"]), (55, 5))
        self.assertFalse(limited["fixed_only"])
        missing = self.inspect(cross={ROAD: {"phase": {"2": "UD"}}})["slots"][0]
        self.assertEqual(missing["missing_stages"], ["1"])
        self.assertEqual(missing["reason"], "missing_stage_mapping")

    def test_snapshot_cli_does_not_mix_sources_or_modify_config(self):
        from lib.platform_timetable import compile_timetable
        with tempfile.TemporaryDirectory() as folder:
            args = ["--no-flow-date", "2026-12-24", "--roads", ROAD, "--json"]
            for name, obj in (("timetable", compile_timetable(plan([60, 50]), SCHEDULE)),
                              ("cross-info", CROSS), ("road-info", road_info())):
                path = Path(folder) / name
                path.write_text(json.dumps(obj))
                args.extend(["--" + name, str(path)])
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(args), 0)
            self.assertEqual(json.loads(out.getvalue())["summary"]["same"], 2)
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main(args + ["--plans", str(path)])
            self.assertEqual(path.read_text(), json.dumps(road_info()))

    def test_repeated_stage_number_requires_review_without_collapsing_order(self):
        plans = plan([60, 50])
        plans[ROAD]["2"][1]["stageNo"] = "1"
        row = self.inspect(plans=plans)["slots"][0]
        self.assertEqual(row["stage_chain"], ["1", "1"])
        self.assertIn("阶段号重复", row["warning"])
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(row["reason"], "direction_conflict")

    def test_cutovers_use_sequence_and_bounds_despite_missing_default(self):
        plans = plan([45, 50])
        plans[ROAD]["2"].reverse()
        report = self.inspect(plans=plans)
        self.assertEqual(report["summary"]["missing_default_roads"], [ROAD])
        first, second = report["slots"]
        self.assertEqual((first["end"], first["stage_chain"], first["raw_green"]),
                         ("07:00", ["1", "2"], [45, 50]))
        self.assertEqual((first["status"], first["checked_green"]), ("adjusted", [50, 50]))
        self.assertEqual((second["status"], second["checked_green"]), ("same", [45, 40]))
        changed = self.inspect(plans=plans, static={ROAD: {"2": {"0": [55, 85]}}})["slots"][0]
        self.assertEqual(changed["checked_green"], [55, 50])
        self.assertNotEqual(first["config_sha256"], changed["config_sha256"])

    def test_incomplete_schedule_does_not_extend_prior_slot(self):
        schedule = {ROAD: {"1": {"05:00": "2", "07:30": "255", "16:30": "3"}}}
        missing, first, invalid, last = self.inspect(schedule=schedule)["slots"]
        self.assertEqual((missing["reason"], missing["end"]), ("no_period_at_midnight", "05:00"))
        self.assertEqual((first["end"], invalid["reason"]), ("07:30", "missing plan 255"))
        self.assertEqual((last["start"], last["status"]), ("16:30", "same"))
        self.assertEqual(self.inspect(schedule={})["summary"]["blocked"], 1)

    def test_blockers_are_distinct_and_missing_templates_can_be_completed(self):
        self.assertEqual(self.inspect(plans=plan([60, 0]))["slots"][0]["reason"], "zero stageTime")
        for stages, reason in [({"1": "LR"}, "missing_stage_mapping"),
                               ({"1": "UD", "2": "LR"}, "direction_conflict")]:
            result = self.inspect(cross={ROAD: {"phase": stages}})
            self.assertEqual(result["summary"]["reasons"], {reason: 2})
        info = road_info()
        del info[ROAD]["2"]
        self.assertEqual(self.inspect(roads=info)["slots"][0]["bounds_program"], "3")
        conflict = road_info(min_pass_time=[10, 10], platform_max_pass_time=[25, 25])
        self.assertIn("minimum total green", self.inspect(roads=conflict)["slots"][0]["reason"])

    def test_audit_keeps_stage_indexes_when_the_first_green_is_skipped(self):
        plans = plan([0, 60])
        plans[ROAD]["2"].reverse()
        info = road_info(min_pass_time=[0, 50], platform_max_pass_time=[0, 70])
        self.assertEqual(self.inspect(plans=plans, roads=info)["slots"][0]["checked_green"], [0, 60])
        self.assertIn({"road": ROAD, "program": "2"}, audit(SCHEDULE, plans, CROSS, info)["aligned"])
        self.assertEqual(audit(SCHEDULE, plan([0, 35]), CROSS, info)["below_min"][0]["phase"], "UD")
        self.assertEqual(audit(SCHEDULE, plan([0, 75]), CROSS, info)["above_max"][0]["phase"], "UD")
        self.assertFalse(audit(SCHEDULE, plan([0, 60]), CROSS, road_info())["below_min"])
        malformed = audit(SCHEDULE, plan([60, 0]), CROSS, info)
        self.assertEqual(malformed["invalid_stages"][0]["program"], "2")
        self.assertEqual(malformed["aligned"], [{"road": ROAD, "program": "3"}])

    def test_malformed_schedule_is_a_cli_input_error(self):
        with tempfile.TemporaryDirectory() as folder:
            args = []
            for key, value in (("plans", plan([60, 50])), ("cross-info", CROSS), ("road-info", road_info())):
                path = Path(folder) / key
                path.write_text(json.dumps(value), encoding="utf-8")
                args.extend(["--" + key, str(path)])
            schedule = Path(folder) / "schedule"
            args.extend(["--schedule", str(schedule)])
            for bad in ({"1": {"00:00": 2}}, {"1": {"00:00": None}}, {"1": []}, []):
                schedule.write_text(json.dumps({ROAD: bad}), encoding="utf-8")
                for mode in ([], ["--no-flow-date", "2026-12-08"]):
                    err = io.StringIO()
                    with self.subTest(bad=bad, mode=mode), redirect_stderr(err), self.assertRaises(SystemExit) as failure:
                        main(args + mode)
                    self.assertEqual(failure.exception.code, 2)
                    self.assertIn(ROAD, err.getvalue())

    def test_cli_uses_assigned_schedule_and_does_not_mutate_files(self):
        road = "1700269"
        inputs = {"schedule": {"1": {"00:00": "4"}, "2": {"00:00": "2", "09:30": "255"}},
                  "plans": plan([55, 45])[ROAD], "cross-info": CROSS[ROAD], "road-info": road_info()[ROAD]}
        with tempfile.TemporaryDirectory() as folder:
            args = ["--no-flow-date", "2026-12-08", "--roads", road, "--json"]
            for key, value in inputs.items():
                path = Path(folder) / key
                path.write_text(json.dumps({road: value}), encoding="utf-8")
                args.extend(["--" + key, str(path)])
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(main(args), 1)
            first, blocked = json.loads(out.getvalue())["slots"]
            self.assertEqual((first["schedule"], first["program"], first["status"]), ("2", "2", "same"))
            self.assertEqual(blocked["reason"], "missing plan 255")
            for key, value in inputs.items():
                self.assertEqual((Path(folder) / key).read_text(encoding="utf-8"), json.dumps({road: value}))


if __name__ == "__main__":
    unittest.main()
