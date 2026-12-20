"""模拟走廊只进入对照旁路。应用装配、聚合、配时、校验及结果仓均用实际实现。"""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from app import paths
from app.config import RuntimeSettings
from datahub.classifier import DataKind
from lib.platform_timetable import compile_timetable
from test.fixtures.v2_acceptance import acceptance_application
from test.fixtures.v2_baseline_controller import FIXED_TIME, isolated_runtime, replay_config
from test.integration.test_decision_tracing import records


# 使用测试基线中的两个通州编号，方案、相位差和路段参数均为合成条件。
MEMBERS = {"1700452": ("1", "5", "U"), "1700125": ("5", "1", "UD")}


def corridor():
    return {
        "corridor_id": "fixture", "config_version": "v1", "enabled": True,
        "enabled_periods": [["08:00", "10:00"]],
        "roads": [
            dict(road_id=road, stage_index=0, phase="LR", clearance_seconds=12 + i, travel_seconds=i * 25)
            for i, road in enumerate(MEMBERS)
        ],
    }


def setup_programs(directory):
    states = replay_config("road_info")
    plans, schedules = {}, {}
    for road, (program, stage, phase) in MEMBERS.items():
        states[road] = {program: {
            "phase": ["LR", phase] + [0] * 8, "min_pass_time": [20, 20] + [0] * 8,
            "max_pass_time": [90, 90] + [0] * 8, "phase_weight": [0] * 10,
        }}
        plans[road] = {program: [
            dict(seqNo=1, stageNo="3", stageTime=42), dict(seqNo=2, stageNo=stage, stageTime=35),
        ]}
        schedules[road] = {"1": {"00:00": program + "_31"}}
    (directory / "road_info.json").write_text(json.dumps(states))
    table = directory / "controller_timetable.json"
    table.write_text(json.dumps(compile_timetable(plans, schedules)))
    return table


class GreenWaveShadowTests(TestCase):
    def run_batch(self, *, enabled=True, missing=False, failure=False):
        with isolated_runtime() as root:
            path = root / "corridor.json"
            path.write_text(json.dumps(corridor()))
            with (
                patch.object(paths, "CONTROLLER_TIMETABLE_PATH", setup_programs(root)),
                acceptance_application(green_wave_shadow_path=path if enabled else None) as (app, logger),
            ):
                pipeline = app.decision_pipeline
                for road, (program, _, _) in MEMBERS.items():
                    app.datahub.cache.add(DataKind.EXTEND, dict(
                        CrossId=road, time=(FIXED_TIME - 1) * 1000, curStageNo="3",
                        stagePlanNo="" if missing and road == "1700125" else program,
                    ), timestamp=FIXED_TIME - 1)
                for camera in ("110149", "110150", "110151", "110029", "110030", "110031", "110032"):
                    app.datahub.cache.add(DataKind.FLOW, {
                        "jtll_ddbh": camera, "ycsb_cdbh": "1", "ts": (FIXED_TIME - 2) * 1000, "ycsb_xsfx": "1B",
                    }, timestamp=FIXED_TIME - 1)
                if enabled:
                    controller = pipeline.green_wave_shadow.strategy
                    with patch.object(controller, "recommend", wraps=controller.recommend) as recommend:
                        if failure:
                            recommend.side_effect = RuntimeError("injected")
                        result = pipeline.run_once()
                        recommend.assert_called_once()
                else:
                    self.assertIsNone(app.datahub.coordination_inputs)
                    result = pipeline.run_once()
                frames, batch_id = pipeline.result_warehouse.snapshot_with_batch()
                self.assertEqual(result, frames)
                decisions = {r["intersection_id"]: r for r in records(logger)}
                permits = {}
                for road in MEMBERS:
                    permits[road] = pipeline.result_warehouse.flow_permission(road, batch_id)
                    self.assertEqual(decisions[road]["status"], "published")
                    self.assertEqual(decisions[road]["flow_dispatch"], permits[road])
                    self.assertEqual(permits[road]["checked_greens"], [42, 35])
                events = [json.loads(c.args[1]) for c in logger.info.call_args_list
                          if c.args[0] == "%s" and '"aitc.green_wave_shadow"' in c.args[1]]
                if failure:
                    self.assertTrue(any("corridor_review_failed" in c.args[0] and batch_id in c.args
                                        for c in logger.warning.call_args_list))
                if not enabled or failure:
                    self.assertFalse(events)
                    return frames, permits, None
                event, = events
                self.assertTrue(event["read_only"])
                self.assertEqual(event["batch_id"], batch_id)
                self.assertEqual(event["decision_traces"], {r: decisions[r]["trace_id"] for r in MEMBERS})
                return frames, permits, event

    def test_one_recommendation_after_publication_never_replaces_frames_or_permits(self):
        baseline = self.run_batch(enabled=False)
        frames, permits, event = self.run_batch()
        self.assertEqual((frames, permits), baseline[:2])
        report = event["corridors"]["fixture"]
        self.assertEqual(report["issues"], [])
        self.assertEqual(report["common_cycle_seconds"], 89)
        self.assertEqual(event["roads"]["1700125"]["original_s"], [42, 35])
        self.assertEqual(event["roads"]["1700125"]["proposed_s"], [42, 34])
        self.assertEqual(event["roads"]["1700125"]["green_start_s"], 20)

    def test_missing_feedback_program_blocks_entire_corridor(self):
        _, _, event = self.run_batch(missing=True)
        self.assertEqual(event["corridors"]["fixture"]["issues"],
                         [{"reason": "feedback_program_missing", "road": "1700125"}])
        self.assertTrue(all(r["choice"] == "retain_original_path" for r in event["roads"].values()))

    def test_failure_retains_original_results(self):
        baseline = self.run_batch(enabled=False)
        self.assertEqual(self.run_batch(failure=True), baseline)

    def test_observer_failure_does_not_interrupt_publication(self):
        baseline = self.run_batch(enabled=False)
        with patch("datahub.coordination_input.CorridorBatch.observe", side_effect=RuntimeError("injected")):
            frames, permits, event = self.run_batch()
        self.assertEqual((frames, permits), baseline[:2])
        self.assertTrue(event["corridors"]["fixture"]["issues"])
        self.assertTrue(all(r["choice"] == "retain_original_path" for r in event["roads"].values()))

    def test_invalid_disabled_and_unregistered_config_do_not_block_startup(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "corridor.json"
            with patch.dict(os.environ, AITC_GREEN_WAVE_SHADOW_PATH=str(path)):
                self.assertEqual(RuntimeSettings.from_environment().green_wave_shadow_path, path)
            unknown = corridor()
            unknown["roads"][0]["road_id"] = "unknown"
            for config in ("{", json.dumps(dict(corridor(), enabled=False)), json.dumps(unknown)):
                path.write_text(config)
                with acceptance_application(green_wave_shadow_path=path) as (app, _):
                    self.assertIsNone(app.datahub.coordination_inputs)
                    self.assertIsNone(app.decision_pipeline.green_wave_shadow)
