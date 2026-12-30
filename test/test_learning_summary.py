"""核对只读目录的学习证据，不启动训练或读取现场经验。"""

from datetime import date
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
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
        directions = ("L", "R", "U", "D", "LTL", "RTL", "UTL", "DTL")
        self.assertEqual(learning.matched_experience_seconds(dict.fromkeys(directions, item)),
                         dict.fromkeys(directions, 27))
        for field in ("requested_flow", "table_green_time"):
            for value in (0, -1, True, 1.5, "3", None):
                self.assertEqual(learning.matched_experience_seconds({"L": {**item, field: value}}), {})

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

    def test_copied_day_does_not_read_source_and_distinguishes_absent_from_zero(self):
        day = date(2026, 11, 25)
        roads = ["1700035", "1700344", "1700125", "1700452"]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "original.json"
            source.write_text("not readable as JSON", encoding="utf-8")
            report = dict(pool_collection_road_ids=roads[:3], target_road_ids=roads,
                          learning_coverage={roads[0]: {"candidate_count": 0}, roads[1]: {}},
                          artifacts={"candidates": str(source)})
            (root / f"{day}.json").write_text(json.dumps(report), encoding="utf-8")
            files = {kind: root / kind for kind in ("flow", "extend")}
            runtime = SimpleNamespace(_run_paths=lambda *a, **kw: files.copy(), _source_pair_status=lambda *a: None)
            candidate = root / "experience_pool" / "daily" / str(day) / "near_capacity_candidates.json"
            candidate.parent.mkdir(parents=True)

            def counts():
                rows = cli._daily_evidence(day, roads, runtime, root, copied=True)["roads"]
                return [rows[key]["qualified_samples"] for key in roads]

            self.assertEqual(counts(), [0, None, None, None])
            for content in ({}, {"roads": None}):
                candidate.write_text(json.dumps(content), encoding="utf-8")
                self.assertEqual(counts(), [0, None, None, None])
            candidate.write_text('{"roads": {}}', encoding="utf-8")
            self.assertEqual(counts(), [0, None, 0, None])
            stale = dict.fromkeys(roads, {"directions": {"U": {"31": [1, 2]}}})
            candidate.write_text(json.dumps({"roads": stale}), encoding="utf-8")
            self.assertEqual(counts(), [0, None, 2, None])
            # 传给运行时的记录不补读候选文件，采集范围为空也不能退到目标名单。
            self.assertIsNone(learning.daily_roads(report, roads)[roads[2]]["qualified_samples"])
            report["pool_collection_road_ids"] = []
            self.assertFalse(learning.daily_roads(report, roads)[roads[2]]["covered"])
