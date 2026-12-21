"""只读策略接入。使用同批样例构造不可信建议，正式链路的结果另由集成测试核对。"""

from concurrent.futures import wait
from copy import deepcopy
from dataclasses import replace
from datetime import time
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from control.dispatch.coordination_shadow import arbitrate_shadow
from control.dispatch.scheduler import RegionScope, SynergyScheduler
from control.synergy.green_wave import GreenWaveController, load_corridor
from runtime.green_wave_shadow import GreenWaveShadow
from tools.compare_green_wave import load_batches


EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "tongzhou_coordination"


class StrategyDispatchTest(TestCase):
    def setUp(self):
        self.batch, _ = load_batches([EXAMPLES / "input.json"])
        self.now = self.batch["captured_at_ms"]
        self.context = json.loads((EXAMPLES / "arbitration.json").read_text())["normal"]
        self.route = load_corridor(EXAMPLES / "corridor.json")
        self.key = self.route.corridor_id
        self.wave = GreenWaveController()
        self.proposal = self.wave.recommend(self.batch, self.route)
        self.region = RegionScope("r", "v1", ("A", "B"), 30, enabled=True)
        self.args = dict(decisions=self.context["decisions"], finals=self.context["flow_control_final"])
        self.clock = self.enterContext(patch("control.dispatch.scheduler._now_ms", return_value=self.now))

    def check(self):
        return arbitrate_shadow(self.batch, {self.key: self.route},
                                {self.key: self.proposal}, self.context)

    def review(self, scheduler, *, region=None, timeout_ms=1000):
        return scheduler.review_batch(self.batch, self.route, deadline_ms=self.now + timeout_ms,
                                      region=region, **self.args)

    def region_provider(self):
        advice = {
            "region_id": "r", "config_version": "v1", "batch_id": "normal", "status": "recommended",
            "valid_until_ms": self.now + 2000, "roads": {},
        }
        for road in self.region.members:
            item = self.proposal["roads"][road]
            advice["roads"][road] = {k: item[k] for k in ("program", "config_version", "stage_greens_seconds")}
            advice["roads"][road]["before"] = {"stage_greens_seconds": item["before"]["stage_greens_seconds"]}
        return Mock(recommend=Mock(return_value=advice))

    def assert_retained(self, result, reason):
        self.assertIn(reason, [i["reason"] for i in result["corridors"][self.key]["issues"]])
        self.assertEqual(set(result["roads"]), set("ABC"))
        for item in result["roads"].values():
            self.assertEqual(item["choice"], "retain_original_path")
            self.assertNotIn("proposed_s", item)

    def test_absent_disabled_late_and_no_invocation_after_deadline(self):
        self.assert_retained(self.review(SynergyScheduler()), "strategy_absent")
        strategy = Mock()
        scheduler = SynergyScheduler(strategy)
        self.route = replace(self.route, enabled=False)
        self.assert_retained(self.review(scheduler), "corridor_disabled")
        self.route = replace(self.route, enabled=True)
        self.clock.return_value = self.now + 1000
        self.assert_retained(self.review(scheduler), "timeout")
        strategy.recommend.assert_not_called()
        self.clock.return_value = self.now

        def late(*args, **kwargs):
            self.clock.return_value = self.now + 1000
            return self.proposal
        strategy.recommend.side_effect = late
        self.assert_retained(self.review(scheduler), "late_result")

    def test_expiry_during_snapshot_copy_prevents_start_and_releases_slot(self):
        strategy = Mock(recommend=Mock(return_value=self.proposal))
        scheduler = SynergyScheduler(strategy)

        def slow_copy(batch):
            self.clock.return_value = self.now + 1000
            return deepcopy(batch)

        with (patch("control.dispatch.scheduler.deepcopy", side_effect=slow_copy),
              patch("control.dispatch.scheduler.Thread.start", new=lambda thread: thread.run())):
            result = self.review(scheduler)
        self.assert_retained(result, "timeout")
        self.assertIsNone(result["corridors"][self.key]["received_at_ms"])
        strategy.recommend.assert_not_called()
        self.clock.return_value = self.now
        self.assertEqual(self.review(scheduler)["roads"]["B"]["choice"], "compare_green_wave")

    def test_expiry_during_safety_review_precedes_conflict_resolution(self):
        from safety.coordination import check_advice

        scheduler = SynergyScheduler(self.wave, region_controller=self.region_provider())

        def check_then_advance(entry, *args, **kwargs):
            checked = check_advice(entry, *args, **kwargs)
            if kwargs["wave_road"] is None and entry is self.batch["roads"]["B"]:
                self.clock.return_value = self.now + elapsed
            return checked

        # 两份建议都在采集时刻返回。区域在 2s 到期，整批在 3s 截止。
        for elapsed, wave_issue, region_issue in (
            (1999, "strategy_conflict", "strategy_conflict"),
            (2000, None, "recommendation_expired"),
            (3000, "deadline_elapsed", "deadline_elapsed"),
        ):
            with (self.subTest(elapsed=elapsed),
                  patch("control.dispatch.scheduler.Thread.start", new=lambda thread: thread.run()),
                  patch("control.dispatch.coordination_shadow.check_advice", side_effect=check_then_advance)):
                self.clock.return_value = self.now
                report = self.review(scheduler, region=self.region, timeout_ms=3000)
                self.assertEqual({i["reason"] for i in report["region"]["issues"]}, {region_issue})
                if wave_issue:
                    self.assert_retained(report, wave_issue)
                else:
                    self.assertEqual({r["choice"] for r in report["roads"].values()}, {"compare_green_wave"})
                self.assertEqual(report["as_of_ms"], self.now + elapsed)

    def test_same_millisecond_conflict_and_newer_feedback_hold_both_groups(self):
        scheduler = SynergyScheduler(self.wave, region_controller=self.region_provider())
        history = self.batch["roads"]["B"]["feedback"]["history"]
        latest = history[-1]
        for extra, reason in ((dict(latest, program="3"), "feedback_conflicting"),
                              (dict(latest, stage_no="6"), "feedback_conflicting"),
                              (dict(latest, observed_at_ms=self.now), "feedback_unverified")):
            with self.subTest(extra=extra):
                history.insert(-1, extra)
                result = self.review(scheduler, region=self.region)
                history.pop(-2)
                self.assert_retained(result, reason)
                self.assertIn({"road": "B", "reason": reason}, result["region"]["issues"])
        history.insert(-1, dict(latest))
        self.assertEqual(self.check()["roads"]["B"]["choice"], "compare_green_wave")

    def test_stage_numbers_must_match_publication_in_order(self):
        permission = self.context["decisions"][1]["flow_dispatch"]
        slot = permission["platform_schedule"] = {"program": "2", "stage_numbers": ["01", 6]}
        self.assertEqual(self.check()["roads"]["B"]["choice"], "compare_green_wave")
        for edit in ({"stage_numbers": ["6", "1"]}, {"stage_numbers": ["1"]}, {"program": "9"}):
            permission["platform_schedule"] = dict(slot, **edit)
            self.assert_retained(self.check(), "publication_unverified")
        del permission["platform_schedule"]
        stages = self.batch["roads"]["B"]["candidate"]["stages"]
        for number in (None, "01"):
            stages[1]["stage_no"] = number
            self.assert_retained(self.check(), "feedback_stage_unverified")

    def test_zero_placeholder_cannot_be_current_but_is_preserved(self):
        from safety.coordination import check_advice

        entry = self.batch["roads"]["B"]
        stages = entry["candidate"]["stages"]
        advice = self.region_provider().recommend.return_value["roads"]["B"]
        stages.insert(0, dict(phase="L", stage_no="7", min_green_s=0, max_green_s=0, green_s=0))
        advice["before"]["stage_greens_seconds"].insert(0, 0)
        advice["stage_greens_seconds"].insert(0, 0)
        kwargs = dict(captured=self.now, expires=self.now + 1000, max_age_s=30, decision={})
        self.assertEqual(check_advice(entry, advice, **kwargs)["issues"], [])
        entry["feedback"]["history"][-1]["stage_no"] = "7"
        self.assertEqual(check_advice(entry, advice, **kwargs)["issues"], ["feedback_stage_unverified"])

    def test_stuck_provider_is_bounded_and_cannot_feed_a_later_batch(self):
        entered, release = Event(), Event()
        self.addCleanup(release.set)

        def stuck(*args, **kwargs):
            entered.set()
            release.wait(5)
            return self.proposal

        strategy = Mock(recommend=Mock(side_effect=stuck))
        scheduler = SynergyScheduler(strategy)
        self.assert_retained(self.review(scheduler, timeout_ms=80), "timeout")
        self.assertTrue(entered.is_set())
        self.assert_retained(self.review(scheduler), "strategy_busy")
        strategy.recommend.assert_called_once()
        release.set()

    def test_slow_peer_leaves_room_before_both_deadlines_and_cannot_backdate_review(self):
        # 首个建议正常返回，第二个策略在等待窗口内始终未完成。模拟实际唤醒延迟。
        for budget, late in ((100, False), (50000, False), (100, True)):
            with self.subTest(budget=budget, late=late):
                release = Event()
                self.addCleanup(release.set)
                region = Mock(recommend=Mock(side_effect=lambda *a, **kw: release.wait(5)))
                self.clock.return_value = self.now

                def advance(pending, *, timeout, return_when):
                    if len(pending) == 2:
                        return wait(pending, timeout=2, return_when=return_when)
                    self.clock.return_value = self.now + (budget if late else round(timeout * 1000))
                    return set(), set(pending)

                with patch("control.dispatch.scheduler.wait", side_effect=advance):
                    result = self.review(SynergyScheduler(self.wave, region_controller=region),
                                         region=self.region, timeout_ms=budget)
                release.set()
                self.assertEqual(result["region"]["issues"][0]["reason"], "timeout")
                self.assertEqual(result["as_of_ms"], self.clock.return_value)
                if late:
                    self.assert_retained(result, "deadline_elapsed")
                else:
                    self.assertLess(result["as_of_ms"], min(result["deadline_ms"], self.proposal["valid_until_ms"]))
                    self.assertEqual(result["roads"]["B"]["choice"], "compare_green_wave")

    def test_no_mutation_and_cross_batch_result_cannot_change_current_choice(self):
        original = deepcopy(self.batch)

        def corrupt(batch, route, **kwargs):
            batch["roads"]["B"]["candidate"]["stages"][0]["green_s"] = 1
            return dict(self.proposal, batch_id="previous")

        bad = Mock(recommend=Mock(side_effect=corrupt))
        self.assert_retained(self.review(SynergyScheduler(bad)), "proposal_identity_mismatch")
        self.assertEqual(self.batch, original)

    def test_region_shares_gate_and_overlap_rejects_both_whole_groups(self):
        provider = self.region_provider()
        scheduler = SynergyScheduler(self.wave, region_controller=provider)
        report = self.review(scheduler, region=self.region)
        self.assert_retained(report, "strategy_conflict")
        self.assertIn({"road": "A", "reason": "strategy_conflict"}, report["region"]["issues"])
        provider.recommend.assert_called_once()
        report = self.review(scheduler, region=replace(self.region, enabled=False))
        self.assertEqual(report["roads"]["A"]["choice"], "compare_green_wave")
        provider.recommend.assert_called_once()
        scheduler.green_wave = None
        report = self.review(scheduler, region=self.region)
        self.assertEqual([report["roads"][r]["choice"] for r in "ABC"],
                         ["compare_region", "compare_region", "retain_original_path"])
        provider.recommend.return_value["roads"]["B"]["stage_greens_seconds"] = [45, 10]
        report = self.review(scheduler, region=self.region)
        self.assertTrue(all(item["choice"] == "retain_original_path" for item in report["roads"].values()))
        self.assertIn({"road": "B", "reason": "phase_1_out_of_bounds"}, report["region"]["issues"])

    def test_runtime_region_result_is_separate_from_the_legacy_wave_query(self):
        from safety.coverage import bounds_check

        stream = Mock(read=Mock(return_value=deepcopy(self.batch)))
        batch = SimpleNamespace(**self.batch, finals=self.args["finals"])
        logger = Mock()
        observer = GreenWaveShadow(self.route, stream, 4, region=self.region,
                                   region_controller=self.region_provider())
        observer.scheduler.green_wave = None
        safety = {"safety_status": "partial", "bounds_check": bounds_check([0, 1], [], [0, 1], [])}
        traces = {
            d["intersection_id"]: SimpleNamespace(
                **d, trace_id=d["intersection_id"], input_timestamp=self.now / 1000,
                safety_report=safety, input_request=None,
            ) for d in self.args["decisions"]
        }
        observer.review(batch, traces, logger)
        observer.worker.join(timeout=2)
        self.assertFalse(observer.worker.is_alive())
        events = [json.loads(call.args[1]) for call in logger.info.call_args_list]
        combined, wave = events
        self.assertEqual(combined["event"], "aitc.strategy_shadow")
        self.assertEqual(combined["roads"]["B"]["choice"], "compare_region")
        self.assertEqual(wave["event"], "aitc.green_wave_shadow")
        self.assertEqual(wave["roads"]["B"]["choice"], "retain_original_path")
        self.assertNotIn("proposed_s", wave["roads"]["B"])
        self.assertNotIn("region", wave)

    def test_safety_coverage_uses_only_candidate_limits(self):
        candidate = self.batch["roads"]["B"]["candidate"]
        check = self.check()["corridors"][self.key]["safety"]["B"]
        self.assertEqual(check["status"], "partial")
        self.assertIn("phase_0_bounds", check["checked"])
        self.assertIn("minimum_total_green", check["checked"])
        self.assertEqual(set(check["missing_rules"]), {
            "conflict_matrix", "yellow_all_red", "pedestrian_min_green", "published_bounds", "max_total_green_s",
        })
        candidate["max_total_green_s"] = 78
        check = self.check()["corridors"][self.key]["safety"]["B"]
        self.assertIn("max_total_green_s", check["checked"])
        self.assertNotIn("max_total_green_s", check["missing_rules"])
        candidate["max_total_green_s"] = 77
        self.assert_retained(self.check(), "exceeds_total_green_limit")
        del candidate["stages"][0]["min_green_s"]
        self.assert_retained(self.check(), "phase_0_bounds_missing")

    def test_rejects_malformed_or_unsafe_suggestions_without_repairs(self):
        roads = self.proposal["roads"]
        original = deepcopy(roads["B"])
        for edits, reason in (
            ({"config_version": "other"}, "candidate_version_mismatch"),
            ({"program": "3"}, "candidate_program_mismatch"),
            ({"before": {"stage_greens_seconds": [41, 36]}}, "candidate_greens_mismatch"),
            ({"stage_greens_seconds": [True, 77]}, "invalid_stage_greens"),
            ({"stage_greens_seconds": [78]}, "invalid_stage_greens"),
            ({"stage_greens_seconds": [18, 60]}, "phase_0_out_of_bounds"),
            ({"stage_greens_seconds": [22, 30]}, "below_minimum_total_green"),
            ({"stage_greens_seconds": [42, 37]}, "common_cycle_mismatch"),
            ({"green_start_seconds": 90}, "invalid_green_start"),
            ({"green_start_seconds": 27}, "invalid_green_start"),
            ({"travel_seconds": 26}, "green_window_mismatch"),
            ({"green_windows_seconds": [[20, 60]]}, "green_window_mismatch"),
            ({"arrival_light": "outside_green"}, "green_window_mismatch"),
            ({"coordination_stage_index": False}, "coordination_stage_mismatch"),
        ):
            with self.subTest(reason=reason):
                roads["B"] = dict(original, **edits)
                self.assert_retained(self.check(), reason)
                self.assertEqual(roads["B"], dict(original, **edits))
        del roads["B"]
        self.assert_retained(self.check(), "invalid_proposal")

    def test_shadow_checks_period_end_and_published_validity_without_rewriting_advice(self):
        self.route = replace(self.route, enabled_periods=((time(15), time(16, 0, 2)),))
        original = deepcopy(self.proposal)
        self.assert_retained(self.check(), "validity_exceeds_enabled_period")
        self.assertEqual(self.proposal, original)
        self.proposal = self.wave.recommend(self.batch, self.route)
        self.assertEqual(self.proposal["valid_until_ms"], self.now + 2000)
        permission = self.context["decisions"][1]["flow_dispatch"]
        permission["valid_until"] = self.now / 1000 + 2
        self.assertEqual(self.check()["roads"]["B"]["choice"], "compare_green_wave")
        for expiry in (None, float("nan"), self.now / 1000 - 1, self.now / 1000 + 1.5):
            permission["valid_until"] = expiry
            self.assert_retained(self.check(), "published_validity_unverified")

    def test_registered_wrapping_green_window_matches_json_replay(self):
        a, b, c = self.route.roads
        self.route = replace(self.route, roads=(a, b, replace(c, travel_seconds=94)))
        self.proposal = json.loads(json.dumps(self.wave.recommend(self.batch, self.route)))
        self.assertEqual(len(self.proposal["roads"]["C"]["green_windows_seconds"]), 2)
        self.assertEqual(self.check()["roads"]["C"]["choice"], "compare_green_wave")

    def test_business_day_feedback_expiry_and_publication_safety_match(self):
        self.assertEqual(self.check()["business_date"], "2027-01-15")
        decision = self.context["decisions"][0]
        decision["input_timestamp"] = self.now / 1000 - 86400
        self.assert_retained(self.check(), "decision_day_mismatch")
        del decision["input_timestamp"]
        decision["safety_report"] = {"safety_status": "partial"}
        self.assert_retained(self.check(), "published_bounds_unverified")
        del decision["safety_report"]
        self.proposal["valid_until_ms"] += 1
        self.assert_retained(self.check(), "validity_unverified")
        self.context.update(as_of_ms=self.now + 86400000, deadline_ms=self.now + 86400100)
        self.proposal["valid_until_ms"] = self.now + 86400200
        self.assert_retained(self.check(), "business_day_changed")
