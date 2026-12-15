"""三路口离线回放，采用 PR #185 的批次结构和独立的模拟配时。"""

from copy import deepcopy
from dataclasses import replace
from datetime import time
import unittest

from control.synergy.green_wave import GreenWaveController, GreenWaveCorridor, GreenWaveRoad


CAPTURED_AT_MS = 1_800_000_000_000  # 北京时间 16:00:00
BASELINE_STARTS = {"A": 0, "B": 45, "C": 20}


def _normal_batch():
    roads = {}
    for index, (road_id, green, balance) in enumerate((
        ("A", 35, 40), ("B", 30, 44), ("C", 25, 54),
    )):
        roads[road_id] = {
            "candidate_status": "available",
            "candidate": {
                "program": "2",
                "config_version": "candidate-v1",
                "valid_until_s": CAPTURED_AT_MS // 1000 + 60,
                "max_total_green_s": None,
                "stages": [
                    {"phase": "LR", "stage_no": "1", "green_s": green,
                     "min_green_s": 20, "max_green_s": 55},
                    {"phase": "UD", "stage_no": "6", "green_s": balance,
                     "min_green_s": 30, "max_green_s": 65},
                ],
            },
            "feedback": {
                "status": "observed",
                "history": [
                    {"observed_at_ms": CAPTURED_AT_MS - 4_000 - index * 100,
                     "stage_no": "6", "program": "2"},
                    {"observed_at_ms": CAPTURED_AT_MS - 1_000 - index * 100,
                     "stage_no": "1", "program": "2"},
                ],
            },
        }
    return {"batch_id": "normal", "captured_at_ms": CAPTURED_AT_MS, "roads": roads}


def _missing_b_batch():
    batch = _normal_batch()
    batch["batch_id"] = "missing_b"
    batch["roads"]["B"]["feedback"] = {"status": "missing", "history": []}
    return batch


class GreenWaveStrategyTest(unittest.TestCase):
    def setUp(self):
        self.strategy = GreenWaveController()
        self.corridor = GreenWaveCorridor(
            corridor_id="tongzhou-replay",
            config_version="corridor-v1",
            roads=(
                GreenWaveRoad("A", 0, "LR", clearance_seconds=15, travel_seconds=0),
                GreenWaveRoad("B", 0, "LR", clearance_seconds=12, travel_seconds=25),
                GreenWaveRoad("C", 0, "LR", clearance_seconds=15, travel_seconds=55),
            ),
            enabled_periods=((time(15), time(17)),),
            enabled=True,
        )

    def test_normal_replay_has_twenty_second_green_band_and_honors_bounds(self):
        batch = _normal_batch()
        original = deepcopy(batch)
        result = self.strategy.recommend(
            batch, self.corridor, replay_start_seconds=BASELINE_STARTS,
        )
        self.assertEqual(batch, original)
        self.assertEqual(result, self.strategy.recommend(
            batch, self.corridor, replay_start_seconds=BASELINE_STARTS,
        ))
        self.assertEqual(result["status"], "recommended")
        self.assertEqual(result["reason"], "green_band_found")
        self.assertEqual(result["batch_id"], "normal")
        self.assertEqual(result["config_version"], "corridor-v1")
        self.assertEqual(result["valid_until_ms"], CAPTURED_AT_MS + 28_800)
        self.assertEqual(result["common_cycle_seconds"], 90)
        self.assertEqual(result["reference_road_id"], "A")
        self.assertEqual(result["departure_windows_seconds"], [(0, 20)])
        self.assertEqual(result["bandwidth_seconds"], 20)
        self.assertEqual(result["before_departure_windows_seconds"], [])
        self.assertEqual(result["before_bandwidth_seconds"], 0)
        expected = {
            "A": (90, 0, (0, 35), "green"),
            "B": (86, 20, (20, 50), "outside_green"),
            "C": (94, 50, (50, 75), "outside_green"),
        }
        for road in self.corridor.roads:
            before_cycle, start, window, before_light = expected[road.road_id]
            road_result = result["roads"][road.road_id]
            self.assertEqual(road_result["before"]["cycle_seconds"], before_cycle)
            self.assertEqual(road_result["before"]["arrival_light"], before_light)
            self.assertEqual(road_result["green_start_seconds"], start)
            self.assertEqual(road_result["green_windows_seconds"], [window])
            self.assertEqual(road_result["arrival_light"], "green")
            greens = road_result["stage_greens_seconds"]
            stages = batch["roads"][road.road_id]["candidate"]["stages"]
            self.assertEqual(sum(greens) + road.clearance_seconds, 90)
            for value, stage in zip(greens, stages):
                self.assertLessEqual(stage["min_green_s"], value)
                self.assertLessEqual(value, stage["max_green_s"])

    def test_recent_stage_samples_keep_baseline_start_unknown(self):
        for starts in (None, {"B": 45, "C": 20}):
            with self.subTest(replay_starts=starts):
                result = self.strategy.recommend(
                    _normal_batch(), self.corridor, replay_start_seconds=starts,
                )
                self.assertEqual(result["status"], "recommended")
                self.assertIsNone(result["before_bandwidth_seconds"])
                for road in result["roads"].values():
                    self.assertIsNone(road["before"]["green_start_seconds"])
                    self.assertEqual(road["before"]["arrival_light"], "unknown")

    def test_missing_b_feedback_skips_even_with_available_candidate(self):
        batch = _missing_b_batch()
        result = self.strategy.recommend(batch, self.corridor)
        self.assertEqual(batch["roads"]["B"]["candidate_status"], "available")
        self.assertEqual(result, {
            "batch_id": "missing_b",
            "corridor_id": "tongzhou-replay",
            "config_version": "corridor-v1",
            "status": "skipped",
            "reason": "feedback_missing",
            "road_id": "B",
            "valid_until_ms": None,
        })

    def test_candidate_expiry_feedback_status_and_expiry_are_distinct(self):
        for status in ("stale", "conflicting", "unknown_stage"):
            with self.subTest(feedback_status=status):
                batch = _normal_batch()
                batch["roads"]["B"]["feedback"]["status"] = status
                result = self.strategy.recommend(batch, self.corridor)
                expected = "feedback_stage_unknown" if status == "unknown_stage" else f"feedback_{status}"
                self.assertEqual((result["reason"], result["road_id"]), (expected, "B"))

        batch = _normal_batch()
        result = self.strategy.recommend(
            batch, self.corridor, evaluated_at_ms=CAPTURED_AT_MS + 28_800,
        )
        self.assertEqual((result["reason"], result["road_id"]), ("feedback_stale", "C"))

        batch["roads"]["B"]["candidate"]["valid_until_s"] = CAPTURED_AT_MS // 1000
        result = self.strategy.recommend(batch, self.corridor)
        self.assertEqual((result["reason"], result["road_id"]), ("candidate_expired", "B"))

        del batch["roads"]["B"]["candidate"]
        result = self.strategy.recommend(batch, self.corridor)
        self.assertEqual((result["reason"], result["road_id"]), ("candidate_missing", "B"))

    def test_latest_feedback_stage_must_belong_to_candidate(self):
        batch = _normal_batch()
        road = batch["roads"]["B"]
        latest = road["feedback"]["history"][-1]
        latest["stage_no"] = "99"
        result = self.strategy.recommend(batch, self.corridor)
        self.assertEqual((result["status"], result["road_id"], result["reason"]),
                         ("skipped", "B", "feedback_stage_mismatch"))
        self.assertNotIn("roads", result)

        # 现场可以处于当前方案的非协调阶段，之前的上报不阻塞本批。
        road["feedback"]["history"][0]["stage_no"] = "99"
        latest["stage_no"] = 6
        self.assertEqual(self.strategy.recommend(batch, self.corridor)["status"], "recommended")

        latest["stage_no"] = "6"
        road["candidate"]["stages"][0]["stage_no"] = "6"
        self.assertEqual(self.strategy.recommend(batch, self.corridor)["status"], "recommended")

    def test_unknown_feedback_stage_and_unmapped_candidate_are_distinct(self):
        batch = _normal_batch()
        road = batch["roads"]["B"]
        latest = road["feedback"]["history"][-1]
        for value in (None, "-1", True, "bad"):
            with self.subTest(stage=value):
                latest["stage_no"] = value
                result = self.strategy.recommend(batch, self.corridor)
                self.assertEqual((result["road_id"], result["reason"]),
                                 ("B", "feedback_stage_unknown"))
        latest["stage_no"] = "1"
        for stage in road["candidate"]["stages"]:
            stage["stage_no"] = None
        result = self.strategy.recommend(batch, self.corridor)
        self.assertEqual((result["road_id"], result["reason"]),
                         ("B", "feedback_stage_mapping_missing"))

    def test_plan_switch_waits_for_feedback_from_new_program(self):
        batch = _normal_batch()
        road = batch["roads"]["B"]
        road["candidate"]["program"] = "3"
        latest = road["feedback"]["history"][-1]
        result = self.strategy.recommend(batch, self.corridor)
        self.assertEqual((result["road_id"], result["reason"]), ("B", "feedback_program_mismatch"))
        latest.pop("program")
        result = self.strategy.recommend(batch, self.corridor)
        self.assertEqual((result["road_id"], result["reason"]), ("B", "feedback_program_missing"))
        latest["program"] = "3"
        self.assertEqual(self.strategy.recommend(batch, self.corridor)["status"], "recommended")

    def test_bandwidth_joins_endpoints_only_for_a_common_cycle(self):
        batch = _normal_batch()
        a, b = self.corridor.roads[:2]
        pair = replace(self.corridor, roads=(replace(a, clearance_seconds=0), b))
        first = batch["roads"]["A"]["candidate"]["stages"]
        first[0].update(green_s=90, max_green_s=90)
        first.pop()
        result = self.strategy.recommend(batch, pair, replay_start_seconds={"A": 0, "B": 20})
        self.assertEqual(result["departure_windows_seconds"], [(0, 25), (85, 90)])
        self.assertEqual(result["bandwidth_seconds"], 30)
        # 协调前 B 周期为 86 秒，不能把 A 周期的首尾当成连续放行。
        self.assertEqual(result["before_bandwidth_seconds"], 25)
        batch["roads"]["B"]["candidate"]["stages"][1]["green_s"] = 48
        result = self.strategy.recommend(batch, pair, replay_start_seconds={"A": 0, "B": 20})
        self.assertEqual(result["before_bandwidth_seconds"], 30)

    def test_corridor_defaults_off_and_enabled_end_is_exclusive(self):
        disabled = GreenWaveCorridor(
            self.corridor.corridor_id, self.corridor.config_version,
            self.corridor.roads, self.corridor.enabled_periods,
        )
        self.assertEqual(self.strategy.recommend(_normal_batch(), disabled)["reason"],
                         "corridor_disabled")
        closed = replace(self.corridor, enabled_periods=((time(15), time(16)),))
        self.assertEqual(self.strategy.recommend(_normal_batch(), closed)["reason"],
                         "outside_enabled_period")

    def test_corridor_rejects_non_boolean_enable_flags_and_empty_active_periods(self):
        for enabled in ("false", "true", 0, 1, None):
            with self.subTest(enabled=enabled), self.assertRaisesRegex(ValueError, "布尔值"):
                replace(self.corridor, enabled=enabled)
        with self.assertRaisesRegex(ValueError, "有效时段"):
            replace(self.corridor, enabled_periods=())
        disabled = replace(self.corridor, enabled=False, enabled_periods=())
        self.assertEqual(self.strategy.recommend(_normal_batch(), disabled)["reason"],
                         "corridor_disabled")

    def test_legacy_entry_points_remain_disabled_and_pass_through(self):
        plans = {"A": {"stages": [35, 40]}}
        original = deepcopy(plans)
        self.assertFalse(self.strategy.should_apply(["A", "B"], {}))
        self.assertEqual(self.strategy.apply(plans), original)
        self.assertEqual(plans, original)

    def test_total_green_limit_caps_common_cycle_and_disjoint_bounds_skip(self):
        batch = _normal_batch()
        batch["roads"]["B"]["candidate"]["max_total_green_s"] = 74
        result = self.strategy.recommend(batch, self.corridor)
        self.assertEqual(result["common_cycle_seconds"], 86)
        self.assertEqual(sum(result["roads"]["B"]["stage_greens_seconds"]), 74)

        for stage in batch["roads"]["C"]["candidate"]["stages"]:
            stage["min_green_s"] = stage["green_s"]
        result = self.strategy.recommend(batch, self.corridor)
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["reason"], "no_common_cycle")

    def test_common_cycle_preserves_minimum_total_green_at_every_road(self):
        batch = _normal_batch()
        batch["roads"]["A"]["candidate"]["stages"][0]["green_s"] = 30
        batch["roads"]["A"]["candidate"]["stages"][1]["green_s"] = 30
        road_b = replace(self.corridor.roads[1], clearance_seconds=25)
        corridor = replace(self.corridor, roads=(self.corridor.roads[0], road_b,
                                                 self.corridor.roads[2]))
        result = self.strategy.recommend(batch, corridor)
        self.assertEqual(result["status"], "recommended")
        self.assertEqual(result["common_cycle_seconds"], 85)
        for road in result["roads"].values():
            self.assertGreaterEqual(sum(road["stage_greens_seconds"]), 60)

        # A 的固定候选周期为 75，B 的最小可用周期为 85，不能缩短 B 的纯绿时。
        for stage in batch["roads"]["A"]["candidate"]["stages"]:
            stage["max_green_s"] = stage["green_s"]
        result = self.strategy.recommend(batch, corridor)
        self.assertEqual((result["status"], result["reason"]), ("skipped", "no_common_cycle"))

    def test_wraparound_preserves_green_for_an_arrival_in_the_next_cycle(self):
        roads = (*self.corridor.roads[:2], replace(self.corridor.roads[2], travel_seconds=94))
        result = self.strategy.recommend(_normal_batch(), replace(self.corridor, roads=roads))
        self.assertEqual(result["roads"]["C"]["green_start_seconds"], 89)
        self.assertEqual(result["roads"]["C"]["green_windows_seconds"], [(0, 24), (89, 90)])
        self.assertEqual(result["roads"]["C"]["arrival_light"], "green")
        self.assertEqual(result["departure_windows_seconds"], [(0, 20)])

    def test_stage_position_and_phase_must_agree(self):
        road_b = replace(self.corridor.roads[1], stage_index=1)
        roads = (self.corridor.roads[0], road_b, self.corridor.roads[2])
        result = self.strategy.recommend(_normal_batch(), replace(self.corridor, roads=roads))
        self.assertEqual((result["reason"], result["road_id"]), ("coordination_stage_unmapped", "B"))
