"""从隔离 HTTP、Nacos 内容和 TCP 观测到回环实收。不得注入候选或改静态名单。"""
from contextlib import closing
from copy import deepcopy
from http.client import HTTPConnection
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from unittest.mock import patch

import Lambdas
from app import paths
from datahub.classifier import DataKind
from lib import cross_info_functions, road_info_functions
from lib._local_json_store import write_json_object
from lib.data_ANS.experience_release import _canonical_hash
from lib.data_ANS.flow_time_allocator import allocate_green_times
from lib.fine_turn_reference import uses_fine_turn
from lib.intersection_strategy import get_platform_scope, platform_scope, program_id_override
from lib.road_groups import TONGZHOU
from test.fixtures.v2_acceptance import send_tcp_inputs
from test.fixtures.v2_baseline_controller import FIXED_TIME, ROOT
from test.test_dynamic_admission import save_cross
from test.test_road_migration import _id, _receipt, _unique
from tools.phase5_probe import isolated_core


LEGACY, STARTUP = "1700452", "1700233"
DYNAMIC, REFERENCE, HAIDIAN = "9900851", "9900852", "1300271"
ROADS = LEGACY, STARTUP, DYNAMIC, REFERENCE
NOW = FIXED_TIME + 6 * 3600 + 12 * 60  # 14:42 北京时间，平峰
CAMERAS = {r: {d: str(997100 + i * 10 + j) for j, d in enumerate("LRU")}
           for i, r in enumerate(ROADS)}


def _post(app, road, *, fixed=False):
    cross = {"phase": {"3": "LR", "5": "U"}, "Cycle": [[3, 5]],
             "jtll_ddbh": {k: d for d, k in CAMERAS[road].items()},
             "LaneNo": {"L": {"1": "1B"}, "R": {"1": "1B"}, "U": {"1": "1B", "2": "1B"}}}
    save_cross(app, road, cross)
    config = {"phase": ["LR", "U"], "min_pass_time": [20, 20], "max_pass_time": [90, 90],
              "platform_min_pass_time": [20, 20], "platform_max_pass_time": [90, 90],
              "phase_weight": [0, 0]}
    if fixed:
        for key in ("min_pass_time", "max_pass_time", "platform_min_pass_time", "platform_max_pass_time"):
            config[key] = [50, 35]
    with closing(HTTPConnection(*app.http_server.address, timeout=5)) as conn:
        conn.request("POST", "/road_info/update",
                     json.dumps({"Cross_id": road, "road_info": {"4": config}}),
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        assert response.status == 200 and json.loads(response.read())["saved"]


def _sync(app):
    # 只替换远端响应。保留真实两次读一致性校验、阶段排序、编译、落盘和复检。
    plan = [{"seqNo": 2, "stageNo": 5, "stageTime": 35},
            {"seqNo": 1, "stageNo": 3, "stageTime": 50}]
    plans = {"content": json.dumps({r: {"4": plan} for r in ROADS})}
    schedules = {"content": json.dumps({r: {"1": {"00:00": "4_31"}} for r in ROADS})}
    task = app.config_sync_manager.tasks["controller_timetable"]
    with patch.object(task, "_get_config", side_effect=[plans, schedules, plans]):
        assert task.sync_once()


def _flow(road, direction, offset):
    return {"jtll_ddbh": CAMERAS[road][direction], "ycsb_cdbh": "1",
            "ycsb_xsfx": "1B", "ts": (NOW - offset) * 1000}


def _partial():
    # 一轮完整稳定灯态，首尾残段仅供识别边界。两条 FLOW 都在对应绿灯内，R 缺测。
    rows = []
    for road in ROADS:
        for i, stage in enumerate([5] * 5 + [3] * 50 + [5] * 35 + [3] * 5):
            rows.append({"CrossId": road, "time": (NOW - 95 + i) * 1000,
                         "curStageNo": stage, "curStageRemainLen": 1})
        rows.extend((_flow(road, "L", 70), _flow(road, "U", 20)))
    return rows


class DynamicTimingTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        location = root / "cross.json"
        write_json_object(location, json.loads((ROOT / "lib/cross_info.json").read_bytes()))
        self.enterContext(patch.object(cross_info_functions, "CROSS_INFO_PATH", location))
        self.enterContext(patch("runtime.decision_pipeline.CROSS_INFO_PATH", location))
        self.enterContext(patch("phase_check.CROSS_INFO_PATH", location))
        self.enterContext(patch.dict(os.environ, {"AITC_CONFIG_SYNC_TASKS": "controller_timetable",
                                                  "AITC_CONFIG_ROOT": ""}))
        self.enterContext(patch("lib.nacos_config_sync._shared", return_value=False))
        self.app, self.client = self.enterContext(isolated_core(keep_registered=True))
        self.assertEqual(paths.ROAD_INFO_PATH.parent, paths.CONTROLLER_TIMETABLE_PATH.parent)
        self.enterContext(patch.object(road_info_functions, "ROAD_INFO_PATH", paths.ROAD_INFO_PATH))
        self.enterContext(patch("lib.data_ANS.flow_time_allocator.ROAD_INFO_PATH", paths.ROAD_INFO_PATH))
        self.manifest = root / "manifest.json"
        table_path = root / "active.json"
        table = {r: {"L": {"35": [0, 20]}, "R": {"35": [0, 20]},
                     "U": {"49": [0, 20, 0]}} for r in ROADS}
        write_json_object(table_path, table)
        self.digest = _canonical_hash(table)
        self.enterContext(patch.dict(os.environ, {
            "AITC_FLOW_ALLOCATOR_PILOT_MODE": "new", "AITC_FLOW_ALLOCATOR_SHADOW_ENABLED": "1",
            "AITC_FLOW_ALLOCATOR_PILOT_ROADS": "", "AITC_FLOW_ALLOCATOR_SHADOW_ROADS": "",
            "AITC_FLOW_ALLOCATOR_SHADOW_TABLE": str(table_path),
            "AITC_FLOW_ALLOCATOR_SHADOW_CROSS_INFO": str(location),
            "AITC_EXPERIENCE_MANIFEST": str(self.manifest), "AITC_APPROVED_FINE_TURN_PATH": "",
        }))
        self.pipeline = self.app.decision_pipeline
        self.pipeline.worker_count = 4
        self.manager = self.pipeline.admission

    def _lanes(self, lanes):
        # 只改变 U2 是否有独立的零容量证明，不更改经验表、输入流量和时段表。
        write_json_object(self.manifest, {"active_sha256": self.digest,
                                        "seeded_point_lane_masks": {f"{r}/U/49": lanes for r in ROADS}})

    def _batch(self, timestamp, inputs=(), *, excluded=frozenset()):
        app, pipeline = self.app, self.pipeline
        time.time.return_value = timestamp
        if inputs:
            send_tcp_inputs(app, self.client, inputs)
        app.logger.reset_mock()
        with (patch.object(pipeline, "dqn_select", wraps=pipeline.dqn_select) as called,
              self.assertLogs("FlowControl", "INFO") as audit):
            result = pipeline.run_once()
        registry = (set(Lambdas.intersection_list) | {DYNAMIC, REFERENCE}) - excluded
        _unique((c.args[0].cross_id for c in called.call_args_list), registry)
        traces = [json.loads(c.args[1]) for c in app.logger.info.call_args_list
                  if c.args[0] == "%s" and '"aitc.decision"' in c.args[1]]
        _unique((t["intersection_id"] for t in traces), registry)
        warehouse = pipeline.result_warehouse
        frames, batch = warehouse.snapshot_with_batch()
        self.assertEqual(frames, result)
        app.probe_cycles += 1
        issued = [t["intersection_id"] for t in traces if t["status"] == "published"]
        _unique(map(_id, frames), issued)
        receipt = _receipt(app, self.client, batch, frames)
        self.assertTrue(set(ROADS + (HAIDIAN,)) - excluded <= set(receipt["ids"]))
        self.assertTrue(excluded.isdisjoint(receipt["ids"]))
        reports = [json.loads(x.args[0]) for x in audit.records if x.msg == "flow_control %s"]
        self.reports = {row["cross_id"]: row for row in reports}
        self.published = {_id(frame): frame for frame in frames}
        self.traces = {t["intersection_id"]: t for t in traces}
        self.batch = batch
        self.receipt = receipt
        for r in set(ROADS) - excluded:
            trace = self.traces[r]
            self.assertFalse(trace["errors"])
            self.assertEqual(trace["batch_id"], batch)
            self.assertEqual(trace["flow_dispatch"], warehouse.flow_permission(r, batch))
            self.assertEqual(str(self.published[r]["additional"]["tlLogic"]["programID"]), "4")
            self.assertEqual(self.reports[r]["batch_id"], batch)

    def _greens(self, road, mode, expected):
        trace = self.traces[road]
        self.assertEqual(trace["flow_dispatch"]["mode"], mode, trace["flow_dispatch"])
        self.assertEqual(trace["final_legacy"][:2], expected)
        phases = self.published[road]["additional"]["tlLogic"]["phase"]
        self.assertEqual([p["duration"] for p in phases], expected)
        self.assertTrue(all(type(p["duration"]) is int for p in phases))

    def test_tcp_permission_and_observation_discriminate_reference(self):
        self.assertEqual(len(Lambdas.intersection_list), 267)
        self.assertIn(STARTUP, Lambdas.platform_added_roads)
        self.assertIn(LEGACY, TONGZHOU - set(Lambdas.platform_added_roads))
        self.assertTrue({DYNAMIC, REFERENCE}.isdisjoint(Lambdas.intersection_list))
        self.assertIsNone(program_id_override(DYNAMIC))
        self.assertTrue(self.manager.publish(1, dedicated_source=True, dynamic_ids={DYNAMIC}))
        for road in ROADS:
            _post(self.app, road)
        _sync(self.app)
        self._lanes([1])
        self._batch(NOW - 100)
        for road in ROADS:
            self._greens(road, "reference", [50, 35])
        with self.manager.dispatch_scope():
            self.assertEqual(get_platform_scope().dynamic_ids, {DYNAMIC})
            self.assertTrue(uses_fine_turn(DYNAMIC))
            self.assertFalse(uses_fine_turn(REFERENCE))
            with patch.dict(os.environ, {"AITC_FLOW_ALLOCATOR_PILOT_ROADS": LEGACY}):
                self.assertFalse(uses_fine_turn(DYNAMIC))
        self._batch(NOW, _partial())
        for road in ROADS:
            self.assertEqual(len(self.app.datahub.query(road, kind=DataKind.FLOW).events), 2)
            self.assertEqual(len(self.app.datahub.query(road, kind=DataKind.EXTEND).events), 95)
            self._greens(road, "reference", [50, 35])
        for road in (LEGACY, STARTUP, DYNAMIC):
            blocked = self.reports[road]["fine_turn"]
            self.assertIn("U", blocked["unverified_capacity_movements"])
            self.assertNotIn("U", blocked["matched_targets"])
            self.assertNotIn("U", blocked["over_capacity_targets"])
        blocked = self.reports[DYNAMIC]["fine_turn"]
        self._lanes([1, 2])
        self._batch(NOW + 1)
        with self.subTest(guard="dynamic"):
            for road in (LEGACY, STARTUP, DYNAMIC):
                self._greens(road, "phase_service", [50, 49])
                grant = self.traces[road]["flow_dispatch"]
                self.assertEqual(grant["missing_approaches"], ["R"])
                self.assertEqual(grant["baseline_greens"], [50, 35])
                self.assertEqual(grant["checked_greens"], [50, 49])
                fine = self.reports[road]["fine_turn"]
                self.assertEqual(fine["matched_targets"], {"L": 35, "U": 49})
                self.assertEqual(fine["phase_candidate"], [50, 49])
                self.assertEqual(fine["phase_reference"], [50, 35])
                self.assertEqual(fine["baseline_version"], "平台")
                self.assertEqual(fine["stage_reasons"], ["方向经验", "方向经验"])
                self.assertEqual(self.traces[road]["input_detail"], "full")
                self.assertEqual(self.traces[road]["flow_evidence"]["primary"]["accepted"], 2)
                self.assertEqual(self.reports[road]["adapted_phase_vector"][:2], [50, 49])
                self.assertEqual(list(map(str, fine["stage_numbers"])), ["3", "5"])
                self.assertTrue(fine["source_signature"] and fine["experience_revision"])
                self.assertTrue(fine["experience_lane_masks_sha256"])
                self.assertEqual({k: fine["direction_base"][k] for k in "LRU"},
                                 {"L": 50, "R": 50, "U": 35})
                self.assertGreater(fine["movement_flows"]["U"], 0)
            self.assertNotEqual(self.reports[DYNAMIC]["fine_turn"]["experience_lane_masks_sha256"],
                                blocked["experience_lane_masks_sha256"])
        with self.subTest(guard="reference"):
            self._greens(REFERENCE, "reference", [50, 35])
            self.assertNotIn("fine_turn", self.reports[REFERENCE])
            self.assertEqual(self.reports[REFERENCE]["reference_reason"], "fixed_platform_program")
        self._verify_expiry()
        self._lanes([1])
        self._batch(NOW + 2)
        self._greens(DYNAMIC, "reference", [50, 35])
        self._lanes([1, 2])
        self._batch(NOW + 3, [_flow(road, "R", 60) for road in ROADS])
        for road in (LEGACY, STARTUP, DYNAMIC):
            self._greens(road, "observed_flow", [35, 49])
        self._greens(REFERENCE, "reference", [50, 35])
        self.assertTrue(self.manager.publish(2, dedicated_source=True))
        self.assertFalse(self.manager.permits(DYNAMIC, NOW + 3))
        self.assertTrue(self.manager.permits(LEGACY, NOW + 3))
        self._batch(NOW + 4)
        self._greens(DYNAMIC, "reference", [50, 35])
        self.assertNotIn("fine_turn", self.reports[DYNAMIC])

    def _verify_expiry(self):
        # 重新广播同一仓库批次，只有发送时刻到期。对端应实收原时段，不污染仓内原计划。
        expiry = self.traces[DYNAMIC]["flow_dispatch"]["valid_until"]
        expected = deepcopy(list(self.published.values()))
        for frame in expected:
            if _id(frame) in (LEGACY, STARTUP, DYNAMIC):
                frame["additional"]["tlLogic"]["phase"][1]["duration"] = 35
        self.app.probe_repeats = 1
        with patch("time.time", return_value=expiry):
            repeat = _receipt(self.app, self.client, self.batch, expected)
        self.assertNotEqual(repeat["channel"][0], self.receipt["channel"][0])
        self.assertEqual(repeat["channel"][1], self.receipt["channel"][1])
        self.assertEqual(self.pipeline.result_warehouse.snapshot_with_batch(),
                         (list(self.published.values()), self.batch))


class DynamicLaneProofTests(TestCase):
    def test_zero_lane_needs_coverage_for_lookup_over_capacity_and_lending(self):
        cross = {"LaneNo": {"D": {"1": "1B", "2": "1B", "3": "1A", "4": "1C"}, "U": {"1": "1B"}}}
        with platform_scope({DYNAMIC}, dynamic_ids={DYNAMIC}):
            for road in (LEGACY, STARTUP, DYNAMIC):
                for demand in (40, 90):
                    for lanes in (None, [2], [1, 2]):
                        decisions = allocate_green_times(
                            road, {"D": [0, 0, demand, 0, 99], "DTL": [0, 0, 0, 33], "U": [0, 51]},
                            {road: {"D": {"50": [0, 0, 60]}}}, {road: cross},
                            active_directions={"D", "DTL", "U"},
                            seeded_point_lane_masks={f"{road}/D/50": lanes} if lanes else {},
                        )["decisions"]
                        self.assertEqual(decisions["D"]["lane_indexes"], [1, 2])
                        self.assertEqual(decisions["DTL"]["lane_indexes"], [3])
                        self.assertEqual(decisions["D"]["requested_flow"], demand)
                        if lanes == [1, 2]:
                            expected = "matched_capacity_threshold" if demand == 40 else "over_capacity_at_max_time"
                            self.assertEqual(decisions["D"]["status"], expected)
                            self.assertEqual(decisions["DTL"]["fallback_source"], "related_direction:D")
                            self.assertEqual(decisions["U"]["fallback_source"], "road_max_available_time")
                        else:
                            for movement in ("D", "DTL", "U"):
                                self.assertEqual(decisions[movement]["fallback_source"], "safe_fallback_time")
