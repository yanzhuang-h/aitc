"""专供实例的正式启动装配，使用独立外置配置、新进程与回环接收端。"""
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]


class InstanceBindingTests(TestCase):
    def _processes(self, modes, *roads):
        from app import config_store as store
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            config = root / "config"
            for name in store.FILES:
                if name != store.INSTANCE and (ROOT / name).is_file():
                    (config / name).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(ROOT / name, config / name)
            shutil.copytree(ROOT / store.SCHEDULE, config / store.SCHEDULE)
            store.snapshot(config, root, "install")
            env = {k: v for k, v in os.environ.items() if not k.startswith(("AITC_", "NACOS_"))}
            env.update(
                AITC_CONFIG_ROOT=str(config), AITC_DATA_ROOT=str(root),
                AITC_PLATFORM_BOOTSTRAP="dedicated_own_bounds", AITC_CORE_ONLY="1",
                AITC_LLM_ENABLED="0", AITC_MODEL_PROVIDER="disabled",
                AITC_ENABLE_CONFIG_SYNC="0", AITC_CONFIG_SYNC_TASKS="controller_timetable",
                AITC_FLOW_ALLOCATOR_PILOT_MODE="new", AITC_FLOW_ALLOCATOR_SHADOW_ENABLED="1",
                AITC_FLOW_ALLOCATOR_SHADOW_TABLE=str(root / "active.json"),
                AITC_FLOW_ALLOCATOR_SHADOW_CROSS_INFO=str(config / "lib/cross_info.json"),
                AITC_EXPERIENCE_MANIFEST=str(root / "manifest.json"),
                AITC_FLOW_ALLOCATOR_SHADOW_LOG_DIR=str(root / "shadow"),
            )
            for mode in modes:
                result = subprocess.run([sys.executable, "-B", "-m", "test.test_instance_binding", mode, *roads],
                                        env=env, cwd=ROOT, text=True, capture_output=True, timeout=120)
                self.assertEqual(result.returncode, 0, (result.stdout + result.stderr)[-3200:])
                self.assertIn(mode + " verified", result.stdout)

    def test_online_bootstrap_auto_dual_road_loopback_restart_and_regrant(self):
        self._processes(("install", "restart"))

    def test_detector_conflict_both_orders_and_restart(self):
        for first, second in (("9900851", "9900852"), ("9900852", "9900851")):
            for mode in ("cold", "hot"):
                with self.subTest(guard=f"{mode}_{first}"):
                    self._processes((mode, "restore_collision"), first, second)

    def test_explicit_and_unknown_scopes_cannot_acquire_auto_policy(self):
        from runtime.registration import RoadAdmission, _own_adjustable
        make = RoadAdmission._publication
        for options in ({}, {"dedicated_source": True, "dynamic_ids": []},
                        {"dedicated_source": True, "dynamic_ids": ["9900851"]}):
            with self.assertRaises(ValueError):
                make(1, auto_dynamic=True, **options)
        self.assertFalse(make(1, dedicated_source=True).auto_dynamic)
        with self.assertRaises(ValueError):
            make(1, dedicated_source=True, auto_dynamic="false")
        from app import paths
        scope = Mock(spec=RoadAdmission)
        with patch("app.config_store.root_path", return_value=paths.DATA_ROOT / "config"):
            with self.assertRaises(ValueError):
                RoadAdmission.restore(scope, bootstrap="mixed")
            with (patch("app.config_store.checked_publication", return_value=None),
                  patch("app.config_store.current_id", return_value=None),
                  self.assertRaisesRegex(ValueError, "已提交")):
                RoadAdmission.restore(scope, bootstrap="dedicated_own_bounds")
            scope.publish.assert_not_called()
        road = "9900851"
        cross = {"jtll_ddbh": {"901": "U"}, "LaneNo": {"U": {"1": "1B"}}}
        program = {"phase": ["U"], "min_pass_time": [25], "max_pass_time": [90]}
        slot = {"stage_numbers": ["5"], "program": "4", "phase_times": [65], "schedule_id": "1"}
        table = {"roads": {road: [slot]}, "schedule_counts": {road: 1},
                 "stage_chains": {road: {"4": ["5"]}}}
        from lib.intersection_strategy import platform_scope
        with platform_scope({road}):
            def eligible(**changes):
                return _own_adjustable(road, cross, {"4": {**program, **changes}}, table, {})
            self.assertTrue(eligible())
            # 另一时段的方案编译失败，留下的合法时段不能单独证明全口动态资格。
            table["issues"] = {road: {"12:00": "missing plan 7"}}
            self.assertFalse(eligible())
            table["issues"] = {"9900852": {"12:00": "missing plan 7"}}
            self.assertTrue(eligible())
            self.assertFalse(eligible(min_pass_time=[]))
            self.assertFalse(eligible(min_pass_time=[90]))
            self.assertFalse(eligible(controller_periods=[{}]))
            self.assertFalse(_own_adjustable(road, cross, {"7": program}, table, {}))
            cross["LaneNo"] = {}
            self.assertFalse(eligible())


def _collision(t, fixture, mode, first, second):
    from test.test_platform_lifecycle import _assert_rejected

    both = {first, second}
    app, now = t.app, fixture.NOW
    camera = fixture.CAMERAS[first]["L"]
    if mode in ("cold", "hot"):
        for road in (fixture.LEGACY, fixture.STARTUP, first):
            fixture._post(app, road)
        if mode == "hot":
            fixture._sync(app)
            t._batch(now - 2, excluded={second})
            t.assertEqual(t.manager.active.registry.detector_routes[int(camera)][0], first)
        with patch.dict(fixture.CAMERAS[second], L=camera):
            fixture._post(app, second)
        if mode == "hot":
            _assert_rejected(app, t.published[first], t.batch)
        else:
            fixture._sync(app)
    t._batch(now - 1, excluded=both)
    view = t.manager.active
    for road in both:
        t.assertIn("detector_conflict", view.issues[road])
    t.assertTrue(both.isdisjoint(view.epochs))
    t.assertNotIn(int(camera), view.registry.detector_routes)
    with t.manager.dispatch_scope():
        t.assertTrue(both.isdisjoint(fixture.get_platform_scope().dynamic_ids))
    t.assertTrue({fixture.LEGACY, fixture.STARTUP, fixture.HAIDIAN} <= set(t.receipt["ids"]))
    if mode == "restore_collision":
        fixture._post(app, second)
        t._batch(now)
        t.assertTrue(both <= set(t.receipt["ids"]))
        for road in both:
            device = int(fixture.CAMERAS[road]["L"])
            t.assertEqual(t.manager.active.registry.detector_routes[device][0], road)


def _driver(app):
    from app import config_store, paths
    from lib.data_ANS import experience_runtime as learning
    from lib.data_ANS.experience_layout import learning_layout
    from test import test_platform_dynamic_timing as fixture
    from test.fixtures.v2_acceptance import tcp_channel
    from test.test_platform_lifecycle import _assert_rejected

    dynamic, reference, now = fixture.DYNAMIC, fixture.REFERENCE, fixture.NOW
    roads = {dynamic, reference}
    root = paths.DATA_ROOT
    t = fixture.DynamicTimingTests()
    t.app, t.pipeline = app, app.decision_pipeline
    t.pipeline.worker_count = 4
    t.manager = t.pipeline.admission
    app.probe_cycles = app.probe_rejections = 0
    table = {r: {"L": {"35": [0, 20]}, "R": {"35": [0, 20]}, "U": {"49": [0, 20, 0]}}
             for r in fixture.ROADS}
    fixture.write_json_object(root / "active.json", table)
    t.manifest, t.digest = root / "manifest.json", fixture._canonical_hash(table)
    # 合成经验。仅给出相同编号的历史表，故意不带本次登记或重登的配置版本。
    manifest = dict(release_id="fixture", active_sha256=t.digest,
                    seeded_point_lane_masks={f"{r}/U/49": [1, 2] for r in fixture.ROADS})
    fixture.write_json_object(t.manifest, manifest)

    publication = config_store.checked_publication(root)
    t.assertTrue(publication["auto_dynamic"])
    t.assertIsNone(publication["controls"])
    t.assertNotIn("dynamic_ids", publication)
    t.assertTrue(roads.isdisjoint(fixture.Lambdas.intersection_list))
    for road in roads:
        t.assertIsNone(fixture.program_id_override(road))
    app.http_server.port = 0
    app.http_server.start()
    with tcp_channel(app) as t.client:
        if len(sys.argv) == 4:
            return _collision(t, fixture, *sys.argv[1:])
        if sys.argv[1] == "install":
            t.assertEqual(publication["revision"], 1)
            for road in fixture.ROADS:
                fixture._post(app, road, fixed=road == reference)
            with t.manager.dispatch_scope():
                t.assertFalse(fixture.get_platform_scope().dynamic_ids)
            fixture._sync(app)
        else:
            t.assertEqual(publication["revision"], 2)
            t.assertEqual(publication["revoked"], [dynamic])
            t._batch(now - 101, excluded={dynamic})
            t._greens(reference, "reference", [50, 35])
            t.assertTrue(t.manager.publish(3, dedicated_source=True, auto_dynamic=True))
        t._batch(now - 100)
        for road in roads:
            t._greens(road, "reference", [50, 35])
        with t.manager.dispatch_scope():
            t.assertEqual(fixture.get_platform_scope().dynamic_ids & roads, {dynamic})
            t.assertFalse(fixture.uses_fine_turn(reference))
            t.assertTrue(roads.isdisjoint(learning._configured_collection_roads()))
            t.assertTrue(roads.isdisjoint(learning._configured_update_roads()))
        t._batch(now, fixture._partial())
        t._greens(dynamic, "reference", [50, 35])
        t.assertEqual(t.reports[dynamic]["fine_turn"]["matched_targets"], {})
        # 同一车流，提供与本次配置一致的已发布经验夹具，不动学习或业务权限。
        layout = learning_layout(verify=True)
        t.assertFalse(layout.invalid)
        t.assertIn(dynamic, layout.since_ns)
        manifest["source_metadata"] = {"layout_since_ns": layout.since_ns}
        fixture.write_json_object(t.manifest, manifest)
        t._batch(now + 1)
        t._greens(dynamic, "phase_service", [50, 49])
        t._greens(reference, "reference", [50, 35])
        t.assertEqual(t.traces[dynamic]["flow_dispatch"]["missing_approaches"], ["R"])
        t.assertEqual(t.reports[dynamic]["fine_turn"]["matched_targets"], {"L": 35, "U": 49})
        t.assertFalse(t.reports[reference].get("fine_turn"))
        if sys.argv[1] == "install":
            neighbor = t.manager.active.epochs[reference]
            t.assertTrue(t.manager.publish(2, dedicated_source=True, auto_dynamic=True, revoked=[dynamic]))
            _assert_rejected(app, t.published[dynamic], t.batch)
            t._batch(now + 2, excluded={dynamic})
            t.assertEqual(t.manager.active.epochs[reference], neighbor)
            t._greens(reference, "reference", [50, 35])
        else:
            # 已获授权的口热更新为固定边界，旧动态帧当场失效。
            fixture._post(app, dynamic, fixed=True)
            _assert_rejected(app, t.published[dynamic], t.batch)
            t._batch(now + 2)
            t._greens(dynamic, "reference", [50, 35])
            with t.manager.dispatch_scope():
                t.assertTrue(roads.isdisjoint(fixture.get_platform_scope().dynamic_ids))


if __name__ == "__main__":
    import Server_AITC
    from runtime.application import AITCApplication
    from test.test_platform_dynamic_timing import NOW
    with (patch("time.time", return_value=NOW - 110), patch("Server_AITC.setup_logging", return_value=Mock()),
          patch("app.run_history.record"), patch.object(AITCApplication, "run", _driver)):
        Server_AITC.main()
    print(sys.argv[1] + " verified")
