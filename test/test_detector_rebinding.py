"""检测器配置热切换走实际装配、过车窗口、签发检查和报文格式化。"""
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

import Lambdas
from app import paths
from datahub.classifier import DataKind
from lib import cross_info_functions
from lib._local_json_store import write_json_object
from lib.platform_timetable import compile_timetable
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
