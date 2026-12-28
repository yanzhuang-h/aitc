"""独立安装与独立 Core 进程。仅用合成时段和临时回环，不启动后台服务。"""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from app import config_store
from test.test_config_upgrade import release, write
from tools import config_upgrade as upgrade


class PlatformInstanceTests(TestCase):
    def setUp(self):
        parent = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.shared = parent / "shared"
        self.version = parent / "package"
        release(self.version, "c" * 40)
        write(self.version, "lib/plan_id_overrides.json", {"1700269": {"program_id": 1, "schedule_id": 2}})
        write(self.version, "lib/road_info.json", {"1300271": {"0": {}}})
        write(self.version, "lib/offline_experience.json", {"2702736": {"U": {}}})
        self.cfg = self.shared / "config"
        self.env = {"AITC_CONFIG_ROOT": str(self.cfg), "AITC_DATA_ROOT": str(self.shared),
                    "AITC_ENABLE_CONFIG_SYNC": "0", "AITC_LLM_ENABLED": "0", "TZ": "Asia/Shanghai"}
        self.enterContext(patch.object(upgrade, "running", return_value=None))
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("AITC_", "NACOS_"))}
        self.enterContext(patch.dict(os.environ, {**clean, **self.env}, clear=True))
        upgrade.init_platform(self.version, self.shared)

    def test_isolated_install_identity_snapshot_upgrade_and_rollback_guard(self):
        self.assertTrue(config_store.platform_only(self.cfg, self.shared))
        original = config_store._capture(self.cfg, self.shared)
        marker = self.cfg / config_store.INSTANCE
        raw = marker.read_bytes()
        marker.unlink()
        with self.assertRaisesRegex(ValueError, "实例标识"):
            config_store._capture(self.cfg, self.shared, before=original)
        marker.write_bytes(raw)
        for name in (*upgrade.BASELINES, "lib/road_info.json", "lib/cross_info.json"):
            self.assertEqual(json.loads((self.cfg / name).read_bytes()), {})
        self.assertFalse((self.cfg / config_store.SCHEDULE).exists())
        with self.assertRaises(ValueError):
            upgrade.init_platform(self.version, self.shared)
        upgrade.preflight(self.version, self.shared)
        event = upgrade.handover(self.version, self.shared)
        self.assertIn(config_store.INSTANCE, event["files"])
        upgrade.finish(self.version, self.shared, event, 7, self.shared)
        next_version = self.version.parent / "next"
        release(next_version, "d" * 40)
        upgrade.preflight(next_version, self.shared)
        event = upgrade.handover(next_version, self.shared)
        with self.assertRaisesRegex(ValueError, "未完成交接"):
            upgrade.preflight(next_version, self.shared)
        upgrade.finish(next_version, self.shared, event, 8, self.shared)
        with self.assertRaisesRegex(ValueError, "旧布局"):
            upgrade.legacy_copy(self.version, self.shared, next_version)
        write(self.cfg, "lib/plan_id_overrides.json", {"1700269": 1})
        with self.assertRaisesRegex(ValueError, "基准"):
            upgrade.preflight(next_version, self.shared)

    def test_malformed_missing_or_crossed_identity_stops_before_fallback(self):
        upgrade.preflight(self.version, self.shared)
        marker = self.cfg / config_store.INSTANCE
        with self.assertRaisesRegex(ValueError, "不匹配"):
            config_store.platform_only(self.cfg, self.shared.parent / "different")
        for data in ({"schema": 1, "mode": "platform-onyl"}, [], {"schema": True, "mode": "platform_only"}):
            marker.write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                upgrade.handover(self.version, self.shared)
        marker.unlink()
        with self.assertRaisesRegex(ValueError, "实例标识"):
            upgrade.handover(self.version, self.shared)
        with self.assertRaisesRegex(ValueError, "实例标识"):
            config_store.snapshot(self.cfg, self.shared, "missing")
        marker.symlink_to(self.version / "lib/road_info.json")
        with self.assertRaisesRegex(ValueError, "链接"):
            config_store.platform_only(self.cfg, self.shared)

    def test_foreign_paths_and_inherited_switches_do_not_bind(self):
        other = self.shared.parent / "beijing"
        invalid = {
            key: str(other / key) for key in (
                "AITC_RUNTIME_DATA_DIR", "AITC_RUNTIME_OUTPUT_DIR", "AITC_CONTROL_SNAPSHOT_DIR",
                "AITC_PREDICTION_DATA_DIR", "AITC_GREEN_WAVE_SHADOW_PATH", "AITC_DIAGNOSTIC_LOG_DIR",
                "AITC_EXPERIENCE_POOL_ARTIFACT_DIR", "AITC_EXPERIENCE_POOL_STATE_DIR",
                "AITC_EXPERIENCE_VERSIONS_DIR", "aitc_experience_manifest", "AITC_EXPERIENCE_RUNTIME_TABLE",
                "AITC_FLOW_ALLOCATOR_SHADOW_TABLE", "AITC_FLOW_ALLOCATOR_SHADOW_LOG_DIR",
            )
        }
        invalid.update(AITC_EXPERIENCE_POOL_ROADS="1300271", AITC_EXPERIENCE_TABLE_UPDATE_ROADS="1700269",
                       AITC_ENABLE_CONFIG_SYNC="1", AITC_EXPERIENCE_POOL_ENABLED="true",
                       AITC_FLOW_ALLOCATOR_SHADOW_CROSS_INFO=str(self.shared / "old/cross_info.json"),
                       AITC_EXPERIENCE_CROSS_INFO=str(other / "lib/cross_info.json"))
        for key, value in invalid.items():
            with self.subTest(key=key), patch.dict(os.environ, {key: value}):
                with self.assertRaisesRegex(ValueError, key):
                    upgrade.preflight(self.version, self.shared)
        # 路径来自版本 .env，预检后发生变化也需阻断。
        upgrade.preflight(self.version, self.shared)
        with (self.version / ".env").open("a") as f:
            f.write(f"AITC_RUNTIME_OUTPUT_DIR={other}\n")
        with self.assertRaisesRegex(ValueError, "AITC_RUNTIME_OUTPUT_DIR"):
            upgrade.handover(self.version, self.shared)
        self.assertFalse(other.exists())

    def test_symlink_in_default_or_explicit_path_stops_handover(self):
        other = self.shared.parent / "beijing"
        other.mkdir()
        upgrade.preflight(self.version, self.shared)
        link = self.shared / "experience_pool"
        link.symlink_to(other, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "experience_pool"):
            upgrade.handover(self.version, self.shared)
        link.unlink()
        linked_logs = self.shared / "logs"
        linked_logs.symlink_to(other, target_is_directory=True)
        with patch.dict(os.environ, AITC_RUNTIME_OUTPUT_DIR=str(linked_logs / "day")):
            with self.assertRaisesRegex(ValueError, "AITC_RUNTIME_OUTPUT_DIR"):
                upgrade.preflight(self.version, self.shared)
        self.assertEqual(list(other.iterdir()), [])

    def test_platform_only_core(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("AITC_", "NACOS_"))}
        env.update(self.env)
        result = subprocess.run(
            [sys.executable, "-B", "-c", "from test.test_platform_instance import _probe; _probe()"],
            env=env, cwd=upgrade.ROOT, text=True, capture_output=True, timeout=90,
        )
        self.assertEqual(result.returncode, 0, (result.stdout + result.stderr)[-3000:])
        self.assertIn("platform_only: 0 -> 6 -> 0 -> 6, 200 registered", result.stdout)


def _probe():
    import Lambdas
    from app import paths
    from app.config import RuntimeSettings
    from datahub.classifier import DataKind
    from lib import DQN_Select, Global_intersection_coordinate as global_control
    from lib.data_ANS import experience_runtime as learning
    from lib.data_ANS.experience_reader import runtime_experience_path
    from lib.data_ANS.flow_allocator_shadow import _target_road_ids
    from lib.data_ANS.platform_phase_semantics import canonical_phase
    from lib.intersection_strategy import (
        permits_leading_zero, platform_scope, requires_schedule, selected_schedule_id,
    )
    from lib.platform_timetable import compile_timetable
    from lib.instance_roads import TONGZHOU
    from phase_check import replace_intersection_result_config
    from runtime.application import create_application
    from runtime.registration import road_fingerprint
    from test.fixtures.v2_acceptance import broadcast_results, send_tcp_inputs, tcp_channel

    assert paths.PLATFORM_ONLY and not TONGZHOU and not Lambdas.road_registry.records
    assert not any((Lambdas.device_to_location, Lambdas.boyan_device_to_location,
                    Lambdas.aibi_to_xinkongji, Lambdas.intersection_to_rid_lambda,
                    Lambdas.location_to_intersection_lambda, DQN_Select.Cross_Video,
                    global_control.intern_road_id, global_control.video_flow_road, global_control.video_road))
    assert not learning._configured_roads()
    assert not learning._configured_update_roads()
    assert runtime_experience_path() == paths.DATA_ROOT / "experience_pool/online_experience.json"
    assert selected_schedule_id("1700269") == "1"
    assert not permits_leading_zero("2702794")
    assert canonical_phase("2702736", "LL") == "LL"
    assert canonical_phase("2702736", "RL") == "RL"

    root = paths.DATA_ROOT
    defaults = RuntimeSettings().validate_core()
    assert not defaults.enable_config_sync and not defaults.enable_experience_pool_scheduler
    with patch.dict(os.environ, AITC_FLOW_ALLOCATOR_PILOT_ROADS="1700269,2702736"):
        assert not _target_road_ids()
        with platform_scope({"2702736"}):
            assert not _target_road_ids()
        with platform_scope({"2702736"}, dynamic_ids={"2702736"}):
            assert _target_road_ids() == {"2702736"}
    with TestCase().assertRaisesRegex(ValueError, "运行目录"):
        RuntimeSettings(runtime_output_dir=root.parent / "beijing").validate_core()
    app = create_application(logger=Mock(), settings=RuntimeSettings(
        core_only=True, llm_enabled=False, model_provider="disabled",
        runtime_data_dir=root / "history", runtime_output_dir=root / "output",
        prediction_data_dir=root / "prediction", control_snapshot_dir=root / "snapshot",
        enable_config_sync=False, enable_prediction_scheduler=False, enable_experience_pool_scheduler=False,
    ))
    pipeline = app.decision_pipeline
    admission = pipeline.admission
    assert not pipeline.run_once()
    assert not app.datahub.resolve_intersection_ids(DataKind.FLOW, {"jtll_ddbh": "110149"})
    roads = ["1700269", "2702736", "2702794", "1300271", "910005", "910006"]
    all_ids = roads + [str(920000 + n) for n in range(194)]
    cross = {r: {"phase": {"11": "LR", "12": "UD"}, "jtll_ddbh": {str(800001 + i): "L"},
                 "LaneNo": {d: {"1": "1B"} for d in "LRUD"}} for i, r in enumerate(all_ids)}
    programs = {r: {"4": {"phase": ["LR", "UD"], "min_pass_time": [20, 20],
                           "max_pass_time": [90, 90]}} for r in all_ids}
    plans = {r: {"4": [{"seqNo": 1, "stageNo": 11, "stageTime": 48},
                        {"seqNo": 2, "stageNo": 12, "stageTime": 35}]} for r in all_ids}
    with platform_scope(all_ids):
        assert all(requires_schedule(r) for r in all_ids)
        table = compile_timetable(plans, {r: {"1": {"00:00": "4_31"}} for r in all_ids})
    with config_store.transaction("test:platform"):
        write(paths.CONFIG_ROOT, "lib/cross_info.json", cross)
        write(paths.CONFIG_ROOT, "lib/road_info.json", programs)
        write(root, config_store.CONTROLLER, table)
    assert not pipeline.run_once()
    initial = {r: road_fingerprint(r, cross, programs, table, {}) for r in roads}
    admission.publish(1, roads, fingerprints=initial)
    assert not pipeline.run_once()
    assert all("独立安全边界" in admission.active.issues[r] for r in roads)
    static = {r: {"4": {"0": [20, 90], "1": [20, 90]}} for r in all_ids}
    replace_intersection_result_config(static)
    proofs = {r: road_fingerprint(r, cross, programs, table, static) for r in all_ids}
    for revision, scope in enumerate((roads, [], roads, all_ids), 2):
        admission.publish(revision, scope, fingerprints={r: proofs[r] for r in scope})
        if len(scope) == 200:
            with admission.activate():
                assert admission.active.registry.active_platform_ids == frozenset(all_ids)
            break
        frames = pipeline.run_once()
        assert set(app.datahub.lambdas.intersection_list) == set(scope)
        assert len(frames) == len(scope), (admission.active.issues, len(frames))
        assert {str(f["additional"]["tlLogic"]["id"]) for f in frames} == set(scope)
        assert all(str(f["additional"]["tlLogic"]["programID"]) == "4" for f in frames)
        assert len(app.datahub.lambdas.location_to_intersection_lambda) == len(scope)
        assert not app.datahub.resolve_intersection_ids(DataKind.FLOW, {"jtll_ddbh": "110149"})
        if scope:
            with tcp_channel(app) as client:
                send_tcp_inputs(app, client, [])
                _, received = broadcast_results(app, client, len(scope))
                assert received == frames
    print("platform_only: 0 -> 6 -> 0 -> 6, 200 registered")
