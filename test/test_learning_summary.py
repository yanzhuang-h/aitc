"""核对只读目录的学习证据，不启动训练或读取现场经验。"""

from unittest import TestCase
from unittest.mock import patch

from core.queries import learning
from tools import check_online_learning as cli


class LearningSummaryTests(TestCase):
    def test_hit_requires_real_demand_and_no_fallback(self):
        item = dict(status="matched_capacity_threshold", requested_flow=3, table_green_time=27)
        decisions = {
            "L": item, "R": dict(item, fallback_source="cold_start"),
            "U": dict(item, status="over_capacity"), "D": dict(item, requested_flow=0),
            "LTL": dict(item, table_green_time=True), "RTL": dict(item, requested_flow=True),
            "other": item,
        }
        self.assertIs(cli.matched_experience_seconds, learning.matched_experience_seconds)
        self.assertEqual(learning.matched_experience_seconds(decisions), {"L": 27})
        self.assertEqual(learning.matched_experience_seconds(None), {})

    def test_legacy_candidates_are_only_read_for_missing_road_reports(self):
        report = dict(target_road_ids=["1", "2", "3"], learning_coverage={
            "1": {"candidate_count": 0}, "2": {"status": "rebuild_required"},
        })
        roads = ["1", "2", "3", "4"]
        rows = learning.daily_roads(report, roads)
        self.assertIsNone(learning.daily_roads({}, ["4"])["4"]["covered"])
        self.assertFalse(rows["4"]["covered"])
        self.assertEqual(rows["1"]["qualified_samples"], 0)
        self.assertTrue(rows["2"]["requires_chronological_rebuild"])
        self.assertIsNone(rows["2"]["qualified_samples"])
        self.assertIsNone(rows["3"]["qualified_samples"])
        candidates = {"directions": {"L": {"24": [1, 2]}, "R": {"30": [3]}}}
        with patch.object(cli, "_read_json", return_value={"roads": dict.fromkeys(roads, candidates)}) as read:
            self.assertEqual(cli._daily_roads(report, roads), rows)
            self.assertEqual(cli._daily_roads(report, ["1", "2", "4"], "stale"),
                             {road: rows[road] for road in ("1", "2", "4")})
            read.assert_not_called()
            result = cli._daily_roads(report, roads, "legacy")
            read.assert_called_once_with("legacy")
        self.assertEqual(result, {**rows, "3": dict(rows["3"], qualified_samples=3)})
