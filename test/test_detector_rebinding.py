"""检测器配置热切换走实际装配、过车窗口、签发检查和报文格式化。"""
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

import Lambdas
import Queue_predict
from agents.experts.video import VideoExpert
from app import paths
from datahub.cache_processor import aggregate_flow, aggregate_queue
from datahub.classifier import DataKind
from lib import cross_info_functions
from lib._local_json_store import write_json_object
from lib.data_ANS.flow_time_allocator import aggregate_10min_flow, allocate_green_times
from lib.platform_timetable import compile_timetable
from lib.road_groups import TONGZHOU
from phase_check import PeriodDispatchGuard
from test.fixtures.v2_acceptance import acceptance_application
from test.fixtures.v2_baseline_controller import FIXED_TIME, isolated_runtime

ROAD = "1700344"
NEIGHBOR = "1700125"


def passage(detector):
    return {"jtll_ddbh": detector, "ycsb_cdbh": 1,
            "ts": (FIXED_TIME - 1) * 1000, "ycsb_xsfx": "1B"}


class DetectorRebindingTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cross = root / "cross.json"
        self.data = json.loads((paths.PROJECT_ROOT / "lib/cross_info.json").read_bytes())
        write_json_object(self.cross, self.data)
        self.enterContext(patch("runtime.decision_pipeline.CROSS_INFO_PATH", self.cross))
        self.enterContext(patch("phase_check.CROSS_INFO_PATH", self.cross))
        self.enterContext(patch.object(cross_info_functions, "CROSS_INFO_PATH", self.cross))
        snapshot = root / "controller_timetable.json"
        self.enterContext(patch.object(paths, "CONTROLLER_TIMETABLE_PATH", snapshot))
        write_json_object(snapshot, compile_timetable(
            {ROAD: {"3": [{"seqNo": "1", "stageNo": "5", "stageTime": "50"},
                           {"seqNo": "2", "stageNo": "8", "stageTime": "35"}]}},
            {ROAD: {"1": {"00:00": "3_31"}}},
        ))
        # 这里要测后续动态登记的路口，不能套用 9 月回放的路口范围。
        self.enterContext(patch.object(Lambdas, "platform_added_roads", ()))
        self.enterContext(isolated_runtime())
        self.app, _ = self.enterContext(acceptance_application())
        self.pipeline = self.app.decision_pipeline
        self.ingest = self.app.tcp_server.ingestor.ingest_tcp_item
        self.hub = self.app.datahub

    def status(self):
        return self.app.http_server._health_payload()["data_quality"]["platform_detectors"]

    def batch(self):
        rows = self.pipeline.run_once()
        frame = next(p for p in rows if p["additional"]["tlLogic"]["id"] == ROAD)
        mode = self.pipeline.last_coordinate_set[ROAD]["flow_dispatch"]["mode"]
        return frame, mode

    def test_registered_tongzhou_lane_numbers_survive_flow_and_queue_aggregation(self):
        # 用配置生成探针，检验数组边界和实际路由。此测试不证明摄像头在线。
        pairs = [(road, direction, detector, int(lane))
                 for road in sorted(TONGZHOU)
                 for detector, direction in self.data[road]["jtll_ddbh"].items()
                 for lane in self.data[road]["LaneNo"].get(direction, {})]
        self.assertTrue(pairs)
        flows = [dict(passage(camera), ycsb_cdbh=lane) for _, _, camera, lane in pairs]
        queues = [{"jtll_ddbh": camera, "start_time": FIXED_TIME * 1000,
                   "car_nums": [{"ycsb_cdbh": lane, "queue": 8, "all": 4}]}
                  for _, _, camera, lane in pairs]
        _, flow_map, counts = aggregate_flow(flows, self.hub.lambdas)
        _, queue_map, invalid = aggregate_queue(queues, self.hub.lambdas)
        self.assertEqual(counts["accepted"], len(pairs))
        self.assertFalse(invalid)
        for road, direction, camera, lane in pairs:
            with self.subTest(road=road, camera=camera, lane=lane):
                self.assertGreater(flow_map[road][str(int(FIXED_TIME)-1)]["pass"][direction][lane], 0)
                lane_reports = queue_map[road][str(int(FIXED_TIME))]["lane_reports"][direction]
                self.assertEqual(lane_reports[str(lane)][:2], (8, 8))

    def test_high_lane_reaches_both_windows_and_expires_on_layout_change(self):
        self.data[ROAD]["LaneNo"]["U"] = {"5": "1B", "7": "1A", "8": "1C"}
        write_json_object(self.cross, self.data)
        self.pipeline._current_cross_info()
        for lane in (7, "8"):
            self.ingest(dict(passage("110310"), ycsb_cdbh=lane))
        self.ingest(passage("110309"))
        self.batch()
        state = self.pipeline.last_coordinate_set[ROAD]
        self.assertEqual(state["movement_last_passage"]["UTL"], FIXED_TIME - 1)
        self.assertNotIn("U", state["movement_last_passage"])  # 右转不能当成直行
        expert = VideoExpert(self.hub).extract(ROAD).observation
        self.assertEqual(expert.traffic_vector, [1, 0, 2, 0])
        self.assertEqual(expert.traffic_vector_duration2, expert.traffic_vector)
        self.assertEqual(aggregate_10min_flow(expert.flow_map)[0]["U"], [0]*7 + [1, 1, 0])
        result = allocate_green_times(
            ROAD, expert.flow_map, {ROAD: {"UTL": {"35": [0]*7 + [3]}}}, self.data,
            active_directions={"UTL"},
        )
        decision = result["decisions"]["UTL"]
        self.assertEqual(decision["requested_flow"], 1)
        self.assertEqual(decision["selected_green_time"], 35)
        self.assertEqual(decision["status"], "matched_capacity_threshold")
        del self.data[ROAD]["LaneNo"]["U"]["7"]
        write_json_object(self.cross, self.data)
        self.pipeline._current_cross_info()
        self.ingest(dict(passage("110310"), ycsb_cdbh=7))
        self.batch()
        self.assertNotIn("UTL", self.pipeline.last_coordinate_set[ROAD]["flow_observed_until"])
        self.assertIn("flow.ycsb_cdbh", VideoExpert(self.hub).extract(ROAD).missing_fields)

    def test_high_queue_lane_retains_reports_and_seven_slot_prediction_input(self):
        self.data[ROAD]["LaneNo"]["U"] = {"1": "1B", "7": "1A"}
        write_json_object(self.cross, self.data)
        self.pipeline._current_cross_info()

        def queue(lane, length):
            self.ingest({"jtll_ddbh": "110310", "start_time": FIXED_TIME * 1000, "car_nums": [
                {"ycsb_cdbh": lane, "queue": length, "all": 20, "downstream_blocked": False},
            ]})

        queue(1, 5)
        queue("7", 16)
        queue(7, 12)
        state = VideoExpert(self.hub).extract(ROAD).observation
        self.assertEqual(state.queue_vector["U"][7], 16)
        bucket, = state.queue_map.values()
        self.assertEqual(bucket["lane_reports"]["U"]["7"], (12, 16, False, True))
        self.assertEqual(bucket["all"]["U"][7], 20)
        record = Queue_predict.queue_pre_json_gen({ROAD: state.queue_vector}, FIXED_TIME * 1000)
        self.assertEqual(record["queue_data"][ROAD]["U"], [0, 5, 0, 0, 0, 0, 0])
        self.assertEqual(state.queue_vector["U"][7], 16)
        queue(8, 17)
        self.assertIn("queue.car_nums.ycsb_cdbh", VideoExpert(self.hub).extract(ROAD).missing_fields)
        self.assertEqual(self.pipeline.data_processor.queue()[0][ROAD]["U"][8], 0)

        del self.data[ROAD]["LaneNo"]["U"]["7"]
        write_json_object(self.cross, self.data)
        self.pipeline._current_cross_info()
        self.assertEqual(self.hub.cache.recent_data(DataKind.QUEUE), [])

    def test_bad_queue_row_cannot_prove_clearance_or_hide_a_good_neighbor(self):
        self.data[ROAD]["LaneNo"]["U"] = {"1": "1B", "7": "1A"}
        write_json_object(self.cross, self.data)
        self.pipeline._current_cross_info()
        for field in ("all", "queue"):
            for bad in ("bad", False, -1, float("nan"), float("inf")):
                with self.subTest(field=field, bad=bad):
                    first = {"ycsb_cdbh": 7, "all": 2, "queue": 1, "downstream_blocked": False}
                    first[field] = bad
                    msg = {"jtll_ddbh": "110310", "start_time": FIXED_TIME * 1000,
                           "car_nums": [first, {"ycsb_cdbh": 1, "queue": 6, "all": 2}]}
                    _, records, issues = aggregate_queue([msg], self.hub.lambdas)
                    self.assertEqual(issues, {ROAD: {f"queue.car_nums.{field}"}})
                    bucket, = records[ROAD].values()
                    self.assertEqual(bucket["lane_reports"]["U"], {"1": (6, 6, False, False)})

    def test_bad_queue_value_cannot_look_like_an_empty_lane_in_video(self):
        bad = {"jtll_ddbh": "110310", "start_time": FIXED_TIME * 1000, "car_nums": [
            {"ycsb_cdbh": 1, "queue": -1, "all": 2},
            {"ycsb_cdbh": 2, "queue": 0, "all": -1},
            {"ycsb_cdbh": 3, "queue": 6, "all": 2},
        ]}
        good = {"jtll_ddbh": "110030", "start_time": FIXED_TIME * 1000,
                "car_nums": [{"ycsb_cdbh": 1, "queue": 0, "all": 0}]}
        _, _, issues = aggregate_queue([bad, good], self.hub.lambdas)
        self.assertEqual(issues, {ROAD: {"queue.car_nums.queue", "queue.car_nums.all"}})
        self.ingest(bad)
        self.ingest(good)
        expert = VideoExpert(self.hub)
        state = expert.extract(ROAD)
        self.assertTrue(issues[ROAD].issubset(state.missing_fields))
        self.assertFalse(state.observation.queue_map)
        self.assertFalse(state.observation.queue_vector)
        neighbor = expert.extract(NEIGHBOR)
        self.assertEqual(neighbor.observation.queue_vector["L"][1], 0)
        self.assertNotIn("queue_map", neighbor.missing_fields)

    def test_video_snapshot_keeps_layout_while_refresh_invalidates_future_queries(self):
        self.data[ROAD]["LaneNo"]["U"] = {"7": "1A"}
        write_json_object(self.cross, self.data)
        self.pipeline._current_cross_info()
        self.ingest(dict(passage("110310"), ycsb_cdbh=7))
        self.ingest({"jtll_ddbh": "110310", "start_time": FIXED_TIME * 1000,
                     "car_nums": [{"ycsb_cdbh": 7, "queue": 12, "all": 3}]})
        expert = VideoExpert(self.hub)
        started, release = Event(), Event()

        def wait_for_refresh(*args, **kwargs):
            started.set()
            self.assertTrue(release.wait(5))
            return aggregate_flow(*args, **kwargs)

        with (
            patch("agents.experts.video.cache_processor.aggregate_flow", side_effect=wait_for_refresh),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            future = executor.submit(expert.extract, ROAD)
            try:
                self.assertTrue(started.wait(5))
                self.data[ROAD]["jtll_ddbh"] = {"990310": "U", "110309": "L"}
                self.data[ROAD]["LaneNo"]["U"] = {"1": "1B"}
                write_json_object(self.cross, self.data)
                executor.submit(self.pipeline._current_cross_info).result(timeout=4)
            finally:
                release.set()
            observation = future.result(timeout=5).observation
        self.assertEqual(observation.traffic_vector, [0, 0, 1, 0])
        self.assertEqual(observation.queue_vector["U"][7], 12)
        refreshed = expert.extract(ROAD).observation
        self.assertFalse(refreshed.flow_map)
        self.assertFalse(refreshed.queue_map)

    def test_last_registered_lane_and_unverified_lane_use_the_same_input_bounds(self):
        self.data[ROAD]["LaneNo"]["U"] = {"7": "3B", "9": "1B"}
        write_json_object(self.cross, self.data)
        self.pipeline._current_cross_info()
        lanes = ("7", 8, "9", 10)
        rows = [dict(passage("110310"), ycsb_cdbh=lane) for lane in lanes]
        queue = {"jtll_ddbh": "110310", "start_time": FIXED_TIME * 1000,
                 "car_nums": [{"ycsb_cdbh": lane, "queue": 8, "all": 3} for lane in lanes]}
        _, flows, counts = aggregate_flow(rows, self.hub.lambdas)
        maxima, queues, invalid = aggregate_queue([queue], self.hub.lambdas)
        self.assertEqual((counts["accepted"], counts["invalid_lane"]), (1, 3))
        self.assertTrue(invalid)
        flow_bucket, = flows[ROAD].values()
        queue_bucket, = queues[ROAD].values()
        self.assertEqual(flow_bucket["pass"]["U"], [0] * 9 + [1])
        self.assertEqual(maxima[ROAD]["U"], [0] * 9 + [8])
        self.assertEqual(set(queue_bucket["lane_reports"]["U"]), {"9"})

    def test_extra_lane_requires_matching_approach_and_valid_config(self):
        self.data[ROAD]["LaneNo"]["U"] = {"1": "1B", "7": "1A", "8": "3B", "10": "1B"}
        write_json_object(self.cross, self.data)
        self.pipeline._current_cross_info()
        layout = self.hub.lambdas
        legacy = next(key for key, (rid, _) in layout.location_to_intersection_lambda.items()
                      if str(rid).startswith("13") and rid in layout.map_lambda)
        rows = [dict(passage(detector), ycsb_cdbh=lane) for detector, lane in (
            ("110310", 1), ("110310", 7), ("110310", 7), ("110310", 8), ("110310", 9),
            ("110310", 10), ("110309", 7), (legacy, 7), ("110310", False), ("110310", "abc")
        )]
        evidence = {}
        vectors, buckets, counts = aggregate_flow(rows, layout, evidence=evidence)
        self.assertEqual((counts["accepted"], counts["invalid_lane"]), (3, 7))
        self.assertEqual(evidence["roads"][ROAD]["accepted"], 3)
        self.assertEqual(vectors[ROAD], [0, 0, 3, 0])
        self.assertEqual(aggregate_10min_flow(buckets[ROAD])[0]["U"], [0, 1, 0, 0, 0, 0, 0, 2, 0, 0])
        self.assertEqual(len(Lambdas.flow_map_single_intersection_lambda["pass"]["U"]), 7)

    def test_active_detector_swap_quarantines_old_inputs_and_keeps_neighbor(self):
        warehouse = self.pipeline.result_warehouse
        guard = PeriodDispatchGuard(warehouse.flow_permission)
        before = self.status()
        for detector in ("110310", "110309", "110030"):
            self.ingest(passage(detector))
        self.ingest({"jtll_ddbh": "110310", "start_time": FIXED_TIME * 1000, "car_nums": []})
        self.ingest({"jtll_ddbh": "110310", "distance": 5, "ts": FIXED_TIME * 1000})
        old, mode = self.batch()
        self.assertEqual(mode, "observed_flow")
        _, batch_id = warehouse.snapshot_with_batch()
        self.assertTrue(guard.allows(old, batch_id))

        self.data[ROAD]["jtll_ddbh"] = {"990310": "U", "110309": "L"}
        write_json_object(self.cross, self.data)
        self.assertFalse(guard.allows(old, batch_id))
        # 在批次切换前到达的未知号不能追溯归到新方向。
        self.ingest(passage("990310"))
        _, mode = self.batch()
        self.assertEqual(mode, "reference")
        self.assertNotEqual(before["active_layout_sha256"], self.status()["active_layout_sha256"])
        self.assertEqual(self.hub.cache.size(DataKind.QUEUE), 0)
        self.assertEqual(self.hub.overflow_warning_map[ROAD], {})
        self.assertEqual(len(self.hub.query(ROAD, kind=DataKind.FLOW).events), 0)
        self.assertEqual(len(self.hub.query(NEIGHBOR, kind=DataKind.FLOW).events), 1)
        self.assertEqual(self.pipeline.data_processor.flow()[0][NEIGHBOR], [1, 0, 0, 0])

        for detector in ("110310", "990310", "110309"):
            self.ingest(passage(detector))
        new, mode = self.batch()
        self.assertEqual(mode, "observed_flow")
        self.assertEqual(self.pipeline.data_processor.flow()[0][ROAD], [1, 0, 1, 0])
        self.assertEqual({p["id"]: p["flow"] for p in new["traffic_vector"]}, {990310: 1, 110309: 1})
        self.assertEqual(len(self.hub.query(ROAD, kind=DataKind.FLOW).events), 2)
        self.assertTrue(guard.allows(new, warehouse.snapshot_with_batch()[1]))
        self.assertNotIn(990310, Lambdas.location_to_intersection_lambda)

    def test_conflict_registration_and_read_error_do_not_grant_routes(self):
        original = self.status()
        self.data[ROAD]["jtll_ddbh"] = {"110030": "U"}
        self.data["9999999"] = self.data[ROAD]
        write_json_object(self.cross, self.data)
        active = self.pipeline._current_cross_info()
        self.assertNotIn(NEIGHBOR, active)
        self.assertNotIn(ROAD, active)
        self.assertNotIn(110030, self.hub.lambdas.location_to_intersection_lambda)
        self.assertEqual(self.status()["issues"][ROAD], "detector_conflict")
        self.assertIn("9999999", self.status()["unregistered_roads"])
        self.assertNotIn("9999999", self.hub.lambdas.intersection_list)
        self.assertTrue(self.status()["registration_requires_restart"])

        self.cross.write_text("{", encoding="utf-8")
        self.assertEqual(self.pipeline._current_cross_info(), {})
        self.assertEqual(self.status()["status"], "read_error")
        self.assertNotIn(110309, self.hub.lambdas.location_to_intersection_lambda)
        self.assertTrue(self.hub.lambdas.location_to_intersection_lambda)  # 旧区静态映射仍在
        write_json_object(self.cross, json.loads((paths.PROJECT_ROOT / "lib/cross_info.json").read_bytes()))
        self.pipeline._current_cross_info()
        self.assertEqual(self.status(), original)

    def test_inflight_message_cannot_follow_moved_detector_or_return_to_old_revision(self):
        receiver = self.app.tcp_server.ingestor.receiver
        started, release = Event(), Event()
        repository = Mock()

        def persist(*args, **kwargs):
            started.set()
            release.wait(5)

        repository.store_runtime_data.side_effect = persist
        old, new = self.data[ROAD]["jtll_ddbh"], self.data[NEIGHBOR]["jtll_ddbh"]

        def switch(a, b):
            self.data[ROAD]["jtll_ddbh"], self.data[NEIGHBOR]["jtll_ddbh"] = a, b
            write_json_object(self.cross, self.data)
            self.pipeline._current_cross_info()

        with patch.object(receiver, "repository", repository), ThreadPoolExecutor(1) as executor:
            for back_before_write in (False, True):
                started.clear()
                release.clear()
                future = executor.submit(self.ingest, passage("110310"))
                try:
                    self.assertTrue(started.wait(5))
                    self.assertEqual(repository.store_runtime_data.call_args.kwargs["intersection_id"], ROAD)
                    switch(new, old)
                    self.assertEqual(self.hub.lambdas.location_to_intersection_lambda[110310][0], NEIGHBOR)
                    if back_before_write:
                        switch(old, new)
                    self.assertFalse(future.done(), "落盘阻塞不应阻止切换")
                finally:
                    release.set()
                future.result(timeout=5)
                self.assertEqual(self.hub.cache.size(DataKind.FLOW), 0)
                for road in (ROAD, NEIGHBOR):
                    self.assertFalse(self.hub.query(road, kind=DataKind.FLOW).events)
                switch(old, new)
        self.ingest(passage("110310"))
        self.assertEqual(len(self.hub.query(ROAD, kind=DataKind.FLOW).events), 1)

    def test_neighbor_claim_voids_old_permission_even_when_local_config_unchanged(self):
        warehouse = self.pipeline.result_warehouse
        guard = PeriodDispatchGuard(warehouse.flow_permission)
        for detector in ("110310", "110309"):
            self.ingest(passage(detector))
        frame, mode = self.batch()
        self.assertEqual(mode, "observed_flow")
        _, batch = warehouse.snapshot_with_batch()
        self.assertTrue(guard.allows(frame, batch))
        original = self.data[NEIGHBOR]["jtll_ddbh"]
        self.data[NEIGHBOR]["jtll_ddbh"] = {"110310": "L"}
        write_json_object(self.cross, self.data)
        # 还没切换批次，发送前就须识别冲突。
        self.assertFalse(guard.allows(frame, batch))
        self.pipeline._current_cross_info()
        self.data[NEIGHBOR]["jtll_ddbh"] = original
        write_json_object(self.cross, self.data)
        self.pipeline._current_cross_info()
        self.assertIsNone(warehouse.flow_permission(ROAD, batch))
        self.assertFalse(PeriodDispatchGuard(warehouse.flow_permission).allows(frame, batch))

    def test_foreign_cross_id_cannot_keep_invalidated_events_and_new_overflow_is_recorded(self):
        for payload in (passage("110310"), {"jtll_ddbh": "110310", "start_time": FIXED_TIME * 1000,
                                           "car_nums": []}):
            self.ingest({**payload, "Cross_id": NEIGHBOR})
        self.ingest(passage("110030"))
        self.assertEqual(len(self.hub.query(NEIGHBOR, kind=DataKind.FLOW).events), 2)
        self.assertEqual(len(self.hub.query(NEIGHBOR, kind=DataKind.QUEUE).events), 1)
        self.data[ROAD]["jtll_ddbh"] = {"990310": "U", "110309": "L"}
        write_json_object(self.cross, self.data)
        self.pipeline._current_cross_info()
        events = self.hub.query(NEIGHBOR, kind=DataKind.FLOW).events
        self.assertEqual([e.payload["jtll_ddbh"] for e in events], ["110030"])
        self.assertFalse(self.hub.query(NEIGHBOR, kind=DataKind.QUEUE).events)
        self.assertEqual(self.hub.overflow_warning_map[ROAD], {})
        alert = {"jtll_ddbh": "990310", "distance": 17, "ts": FIXED_TIME * 1000}
        self.ingest(alert)
        self.assertEqual(self.hub.overflow_warning_map[ROAD], {"U": alert})
        self.assertEqual(len(self.hub.query(ROAD, kind=DataKind.OVERFLOW_WARNING).events), 1)

    def test_bad_first_layout_drops_preexisting_coordinate_state(self):
        del self.data[ROAD]["jtll_ddbh"]
        write_json_object(self.cross, self.data)
        seed = {"flow_dispatch": {"mode": "observed_flow"}}
        with patch.dict(Lambdas.map_lambda, {ROAD: seed}), acceptance_application() as (app, _):
            self.assertEqual(app.datahub.detector_status["issues"][ROAD], "invalid_cross_info")
            self.assertEqual(app.decision_pipeline.last_coordinate_set[ROAD], {})

    def test_pending_publication_cannot_restore_permission_after_rebind(self):
        warehouse = self.pipeline.result_warehouse
        ready, release, switching = Event(), Event(), Event()
        original = warehouse.replace

        def publish(*args, **kwargs):
            ready.set()
            if not release.wait(5):
                raise TimeoutError("publish was never released")
            original(*args, **kwargs)

        def refresh():
            switching.set()
            self.pipeline._current_cross_info()

        for detector in ("110310", "110309"):
            self.ingest(passage(detector))
        with patch.object(warehouse, "replace", side_effect=publish), ThreadPoolExecutor(2) as executor:
            batch = executor.submit(self.pipeline.run_once)
            try:
                self.assertTrue(ready.wait(10))
                old = self.data[ROAD]["jtll_ddbh"]
                self.data[ROAD]["jtll_ddbh"] = {"990310": "U", "110309": "L"}
                write_json_object(self.cross, self.data)
                switch = executor.submit(refresh)
                self.assertTrue(switching.wait(5))
                with self.assertRaises(TimeoutError):
                    switch.result(timeout=0.15)
            finally:
                release.set()
            frames = batch.result(timeout=5)
            switch.result(timeout=5)
        frame = next(p for p in frames if p["additional"]["tlLogic"]["id"] == ROAD)
        _, batch_id = warehouse.snapshot_with_batch()
        self.assertIsNone(warehouse.flow_permission(ROAD, batch_id))
        self.data[ROAD]["jtll_ddbh"] = old
        write_json_object(self.cross, self.data)
        self.pipeline._current_cross_info()
        self.assertFalse(PeriodDispatchGuard(warehouse.flow_permission).allows(frame, batch_id))
