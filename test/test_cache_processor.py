"""运行数据聚合的行为基线测试。"""

import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import Lambdas

from datahub import cache_processor
from datahub.classifier import DataKind
from datahub.memory.short_term import ShortTermMemory
from datahub.runtime_processor import RuntimeDataProcessor


class CacheProcessorTest(unittest.TestCase):
    def test_flow_aggregates_direction_lane_and_timestamp(self):
        flow, flow_map = cache_processor.process_flow_data([
            {"jtll_ddbh": "1", "ycsb_cdbh": "0", "ts": 1_700_000_000_000},
        ], Lambdas)

        self.assertEqual(flow["1300068"], [1, 0, 0, 0])
        record = flow_map["1300068"]["1700000000"]
        self.assertEqual(record["pass"]["L"][0], 1)
        self.assertEqual(record["count"]["L"], 1)

    def test_online_flow_uses_passage_time_in_both_runtime_windows(self):
        now_ms = 1_795_676_190_500
        cache = ShortTermMemory()
        processor = RuntimeDataProcessor(cache, Lambdas)
        # 全部刚到达。20 秒延迟仍在两窗内，两个边界相差 1 毫秒。
        ages_ms = [0, 20_000, 29_999, 30_000, 599_999, 600_000, 690_000, -1]
        detectors = {"1700125": 110029, "2704740": 110132, "2702794": 110248, "1300068": 1}
        with patch("time.time", return_value=now_ms / 1000):
            for detector in detectors.values():
                for age in ages_ms:
                    cache.add(DataKind.FLOW, {
                        "jtll_ddbh": detector, "ycsb_cdbh": 0, "ts": now_ms - age,
                    })
            with self.assertLogs("ProcessCacheData", level="INFO") as logs:
                full, buckets = processor.flow()
            short, _ = processor.flow_duration(30)
            self.assertEqual(len(processor.snapshot()["flow"]), len(ages_ms) * len(detectors))
        summary = json.loads(next(message.split("flow_aggregation ", 1)[1]
                                  for message in logs.output if "flow_aggregation " in message))
        self.assertEqual(summary["window_seconds"], 600)
        self.assertEqual(summary["outside_event_window_by_road"], {"1700125": 3, "2704740": 3, "2702794": 3})
        for road in ("1700125", "2704740", "2702794"):
            with self.subTest(road=road):
                self.assertEqual(sum(full[road]), 5)
                self.assertEqual(sum(short[road]), 3)
                self.assertEqual(sum(sum(b["count"].values()) for b in buckets[road].values()), 5)
        self.assertEqual(sum(full["1300068"]), len(ages_ms))
        self.assertEqual(sum(short["1300068"]), len(ages_ms))

    def test_bad_flow_record_does_not_discard_later_valid_records(self):
        good = {"jtll_ddbh": "1", "ycsb_cdbh": "0", "ts": 1_700_000_000_000}
        for bad in ({}, None, {**good, "ts": "invalid"},
                    {**good, "ycsb_cdbh": "99"}):
            with self.subTest(bad=bad):
                flow, flow_map = cache_processor.process_flow_data([good, bad, good], Lambdas)
                self.assertEqual(flow["1300068"], [2,0,0,0])
                self.assertEqual(flow_map["1300068"]["1700000000"]["pass"]["L"][0], 2)

    def test_negative_lane_is_rejected_instead_of_indexing_from_end(self):
        good = {"jtll_ddbh": "1", "ycsb_cdbh": "0", "ts": 1_700_000_000_000}
        flow, flow_map = cache_processor.process_flow_data([
            {**good, "ycsb_cdbh": "-1"}, good,
        ], Lambdas)
        self.assertEqual(flow["1300068"], [1,0,0,0])
        self.assertEqual(flow_map["1300068"]["1700000000"]["pass"]["L"][-1], 0)

    def test_queue_aggregates_lane_queue_and_vehicle_count(self):
        lengths, queue_map = cache_processor.process_queue_data([
            {
                "jtll_ddbh": "1",
                "start_time": 1_700_000_000_000,
                "car_nums": [{"ycsb_cdbh": "0", "queue": 12, "all": 18}],
            },
        ], Lambdas)

        self.assertEqual(lengths["1300068"]["L"][0], 12)
        record = queue_map["1300068"]["1700000000"]
        self.assertEqual(record["queue"]["L"][0], 12)
        self.assertEqual(record["all"]["L"][0], 18)

    def test_stage_and_extend_data_use_intersection_time_buckets(self):
        stage_map = cache_processor.process_stage_data([
            {"CrossId": "1300068", "time": 1_700_000_000_000, "curStageNo": "3", "curStageLen": "19"},
        ], Lambdas)
        extend_map = cache_processor.process_extend_data([
            (1_700_000_000, {"CrossId": "1300068", "curStageRemainLen": 8}),
        ], Lambdas)

        self.assertEqual(stage_map["1300068"][1_700_000_000]["curStageNo"], 3)
        self.assertEqual(stage_map["1300068"][1_700_000_000]["curStageLen"], 19)
        self.assertEqual(extend_map["1300068"][1_700_000_000][0]["curStageRemainLen"], 8)

    def test_bad_stage_record_preserves_prior_and_later_intersections(self):
        template = SimpleNamespace(
            map_lambda={"A": {}, "B": {}}, aibi_to_xinkongji={"alias": "B"},
            stage_map_lambda={"curStageNo": 0, "curStageLen": 0},
        )
        good = {"CrossId": "A", "time": 1_700_000_000_000,
                "curStageNo": "3", "curStageLen": "19"}
        later = {**good, "CrossId": "alias", "time": 1_700_000_001_000}
        for bad in (None, {}, {**good, "curStageLen": ""},
                    {**good, "curStageNo": None}, {**good, "time": float("inf")},
                    {**good, "CrossId": []}):
            with self.subTest(bad=bad):
                stage_map = cache_processor.process_stage_data([good, bad, later], template)
                self.assertEqual(stage_map["A"][1_700_000_000]["curStageLen"], 19)
                self.assertEqual(stage_map["B"][1_700_000_001]["curStageNo"], 3)
                self.assertEqual(sum(map(len, stage_map.values())), 2)

    def test_missing_stage_identity_is_malformed_instead_of_unregistered(self):
        with self.assertLogs("ProcessCacheData", level="WARNING") as logs:
            stages = cache_processor.process_stage_data([
                {"time": 1_700_000_000_000, "curStageNo": 3, "curStageLen": 19},
                {"CrossId": "unknown", "time": 1_700_000_000_000,
                 "curStageNo": 3, "curStageLen": 19},
            ], Lambdas)
        summary = json.loads(logs.records[0].getMessage().split("stage_aggregation ", 1)[1])
        self.assertEqual(summary["counts"], {
            "input_records": 2, "malformed_record": 1, "unregistered_intersection": 1,
        })
        self.assertEqual(stages, Lambdas.map_lambda)

    def test_stage_rejections_are_summarized_once_without_overwriting_valid_bucket(self):
        good = {"CrossId": "1300068", "time": 1_700_000_000_000,
                "curStageNo": "3", "curStageLen": "19"}
        bad = {**good, "curStageLen": ""}
        with self.assertLogs("ProcessCacheData", level="WARNING") as logs:
            stages = cache_processor.process_stage_data([good, bad, bad], Lambdas)
        self.assertEqual(len(logs.records), 1)
        summary = json.loads(logs.records[0].getMessage().split("stage_aggregation ", 1)[1])
        self.assertEqual(summary["counts"], {"input_records": 3, "accepted": 1, "malformed_record": 2})
        self.assertEqual(summary["malformed_by_road"], {"1300068": 2})
        self.assertEqual(stages["1300068"][1_700_000_000]["curStageLen"], 19)

    def test_online_data_uses_registered_rid(self):
        rid = next(iter(Lambdas.online_data_map_lambda))
        online_map = cache_processor.process_online_data([
            (1_700_000_000, {"rid": rid, "online": 1}),
        ], Lambdas)

        self.assertEqual(online_map[rid][1_700_000_000][0]["online"], 1)

    def test_radar_and_boyan_data_use_registered_devices(self):
        radar_device, (radar_intersection, _direction) = next(iter(Lambdas.device_to_location.items()))
        radar_map = cache_processor.process_radar_data([
            (1_700_000_000, {"deviceNo": radar_device, "speed": 32}),
        ], Lambdas)
        boyan_map = cache_processor.process_boyan_data([
            (1_700_000_000, {"deviceId": "000000000001", "value": 4}),
        ], Lambdas)

        self.assertEqual(radar_map[radar_intersection][1_700_000_000][0]["speed"], 32)
        self.assertEqual(boyan_map["1300644"]["U"][1_700_000_000][0]["value"], 4)


if __name__ == "__main__":
    unittest.main()
