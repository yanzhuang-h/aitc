"""日更精度试验使用构造数据，不能写回经验版本。"""

from copy import deepcopy
from datetime import date, datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from lib.data_ANS.experience_pool import blend_eligible_lane_updates
from lib.data_ANS.experience_precision import compare_precision, update_estimate
from lib.data_ANS.experience_release import _canonical_hash
from lib.data_ANS.flow_time_allocator import allocate_green_times
from tools.compare_experience_precision import _releases


def table(value):
    return {"100": {"U": {"30": [0, 0, value] + [0] * 7}}}


def sample(day, value):
    return {
        "date": f"2026-12-{day:02d}",
        "window_start": int(datetime(2026, 12, day, tzinfo=timezone.utc).timestamp()),
        "flow": value,
    }


def fixture():
    records = [sample(day, 32) for day in (1, 2)]
    records.extend([sample(3, 99), sample(4, 33)])
    pool = {
        "roads": {"100": {"U": {"30": {"2": records}}}},
        "state": {"daily_runs": {}},
    }
    releases = []
    for day in (1, 2):
        source_date = sample(day, 0)["date"]
        pool["state"]["daily_runs"][source_date] = {
            "blend": {"old_weight": 0.8, "new_weight": 0.2},
            "compression": {
                "selection_method": "densest_cluster_median",
                "minimum_sample_count": 1,
                "cluster_fraction": 0.5,
                "lane_cells": {"100/U/30/2": {"sample_count": day, "selected_value": 32}},
            },
        }
        stamp = datetime(2026, 12, day + 1, 4, tzinfo=timezone.utc)
        releases.append((source_date, stamp, table(30), table(30)))
    return pool, releases


class PrecisionTrialTests(unittest.TestCase):
    def test_small_consistent_signal_survives_in_both_directions(self):
        for target, expected in [(32, 31), (28, 29)]:
            published = table(30)
            estimate = 30
            for _ in range(2):
                published, _ = blend_eligible_lane_updates(
                    published, table(target), {"100": {"U": {"30": [2]}}},
                )
                estimate = update_estimate(estimate, target)
            self.assertEqual(published, table(30))
            self.assertEqual(int(estimate + 0.5), expected)
            self.assertEqual(update_estimate(estimate, None), estimate)
        self.assertEqual(update_estimate(None, 0), 0)

    def test_fractional_state_can_change_threshold_in_existing_allocator(self):
        # 观察流量 25，31 × 0.8 不足 25。连续四次平滑后，取整为 32 × 0.8 可满足。
        config = {"100": {"LaneNo": {"U": {"2": "1B"}}}}
        estimate = 31
        for _ in range(4):
            estimate = update_estimate(estimate, 32)
        selected = []
        for capacity in (31, int(estimate + 0.5)):
            experience = table(capacity)
            experience["100"]["U"]["50"] = [0, 0, 50] + [0] * 7
            result = allocate_green_times("100", {"U": [0, 0, 25]}, experience, config)
            selected.append(result["times"]["U"])
        self.assertEqual(selected, [50, 30])

    def test_freeze_before_scoring_keeps_release_day_out(self):
        pool, releases = fixture()
        original = deepcopy((pool, releases))
        result = compare_precision(pool, releases, date(2026, 12, 4))
        self.assertEqual(result["evaluation_start"], "2026-12-04")
        self.assertEqual(result["rounded_to_previous"], 2)
        self.assertEqual(result["all_pairs"]["samples"], 1)
        self.assertEqual(result["holdout_samples"], 1)
        self.assertEqual(result["all_pairs"]["published_mae"], 3)
        self.assertEqual(result["all_pairs"]["candidate_mae"], 2)
        self.assertEqual((pool, releases), original)
        with self.assertRaises(ValueError):
            compare_precision(pool, releases, date(2026, 12, 3))

    def test_unsupported_points_and_unmatched_roads_do_not_count_as_success(self):
        pool, releases = fixture()
        for daily in pool["state"]["daily_runs"].values():
            daily["compression"]["lane_cells"]["100/U/30/2"]["selected_value"] = None
        result = compare_precision(pool, releases, date(2026, 12, 4), ["100", "200"])
        self.assertEqual(result["unpaired_requested_roads"], ["100", "200"])
        self.assertIsNone(result["all_pairs"]["candidate_mae"])
        self.assertEqual(result["changed_cells"], 0)
        self.assertEqual(result["holdout_samples"], 1)

    def test_drifted_training_data_or_published_baseline_fails(self):
        pool, releases = fixture()
        releases[-1][-1]["100"]["U"]["30"][2] = 32
        with self.assertRaisesRegex(ValueError, "基线"):
            compare_precision(pool, releases, date(2026, 12, 4))
        pool, releases = fixture()
        pool["roads"]["100"]["U"]["30"]["2"][0]["flow"] = 29
        with self.assertRaisesRegex(ValueError, "复现"):
            compare_precision(pool, releases, date(2026, 12, 4))

    def test_corrupt_version_and_broken_chain_rejected(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            versions = root / "experience_versions"
            runs = root / "experience_pool" / "runs"
            versions.mkdir()
            runs.mkdir(parents=True)
            for day in (1, 2):
                rid = f"experience_2026120{day+1}T040000Z_aaaaaaaaaaaa"
                current = table(day)
                previous = table(0)
                stamp = sample(day, 0)["date"]
                record = {"source_date": stamp, "release": {
                    "activated": True, "source_metadata": {"source_date": stamp}, "release_id": rid,
                    "created_at_utc": f"2026-12-0{day+1}T04:00:00+00:00",
                    "active_sha256": _canonical_hash(current),
                    "previous_sha256": _canonical_hash(previous),
                }}
                (runs / f"{stamp}.json").write_text(json.dumps(record))
                (versions / f"{rid}_previous.json").write_text(json.dumps(previous))
                (versions / f"{rid}.json").write_text(json.dumps(current))
            first, second = date(2026, 12, 1), date(2026, 12, 2)
            self.assertEqual(len(list(_releases(root, first, first))), 1)
            with self.assertRaisesRegex(ValueError, "不连续"):
                list(_releases(root, first, second))
            (versions / f"{rid}.json").write_text("{}")
            with self.assertRaisesRegex(ValueError, "版本校验"):
                list(_releases(root, second, second))
