"""合成受托发布。经过真实 Core、HTTP 配置、接收、单口选择、协调、仓与本机 TCP。"""
from contextlib import closing, contextmanager
from copy import deepcopy
from http.client import HTTPConnection
import json
import os
import random
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from unittest.mock import patch

import Lambdas
from agents.observation_queries import GENERATED
from agents.plan_bridge import PlanBackend
from app import paths
from datahub.classifier import DataKind
from lib import cross_info_functions
from lib._local_json_store import write_json_object
from lib.intersection_strategy import get_platform_scope, platform_scope, program_id_override, uses_platform_phase_timing
from lib.platform_timetable import compile_timetable
from lib.road_groups import TONGZHOU
from phase_check import get_intersection_result_config
from runtime.registration import RoadAdmission, road_fingerprint
from test.fixtures.v2_baseline_controller import ROOT
from test.test_phase5_control import _bridge
from tools.phase5_probe import ROAD, isolated_core, round_trip


NEW, CONFLICT, BAD = "9900780", "9900781", "9900782"
DETECTOR = "990101"


def _plan(green):
    return [{"seqNo": 2, "stageNo": 12, "stageTime": 35},
            {"seqNo": 1, "stageNo": 11, "stageTime": green}]


@contextmanager
def dynamic_core(*, missing_cross=False):
    """保留原 99 口，复用首个真实回放夹具的有效参考，全部数据写入临时目录。"""
    with TemporaryDirectory() as tmp:
        location = Path(tmp) / "cross.json"
        cross = json.loads((ROOT / "lib/cross_info.json").read_bytes())
        write_json_object(location, cross)
        with (patch.object(Lambdas, "platform_added_roads", ()),
              patch.object(cross_info_functions, "CROSS_INFO_PATH", location),
              patch("runtime.decision_pipeline.CROSS_INFO_PATH", location),
              patch("phase_check.CROSS_INFO_PATH", location),
              isolated_core() as (app, client)):
            manager = app.decision_pipeline.admission
            assert manager.base.active_platform_ids == TONGZHOU
            assert NEW not in manager.base.records and program_id_override(NEW) is None
            programs = json.loads(paths.ROAD_INFO_PATH.read_bytes())
            table = json.loads(paths.CONTROLLER_TIMETABLE_PATH.read_bytes())
            extras = {NEW, CONFLICT, BAD}
            plans = {r: {"4": _plan(48), "6": _plan(39)} for r in extras}
            schedule = {r: {"1": {"07:00": "4_31", "08:31": "6_31"}} for r in extras}
            with platform_scope(extras):
                for key, values in compile_timetable(plans, schedule).items():
                    table.setdefault(key, {}).update(values)
            for road, detector in ((NEW, DETECTOR), (CONFLICT, "110149"), (BAD, "990103")):
                cross[road] = {"phase": {"11": "LR", "12": "UD"},
                               "jtll_ddbh": {detector: "L"}, "LaneNo": {d: {"1": "1B"} for d in "LRUD"}}
                programs[road] = {s: {"phase": ["LR", "UD"], "min_pass_time": [20, 20],
                                      "max_pass_time": [90, 90]} for s in plans[road]}
            programs[BAD]["4"]["phase"].reverse()
            proofs = {r: road_fingerprint(r, cross, programs, table, get_intersection_result_config())
                      for r in extras}
            write_json_object(paths.ROAD_INFO_PATH, programs)
            write_json_object(paths.CONTROLLER_TIMETABLE_PATH, table)
            write_json_object(location, {r: c for r, c in cross.items() if not missing_cross or r != NEW})
            manager.recheck()
            yield app, client, manager, proofs, cross[NEW]


def frame(app, road):
    rows, _ = app.decision_pipeline.result_warehouse.road_snapshot(road)
    if not rows:
        return None
    return rows[0]


def save_cross(app, road, cross):
    with closing(HTTPConnection(*app.http_server.address, timeout=5)) as conn:
        conn.request("POST", "/cross_info_config/update",
                     json.dumps({"Cross_id": road, "cross_info": cross}),
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        assert response.status == 200 and json.loads(response.read())["saved"]


class DynamicAdmissionTests(TestCase):
    def test_new_display_score_does_not_consume_legacy_control_randomness(self):
        from lib.DQN_Select import DQN_select_online

        import lib.DQN_Select as selectors
        before = random.getstate()
        with platform_scope({NEW}), patch("lib.DQN_Select.select_pilot_schedule", return_value=[0] * 10):
            self.assertTrue(callable(getattr(selectors, "DQN_select_" + NEW)))
            model = DQN_select_online(NEW, [0] * 4, [], [0] * 4, 1, {}, {}, {}, {}, {}, {}, {})[2]
        self.assertFalse(hasattr(selectors, "DQN_select_" + NEW))
        self.assertEqual(before, random.getstate())
        self.assertTrue(85 <= model[3] <= 100)

    def test_discovery_then_partial_publication_and_automatic_recheck(self):
        with dynamic_core(missing_cross=True) as (app, client, manager, proofs, cross):
            self.assertIn("补齐", manager.discovery[NEW])
            locked = TONGZHOU | {NEW, CONFLICT, BAD, "15", "01", "1300271"}
            self.assertTrue(manager.publish(2, locked, fingerprints=proofs))
            round_trip(app, client, 0)
            self.assertNotIn(NEW, app.datahub.lambdas.intersection_list)
            # 真实 HTTP 兼容别名，验证不能授权，保存调用配置回调，下一批才切换。
            for action, saved in (("validate", False), ("update", True)):
                with closing(HTTPConnection(*app.http_server.address, timeout=5)) as conn:
                    conn.request("POST", "/cross_info_config/" + action,
                                 json.dumps({"Cross_id": NEW, "cross_info": cross}),
                                 {"Content-Type": "application/json"})
                    reply = conn.getresponse()
                    self.assertEqual(reply.status, 200)
                    self.assertEqual(json.loads(reply.read())["saved"], saved)
                self.assertNotIn(NEW, app.datahub.lambdas.intersection_list)
            self.assertFalse(manager.publish(1, TONGZHOU, fingerprints={}))
            self.assertFalse(manager.publish(2, locked, fingerprints=proofs))
            with self.assertRaisesRegex(ValueError, "conflicting"):
                manager.publish(2, TONGZHOU, fingerprints={})
            with _bridge(app) as (port, token):
                reader = PlanBackend(port=port, token=token)
                ref = reader.scope().ref
                row = round_trip(app, client, 1)
                self.assertEqual(reader.scope().ref, ref)
                self.assertNotIn(NEW, reader.scope().roads)
                with self.assertRaises(ConnectionError):
                    reader.invoke_scoped(GENERATED, {"cross_id": NEW}, expected_scope=ref)
            active = manager.active
            self.assertEqual(active.registry.active_platform_ids, TONGZHOU | {NEW})
            self.assertIn("detector_conflict", active.issues[CONFLICT])
            self.assertIn("方向", active.issues[BAD])
            for road in ("01", "15", "1300271"):
                self.assertIn(road, active.issues)
            self.assertEqual(active.registry.records["1300271"].source, "static")
            self.assertEqual(active.registry.detector_routes[110149][0], ROAD)
            self.assertNotIn(NEW, Lambdas.intersection_list)
            self.assertFalse(uses_platform_phase_timing(NEW))
            issued = app.decision_pipeline.result_warehouse.flow_permission(NEW, row["batch_id"])
            self.assertEqual(issued["mode"], "reference")
            self.assertEqual(str(frame(app, NEW)["additional"]["tlLogic"]["programID"]), "4")
            self.assertEqual(app.datahub.resolve_intersection_ids(DataKind.FLOW, {"jtll_ddbh": DETECTOR}), [NEW])
            app.tcp_server.ingestor.ingest_tcp_item({"jtll_ddbh": DETECTOR, "ycsb_cdbh": 1,
                                                     "ts": int(time.time() * 1000), "ycsb_xsfx": "1B"})
            round_trip(app, client, 2)
            entry = frame(app, NEW)
            self.assertEqual(str(entry["additional"]["tlLogic"]["programID"]), "6")
            self.assertEqual(entry["traffic_vector"], [{"id": int(DETECTOR), "flow": 1}])
            self.assertEqual(len(app.datahub.query(NEW, kind=DataKind.FLOW).events), 1)
            self.assertIsNone(program_id_override(NEW))

    def test_authority_is_distinct_from_data_and_publication_cannot_bypass_limit(self):
        with dynamic_core() as (app, client, manager, proofs, _):
            self.assertEqual(manager.discovery[NEW], "待平台正式授权")
            round_trip(app, client, 0)
            self.assertIsNone(frame(app, NEW))
            controls = TONGZHOU | {NEW}
            restricted = RoadAdmission(app.datahub.lambdas, app.decision_pipeline.result_warehouse, limit=TONGZHOU)
            restricted.publish(1, controls, fingerprints=proofs)
            with restricted.activate():
                self.assertNotIn(NEW, restricted.active.registry.active_ids)
                self.assertIn("范围", restricted.active.issues[NEW])
            manager.publish(1, controls, fingerprints={NEW: "wrong"})
            round_trip(app, client, 1)
            self.assertIn("未齐套", manager.active.issues[NEW])
            self.assertIsNone(frame(app, NEW))
            manager.publish(2, controls, fingerprints=proofs)
            round_trip(app, client, 2)
            self.assertTrue(frame(app, NEW))
            previous = deepcopy(frame(app, ROAD))
            manager.publish(3, TONGZHOU, fingerprints={})
            self.assertIsNone(frame(app, NEW))
            self.assertEqual(frame(app, ROAD), previous)
            self.assertTrue(manager.permits(ROAD, time.time()))
            round_trip(app, client, 3)
            self.assertEqual(manager.active.registry.active_platform_ids, TONGZHOU)
            self.assertNotIn(int(DETECTOR), app.datahub.lambdas.location_to_intersection_lambda)

    def test_dedicated_source_no_per_road_confirmation_and_same_id_epoch(self):
        with dynamic_core(missing_cross=True) as (app, client, manager, _, cross):
            manager.publish(1, dedicated_source=True)
            round_trip(app, client, 0)
            self.assertIn("补齐", manager.active.issues[NEW])
            save_cross(app, NEW, cross)
            self.assertNotIn(NEW, app.datahub.lambdas.intersection_list)
            round_trip(app, client, 1)
            self.assertEqual(manager.active.registry.active_platform_ids, TONGZHOU | {NEW})
            self.assertTrue(frame(app, NEW))
            self.assertFalse(manager.permits("987654321", time.time()))
            self.assertTrue(manager.permits("1300271", time.time()))
            self.assertFalse(manager.recheck())
            self.assertTrue(manager.permits(NEW, time.time()))

            event = {"jtll_ddbh": DETECTOR, "ycsb_cdbh": 1, "ts": int(time.time() * 1000), "ycsb_xsfx": "1B"}
            app.tcp_server.ingestor.ingest_tcp_item(event)
            self.assertTrue(app.datahub.query(NEW, kind=DataKind.FLOW).events)
            binding = app.datahub.detector_at_receipt(event)
            manager.publish(2, dedicated_source=True, revoked={NEW})
            self.assertIsNone(frame(app, NEW))
            with manager.compilation_scope({NEW}):
                self.assertNotIn(NEW, get_platform_scope().platform_ids)
            with manager.dispatch_scope():
                self.assertIn(NEW, get_platform_scope().platform_ids)
            manager.publish(3, dedicated_source=True)
            self.assertFalse(manager.permits(NEW, time.time()))
            round_trip(app, client, 2)
            self.assertIsNot(app.datahub.detector_at_receipt(event).revision, binding.revision)
            self.assertEqual(frame(app, NEW)["traffic_vector"], [{"id": int(DETECTOR), "flow": 0}])
            self.assertFalse(app.datahub.query(NEW, kind=DataKind.FLOW).events)

    def test_nacos_new_source_before_cross_and_schedule_change_on_same_inputs(self):
        with (patch.dict(os.environ, {"AITC_CONFIG_SYNC_TASKS": "controller_timetable"}),
              patch("lib.nacos_config_sync._shared", return_value=False),
              dynamic_core(missing_cross=True) as (app, _, manager, _, cross)):
            task = app.config_sync_manager.tasks["controller_timetable"]
            plans = {"content": json.dumps({NEW: {"4": _plan(48), "6": _plan(39)}})}
            schedule = {"content": json.dumps({NEW: {"1": {"00:00": "4_31"}, "2": {"00:00": "6_31"}}})}

            def poll():
                with patch.object(task, "_get_config", side_effect=[plans, schedule, plans]):
                    return task.sync_once()

            # 第一次绑定实例时尚无 Nacos 快照。只有首次完整同步后才可能核实调度。
            with patch.object(paths, "CONTROLLER_TIMETABLE_PATH", paths.ROAD_INFO_PATH.parent / "not-yet.json"):
                manager.publish(1, dedicated_source=True)
                with manager.activate():
                    self.assertNotIn(NEW, manager.active.registry.active_ids)
            for revision, choice, expected in ((2, 2, "6"), (3, 1, "4")):
                manager.publish(revision, dedicated_source=True, schedule_ids={NEW: choice})
                with manager.activate():
                    self.assertNotIn(NEW, manager.active.registry.active_ids)
                self.assertTrue(poll())
                if revision == 2:
                    with manager.activate():
                        self.assertIn("补齐", manager.active.issues[NEW])
                    save_cross(app, NEW, cross)
                with manager.activate():
                    self.assertIn(NEW, manager.active.registry.active_ids)
                self.assertFalse(poll())
                result = json.loads(paths.CONTROLLER_TIMETABLE_PATH.read_bytes())
                self.assertEqual(result["roads"][NEW][0]["program"], expected)
            # 老口显式更换调度时不能回到原默认号或沿用不相关的时段。
            manager.publish(4, dedicated_source=True, schedule_ids={ROAD: 2})
            with manager.activate():
                self.assertNotIn(ROAD, manager.active.registry.active_ids)
                self.assertIn("调度", manager.active.issues[ROAD])

    def test_missing_all_inputs_is_not_revocation_and_scope_still_guards_malformed_frames(self):
        with dynamic_core() as (_, _, manager, _, _):
            manager.publish(1, dedicated_source=True)
            select_frame = manager.select_with(self.fail)
            for malformed in (None, {}, {"additional": None}, {"additional": {"tlLogic": []}}):
                self.assertIsNone(select_frame(malformed))
            with manager.activate():
                self.assertIn(NEW, manager.active.registry.active_ids)

            # 仅编辑测试夹具中的三个临时文件，模拟来源同时缺席、随后恢复。
            originals = {}
            for path in (cross_info_functions.CROSS_INFO_PATH, paths.ROAD_INFO_PATH, paths.CONTROLLER_TIMETABLE_PATH):
                data = json.loads(path.read_bytes())
                originals[path] = deepcopy(data)
                if path == paths.CONTROLLER_TIMETABLE_PATH:
                    for values in data.values():
                        if isinstance(values, dict):
                            values.pop(NEW, None)
                else:
                    data.pop(NEW)
                write_json_object(path, data)
            self.assertTrue(manager.recheck())
            with manager.activate():
                self.assertIn("补齐", manager.active.issues[NEW])
                self.assertNotIn(NEW, manager.active.registry.active_ids)
            for path, data in originals.items():
                write_json_object(path, data)
            self.assertTrue(manager.recheck())
            with manager.activate():
                self.assertIn(NEW, manager.active.registry.active_ids)
            manager.publish(2, dedicated_source=True, revoked={NEW})
            with manager.activate():
                self.assertIn("明确撤销", manager.active.issues[NEW])
                self.assertNotIn(NEW, manager.active.registry.active_ids)
