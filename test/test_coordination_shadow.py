"""按同批时间和输入证据核对主控的走廊选择，保持单口结果不变。"""

from contextlib import redirect_stdout
from copy import deepcopy
from dataclasses import replace
import io
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from control.synergy.green_wave import GreenWaveController
from tools.compare_green_wave import compare_batches, load_batches, load_corridor, main


EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "tongzhou_coordination"


class CoordinationShadowTest(TestCase):
    def setUp(self):
        self.batch, _ = load_batches([EXAMPLES / "input.json"])
        self.corridor = load_corridor(EXAMPLES / "corridor.json")
        self.ctx = json.loads((EXAMPLES / "arbitration.json").read_text())["normal"]
        self.now = self.batch["captured_at_ms"]
        self.key = self.corridor.corridor_id

    def compare(self, *others):
        result = compare_batches([self.batch], [self.corridor, *others], arbitration={"normal": self.ctx})
        return result["results"][0]

    def assert_held(self, reason, road=None):
        result = self.compare()
        self.assertIn({"reason": reason, **({"road": road} if road else {})},
                      result["corridors"][self.key]["issues"])
        for choice in result["roads"].values():
            self.assertEqual(choice["choice"], "retain_original_path")
            self.assertNotIn("proposed_s", choice)

    def test_safety_fallback_blocks_even_if_greens_happen_to_match(self):
        decision = self.ctx["decisions"][0]
        decision["safety_report"] = {"fallback_source": "baseline"}
        self.assert_held("safety_fallback", decision["intersection_id"])

    def test_command_reports_one_choice_per_road(self):
        output = io.StringIO()
        with redirect_stdout(output):
            main(["--corridor", str(EXAMPLES / "corridor.json"), "--arbitration",
                  str(EXAMPLES / "arbitration.json"), str(EXAMPLES / "input.json")])
        report = json.loads(output.getvalue())
        self.assertTrue(report["read_only"])
        self.assertEqual(report["mode"], "shadow")
        normal, missing = report["results"]
        self.assertEqual(normal["corridors"][self.key]["common_cycle_seconds"], 90)
        self.assertEqual(normal["roads"]["B"]["original_s"], [41, 35])
        self.assertEqual(normal["roads"]["B"]["proposed_s"], [41, 37])
        self.assertEqual(missing["corridors"][self.key]["issues"], [{"road": "B", "reason": "feedback_missing"}])

    def test_expiry_and_late_evidence(self):
        for now, deadline, arrived, reason in [
            (100, 200, None, "pending"),
            (28800, 30000, None, "recommendation_expired"),
            (28800, 30000, 28900, "recommendation_expired"),
            (200, 200, None, "timeout"),
            (200, 200, 201, "timeout"),
            (200, 200, 200, "late_result"),
            (300, 200, 100, "deadline_elapsed"),
            (28800, 30000, 100, "recommendation_expired"),
        ]:
            with self.subTest(reason=reason):
                arrivals = {} if arrived is None else {self.key: self.now + arrived}
                self.ctx.update(as_of_ms=self.now + now, deadline_ms=self.now + deadline, received_at_ms=arrivals)
                self.assert_held(reason)

    def test_manual_override_and_unverified_finalization(self):
        final = self.ctx["flow_control_final"][1]
        final["after_floating_before_bounds"][0] += 1
        self.assert_held("manual_adjustment", "B")
        final["before_floating"][0] += 1
        self.assert_held("other_adjustment", "B")
        final["after_floating_before_bounds"] = []
        self.assert_held("manual_evidence_missing", "B")
        final["state"] = "3"
        self.assert_held("final_layout_unverified", "B")

    def test_regional_evidence_is_source_timed_and_summaries_are_unknown(self):
        snapshot = self.ctx["decisions"][1]["traffic_snapshot"]
        for event, reason in [
            ({"createTime": "1799999999"}, "recent_overflow"),
            ({"createTime": "2027-01-15 15:59:59", "state": "1"}, "recent_overflow"),
            ({"createTime": "1800000001"}, "overflow_unverified"),
            ({"createTime": "?", "state": "1"}, "overflow_unverified"),
        ]:
            with self.subTest(event=event):
                snapshot["overflow_map"] = {"overflow_L": event}
                self.assert_held(reason, "B")
        snapshot["overflow_map"] = {"overflow_L": {"createTime": "1799999400"}}
        self.assertEqual(self.compare()["roads"]["B"]["choice"], "compare_green_wave")
        snapshot["overflow_map"] = {"trace_summary": "bucket_count", "buckets": 0}
        self.assert_held("overflow_evidence_missing", "B")

    def test_nested_overflow_map_checks_only_current_road_and_blocks_omitted_values(self):
        snapshot = self.ctx["decisions"][1]["traffic_snapshot"]
        recent = {"overflow_U": {"createTime": "1799999999"}}
        snapshot["overflow_map"] = {"A": recent, "B": {}}
        self.assertEqual(self.compare()["roads"]["B"]["choice"], "compare_green_wave")
        snapshot["overflow_map"] = {"A": {}, "B": recent}
        self.assert_held("recent_overflow", "B")
        marker = {"trace_omitted": "cycle"}
        for events in ({"A": recent}, marker, {"B": marker}, {"overflow_L": marker},
                       {"B": {"overflow_U": marker}}, {"overflow_U": {"createTime": marker}}):
            with self.subTest(events=events):
                snapshot["overflow_map"] = events
                self.assert_held("overflow_evidence_missing", "B")

    def test_publication_must_still_match_candidate_after_bounds_and_safety(self):
        decision = self.ctx["decisions"][1]
        plan, permission = decision["formatted_plan"], decision["flow_dispatch"]
        for changed in ({"formatted_plan": None},
                        {"formatted_plan": dict(plan, id="A")},
                        {"formatted_plan": dict(plan, programID=4)},
                        {"formatted_plan": dict(plan, phase=[{"duration": 41}])},
                        {"formatted_plan": dict(plan, phase=[{"duration": 41}, {"duration": 37}])},
                        {"flow_dispatch": dict(permission, phases=["UD", "LR"])},
                        {"flow_dispatch": dict(permission, checked_greens=[41, 37])}):
            with self.subTest(changed=changed):
                self.ctx["decisions"][1] = {**decision, **changed}
                self.assert_held("publication_unverified", "B")

    def test_blocked_proposal_remains_visible_only_as_advice(self):
        self.ctx["received_at_ms"] = {}
        result = self.compare()
        review = result["corridors"][self.key]
        self.assertEqual(review["issues"], [{"reason": "pending"}])
        advice = review["recommendation"]["roads"]["B"]
        self.assertEqual(advice["before"]["stage_greens_seconds"], [41, 35])
        self.assertEqual(advice["stage_greens_seconds"], [41, 37])
        self.assertNotIn("proposed_s", result["roads"]["B"])

    def test_invalid_context_raises_value_error(self):
        original = self.ctx
        for key in ("as_of_ms", "deadline_ms", "received_at_ms"):
            with self.subTest(missing=key), self.assertRaises(ValueError):
                self.ctx = dict(original)
                del self.ctx[key]
                self.compare()
        for context in (None, [], dict(original, decisions=None), dict(original, flow_control_final={}),
                        dict(original, as_of_ms=True), dict(original, received_at_ms={self.key: "bad"})):
            with self.subTest(context_type=type(context)), self.assertRaises(ValueError):
                self.ctx = context
                self.compare()

    def test_shadow_compares_numeric_stage_ids_with_padding(self):
        entry = self.batch["roads"]["B"]
        entry["feedback"]["history"][-1]["stage_no"] = "006"
        self.assertEqual(self.compare()["roads"]["B"]["choice"], "compare_green_wave")

    def test_only_known_stage_and_observed_candidate_can_be_compared(self):
        entry = self.batch["roads"]["B"]
        feedback = entry["feedback"]["history"][-1]
        feedback["stage_no"] = "99"
        # 若策略层已拒绝未知阶段，保留策略的具体原因同样可接受。
        report = self.compare()
        self.assertEqual(report["roads"]["A"]["choice"], "retain_original_path")
        self.assertEqual(report["corridors"][self.key]["issues"][0]["road"], "B")
        feedback["stage_no"] = "6"
        self.assertEqual(self.compare()["roads"]["B"]["choice"], "compare_green_wave")
        entry["candidate"]["mode"] = "reference"
        self.assert_held("protected_candidate", "B")
        self.ctx["decisions"][1]["status"] = "withheld"
        self.assert_held("publication_unverified", "B")

    def test_cross_batch_and_duplicate_evidence_are_rejected(self):
        b = self.ctx["decisions"][1]
        b["batch_id"] = "other"
        with self.assertRaisesRegex(ValueError, "其他批次"):
            self.compare()
        b["batch_id"] = "normal"
        self.ctx["decisions"].append(b)
        with self.assertRaisesRegex(ValueError, "重复记录"):
            self.compare()
        with self.assertRaisesRegex(ValueError, "一一对应"):
            compare_batches([self.batch], [self.corridor], arbitration={})

    def test_blocked_corridor_does_not_suppress_an_independent_pair(self):
        other = replace(self.corridor, corridor_id="another", roads=(
            replace(self.corridor.roads[0], road_id="D"), replace(self.corridor.roads[1], road_id="E"),
        ))
        self.ctx["received_at_ms"]["another"] = self.now + 5
        for road in ("D", "E"):
            self.batch["roads"][road] = deepcopy(self.batch["roads"]["A"])
            decision = deepcopy(self.ctx["decisions"][0])
            decision["intersection_id"] = decision["formatted_plan"]["id"] = road
            self.ctx["decisions"].append(decision)
            self.ctx["flow_control_final"].append(dict(self.ctx["flow_control_final"][0], cross_id=road))
        self.ctx["decisions"][1]["traffic_snapshot"]["overflow_map"]["overflow_U"] = {"createTime": "1799999999"}
        choices = self.compare(other)["roads"]
        for road in "ABC":
            self.assertEqual(choices[road]["choice"], "retain_original_path")
        self.assertEqual(choices["D"]["choice"], "compare_green_wave")
        self.assertEqual(choices["E"]["choice"], "compare_green_wave")

    def test_corridor_is_atomic_and_reruns_do_not_mutate_inputs(self):
        overlap = replace(self.corridor, corridor_id="another")
        self.ctx["received_at_ms"]["another"] = self.now + 100
        original = deepcopy((self.batch, self.ctx))
        with patch.object(GreenWaveController, "recommend", wraps=GreenWaveController().recommend) as run:
            result = self.compare(overlap, self.corridor)
            self.assertEqual(run.call_count, 2)
        self.assertEqual(result, self.compare(overlap))
        self.assertEqual(original, (self.batch, self.ctx))
        for route in result["corridors"].values():
            self.assertIn({"road": "B", "reason": "corridor_conflict"}, route["issues"])
            self.assertEqual(route["recommendation"]["common_cycle_seconds"], 90)
        self.assertEqual(result["roads"]["B"]["choice"], "retain_original_path")
        other = replace(overlap, enabled=False)
        report = self.compare(other)
        self.assertEqual(report["roads"]["B"]["corridor_id"], self.key)
        self.assertEqual(report["corridors"]["another"]["issues"][0]["reason"], "corridor_disabled")
