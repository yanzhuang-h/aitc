"""用实际安全门检查证据与控制结果，旧决策仅按日志本身解释。"""

from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from phase_check import phase_check
from runtime.safety_audit import audit_decisions
from safety.coverage import read_bounds_check
from safety.service import ControlSafetyEngine


ROAD = "1700035"
STATE = {"phase": ["LR", "U"], "min_pass_time": [20, 35], "max_pass_time": [100, 100]}
PLAN = [15, 42] + [0] * 7 + [1]


class BoundsCoverageTests(unittest.TestCase):
    def finalize(self, road=ROAD, *, state=STATE, static=None, candidate=PLAN, **kwargs):
        gate = ControlSafetyEngine(config_supplier=lambda: static or {}, phase_check=phase_check, logger=Mock())
        roads = {road: {"1": state}} if state else {}
        with patch("phase_check._load_road_info_config", return_value=roads) as load:
            plans, reports = gate.finalize({road: candidate}, **kwargs)
        self.assertLessEqual(load.call_count, 1)
        report = reports[road]
        self.assertEqual(read_bounds_check(report), report["bounds_check"])
        return plans[road], report

    def test_road_fallback_repairs_duration_but_does_not_upgrade_independent_safety(self):
        for static, gap in (({}, "intersection_config"), ({ROAD: {"2": {}}}, "program_config")):
            with self.subTest(gap=gap):
                plan, report = self.finalize(static=static)
                self.assertEqual(plan[:2], [20, 42])
                self.assertEqual(report["missing_rules"], [gap])
                self.assertEqual(report["safety_status"], "partial")
                self.assertIsNone(report["safe"])
                self.assertIsNone(report["fallback_source"])
                self.assertEqual(report["bounds_check"], {
                    "status": "checked", "source": "road_info", "checked_indexes": [0, 1],
                    "road_info_indexes": [0, 1], "missing_indexes": [], "zero_minimum_indexes": [],
                })

    def test_platform_partial_uses_both_sources_and_retains_independent_minimum(self):
        static = {ROAD: {"1": {"0": [30, 60]}}}
        with self.assertLogs("phase_check", "INFO") as log:
            plan, report = self.finalize(static=static)
        self.assertIn("source=mixed", log.output[0])
        self.assertEqual(plan[:2], [30, 42])
        self.assertEqual(report["missing_rules"], ["phase_1_bounds"])
        self.assertEqual(report["bounds_check"]["source"], "mixed")
        self.assertEqual(report["bounds_check"]["road_info_indexes"], [1])

    def test_legacy_partial_does_not_fill_gaps_from_unused_road_rules(self):
        plan, report = self.finalize("100", static={"100": {"1": {"0": [0, 30]}}})
        check = report["bounds_check"]
        self.assertEqual(plan, PLAN)
        self.assertEqual((check["source"], check["status"]), ("intersection_result_config", "incomplete"))
        self.assertEqual(check["checked_indexes"], [0])
        self.assertEqual(check["zero_minimum_indexes"], [0])
        self.assertEqual(check["missing_indexes"], [1])

    def test_no_bounds_and_no_action_are_separate_cases(self):
        plan, report = self.finalize("100", state=None)
        self.assertEqual(plan, PLAN)
        self.assertEqual(report["bounds_check"]["status"], "missing")
        self.assertEqual(report["bounds_check"]["missing_indexes"], [0, 1])
        plan, report = self.finalize("100", candidate=None)
        self.assertEqual(plan, [0] * 10)
        self.assertEqual(report["bounds_check"]["status"], "not_applicable")
        self.assertEqual(report["bounds_check"]["checked_indexes"], [])

    def test_only_accepted_fallback_is_reported(self):
        plan, report = self.finalize(candidate=None, fallback_plans={ROAD: PLAN})
        self.assertEqual(plan[:2], [20, 42])
        self.assertEqual(report["fallback_source"], "baseline_candidate")
        self.assertEqual(report["bounds_check"]["source"], "road_info")

    def test_leading_placeholder_and_trailing_padding_are_not_active_stages(self):
        with patch("phase_check.skips_leading_stage", return_value=True):
            _, reports = phase_check({"100": [0, 31] + [0] * 7 + [1]},
                                     config_snapshot={"100": {"1": {"1": [20, 60]}}})
        check = reports["100"]["bounds_check"]
        self.assertEqual(check["checked_indexes"], [1])
        self.assertEqual(check["missing_indexes"], [])
        self.assertEqual(check["source"], "intersection_result_config")

    def test_synthesized_platform_program_is_not_a_registered_road_info_plan(self):
        with patch("phase_check._load_road_info_config", return_value={ROAD: {"2": STATE}}), \
                patch("phase_check.resolve_timetable", return_value=({"1": STATE}, {})):
            _, reports = phase_check({ROAD: list(PLAN)}, config_snapshot={})
        check = read_bounds_check(reports[ROAD])
        self.assertEqual(check["source"], "platform_timetable")
        self.assertEqual(check["road_info_indexes"], [])

    def test_period_override_and_operator_exemption_use_actual_bound_source(self):
        slot = {"start": "07:00", "end": "09:30", "min_phase_times": [45, 35]}
        state = dict(STATE, controller_periods={"workday": [slot]})
        now = datetime.fromisoformat("2026-11-27T08:00+08:00").timestamp()
        for configured, source, low in ((set(), "controller_period", 45), ({ROAD}, "road_info", 20)):
            with patch("phase_check._load_road_info_config", return_value={ROAD: {"1": state}}):
                plans, reports = phase_check({ROAD: list(PLAN)}, config_snapshot={}, checked_at=now,
                                             configured_roads=configured)
            self.assertEqual(plans[ROAD][0], low)
            self.assertEqual(read_bounds_check(reports[ROAD])["source"], source)

    def test_historical_messages_and_corrupt_evidence_cannot_confirm_coverage(self):
        old = {"msg": "OK (road_info fallback)", "controller_period": {"min_phase_times": [10]}}
        self.assertEqual(read_bounds_check(old)["source"], "controller_period")
        self.assertEqual(read_bounds_check(old)["status"], "unknown")
        for msg, status in (("Plan 2 not found for this intersection", 2), ("Intersection missing in config", 1)):
            check = read_bounds_check({"msg": msg, "check_status": status})
            self.assertEqual(check["status"], "missing")
            self.assertFalse(check["missing_indexes"])
        _, report = self.finalize()
        for bad in ({"missing_indexes": [0]}, {"source": "mixed"}, {"checked_indexes": [True]},
                    {"checked_indexes": [0, 13]}, {"zero_minimum_indexes": [3]}, {"status": "missing"}):
            corrupted = dict(report["bounds_check"], **bad)
            self.assertEqual(read_bounds_check(dict(report, bounds_check=corrupted))["status"], "unknown")
        self.assertEqual(read_bounds_check({"check_status": 0})["status"], "unknown")

    def test_audit_streams_tagged_decisions_and_keeps_partial_results_on_parse_error(self):
        row = {"event": "aitc.decision", "status": "published", "intersection_id": "100",
               "safety_report": {"check_status": 1, "msg": "Intersection missing in config"},
               "final_signal_plan": {"program_id": 0}}
        with TemporaryDirectory() as folder:
            path = Path(folder) / "server.log"
            self.assertEqual(audit_decisions(path)["scan"]["state"], "file_missing")
            path.write_text("other\n")
            self.assertEqual(audit_decisions(path)["scan"]["state"], "read_ok")
            path.write_text("INFO " + json.dumps(row) + "\n" + json.dumps(dict(row, status="withheld"))
                            + '\n{"event":"aitc.decision",')
            report = audit_decisions(path)
        self.assertEqual(report["scan"], {"state": "parse_failed", "invalid": 1})
        self.assertEqual(report["decision_counts"], {"published": 1, "withheld": 1})
        self.assertEqual(report["bounds_coverage"]["counts"], {"missing": {"missing": 1}})
        self.assertEqual(report["bounds_coverage"]["gaps"][0]["program_id"], "0")
        self.assertEqual(report["bounds_coverage"]["gaps"][0]["first_line"], 1)
        self.assertFalse(report["field_delivery_verified"])
