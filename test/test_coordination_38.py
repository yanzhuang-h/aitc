"""38 号合成包在两个真实建议器、主控联合仲裁及两种影子日志间的契约。"""

from copy import deepcopy
import json
from unittest import TestCase
from unittest.mock import Mock, patch

from control.dispatch.coordination_shadow import arbitrate_shadow
from control.dispatch.scheduler import SynergyScheduler
from control.synergy.green_wave import GreenWaveController
from control.synergy.region import RegionController
from runtime.green_wave_shadow import GreenWaveShadow
from test.coordination_38 import fixture, pilot_batch
from tools.compare_region import SOURCE_FIELDS, replay_region


def dispatch(case, *, wave=True, region=True):
    scheduler = SynergyScheduler(GreenWaveController() if wave else None,
                                 region_controller=RegionController() if region else None)
    with patch("control.dispatch.scheduler._now_ms", return_value=case.batch["captured_at_ms"]):
        return scheduler.review_batch(
            case.batch, case.corridor, region=case.scope if region else None,
            deadline_ms=case.context["deadline_ms"], decisions=case.context["decisions"],
            finals=case.context["flow_control_final"],
        )


def canonical(value):
    # CLI 的时间窗为数组。保留类型、数值和顺序差异，包括 True 与 1。
    return json.dumps(value, sort_keys=True, allow_nan=False)


class Coordination38Tests(TestCase):
    def test_four_batches_and_four_modes_keep_publication_and_permissions(self):
        expected = fixture("expected")
        self.assertEqual(set(expected), {"normal", "missing_b", "expired", "conflict"})
        for name, gold in expected.items():
            case = pilot_batch(name)
            frozen = deepcopy(case)
            for wave, region in [(False, False), (True, False), (False, True), (True, True)]:
                with self.subTest(batch=name, wave=wave, region=region):
                    report = dispatch(case, wave=wave, region=region)
                    self.assertEqual(case, frozen)
                    self.assertEqual(report["batch_id"], name)
                    self.assertEqual(list(report["roads"]), ["A", "B", "C"])
                    if wave and region:
                        self.assertEqual(canonical(report), canonical(case.joint))
                        self.assertEqual(case.wave["reason"], gold["green_wave_reason"])
                        self.assertEqual(case.region["reason"], gold["region_reason"])
                        choice = gold["joint_choice"]
                        if name == "normal":
                            for item in (report["region"], report["corridors"][case.corridor.corridor_id]):
                                self.assertEqual(item["issues"], [
                                    {"road": r, "reason": "strategy_conflict"} for r in ("A", "B", "C")
                                ])
                    elif wave and name != "missing_b":
                        choice = "compare_green_wave"
                    elif region and name == "normal":
                        choice = "compare_region"
                    else:
                        choice = "retain_original_path"
                    for road, row in report["roads"].items():
                        self.assertEqual(row["choice"], choice, road)
                        if choice == "retain_original_path":
                            self.assertNotIn("proposed_s", row)
                        else:
                            strategy = case.wave if wave else case.region
                            expected_road = strategy["roads"][road]
                            self.assertEqual(row["original_s"], expected_road["before"]["stage_greens_seconds"])
                            self.assertEqual(row["proposed_s"], expected_road["stage_greens_seconds"])

    def test_region_selection_only_appears_in_combined_shadow(self):
        case = pilot_batch()
        shadow = GreenWaveShadow(case.corridor, None, 4, region=case.scope, region_controller=RegionController())
        shadow.scheduler.green_wave = None
        log = Mock()
        with patch("control.dispatch.scheduler._now_ms", return_value=case.batch["captured_at_ms"]):
            shadow._review(case.batch, case.context["decisions"], case.context["flow_control_final"], {}, log)
        events = [json.loads(call.args[1]) for call in log.info.call_args_list]
        joint, legacy = events
        self.assertEqual([event["event"] for event in events], ["aitc.strategy_shadow", "aitc.green_wave_shadow"])
        self.assertTrue(joint["read_only"] and legacy["read_only"])
        self.assertNotIn("region", legacy)
        for road in case.scope.members:
            self.assertEqual(joint["roads"][road]["choice"], "compare_region")
            self.assertEqual(legacy["roads"][road]["choice"], "retain_original_path")
            self.assertNotIn("region_id", legacy["roads"][road])

    def test_invalid_link_provenance_does_not_override_snapshot_or_infer_from_alerts(self):
        case = pilot_batch()
        key = case.batch["batch_id"]
        case.batch["roads"]["A"]["overflow_map"] = {"overflow_L": {"state": "1"}}
        original = deepcopy(case.batch)
        link = fixture("links")[key]
        variants = [{"region_id": "other"}, {"config_version": "other"}, {"captured_at_ms": 1800000000}]
        variants += [{"sources": {**link["sources"], field: " "}} for field in SOURCE_FIELDS]
        for change in variants:
            with self.subTest(change=change):
                report = replay_region(case.scope, [case.batch], {key: {**link, **change}})["results"][key]
                self.assertEqual(report["reason"], "link_inputs_missing")
                self.assertEqual(report["link_evidence"]["status"], "unverified")
                self.assertNotIn("roads", report)
                self.assertEqual(case.batch, original)
        with self.assertRaises(ValueError):
            replay_region(case.scope, [case.batch], {"unrelated": link})

    def test_mismatched_advice_only_disqualifies_its_own_group(self):
        case = pilot_batch()
        key, area = case.corridor.corridor_id, case.scope.region_id
        for field in ("batch_id", "region_id", "config_version", "candidate_version"):
            with self.subTest(field=field):
                region = deepcopy(case.region)
                if field == "candidate_version":
                    region["roads"]["B"]["config_version"] = "other"
                    reason = "candidate_version_mismatch"
                else:
                    region[field] = "other"
                    reason = "proposal_identity_mismatch"
                result = arbitrate_shadow(case.batch, {key: case.corridor}, {key: case.wave, area: region},
                                          case.context, region=case.scope)
                self.assertEqual(result["region"]["issues"][0]["reason"], reason)
                self.assertEqual([r["choice"] for r in result["roads"].values()], ["compare_green_wave"] * 3)

    def test_expiry_is_exclusive_for_link_and_candidate(self):
        case = pilot_batch()
        captured = case.batch["captured_at_ms"]
        link = case.batch["region_link"]
        candidate = case.batch["roads"]["A"]["candidate"]
        for until_s, offset, reason in [
            (60, 4999, "storage_aware_adjustment"), (60, 5000, "link_inputs_expired"),
            (1, 999, "storage_aware_adjustment"), (1, 1000, "candidate_expired"),
        ]:
            with self.subTest(until_s=until_s, offset=offset):
                candidate["valid_until_s"] = captured // 1000 + until_s
                report = RegionController().recommend(case.batch, case.scope, evaluated_at_ms=captured + offset)
                self.assertEqual(report["reason"], reason)
                if report["status"] == "recommended":
                    self.assertEqual(report["valid_until_ms"], min(link["valid_until_ms"], captured + until_s * 1000))

    def test_duplicate_mapping_zero_placeholder_conflicting_feedback_and_types(self):
        case = pilot_batch()
        for reason in ("link_stage_unmapped", "feedback_stage_unverified", "feedback_conflicting",
                       "link_inputs_invalid", "candidate_invalid"):
            with self.subTest(reason=reason):
                batch = deepcopy(case.batch)
                entry = batch["roads"]["A"]
                stages = entry["candidate"]["stages"]
                history = entry["feedback"]["history"]
                if reason == "link_stage_unmapped":
                    stages[1]["stage_no"] = "01"
                elif reason == "feedback_stage_unverified":
                    stages.insert(0, dict(stage_no="7", phase="U", green_s=0, min_green_s=0, max_green_s=0))
                    advice = RegionController().recommend(batch, case.scope, evaluated_at_ms=batch["captured_at_ms"])
                    self.assertEqual(advice["roads"]["A"]["stage_greens_seconds"], [0, 32, 43])
                    history[-1]["stage_no"] = "7"
                elif reason == "feedback_conflicting":
                    history[0]["observed_at_ms"] = history[-1]["observed_at_ms"]
                elif reason == "link_inputs_invalid":
                    batch["region_link"]["queue_vehicles"] = True
                else:
                    entry["candidate"]["valid_until_s"] = True
                result = RegionController().recommend(batch, case.scope, evaluated_at_ms=batch["captured_at_ms"])
                self.assertEqual((result["status"], result["reason"]), ("skipped", reason))
                self.assertNotIn("roads", result)
