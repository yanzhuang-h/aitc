"""模拟走廊只进入对照旁路。应用装配、聚合、配时、校验及结果仓均用实际实现。"""

from datetime import datetime
from http.client import HTTPConnection
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from app import paths
from app.config import RuntimeSettings
from control.dispatch.scheduler import RegionScope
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
    def run_batch(self, *, enabled=True, missing=False, failure=False, check_http=False, unsafe=False, region=False):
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
                    if region:
                        observer = pipeline.green_wave_shadow
                        observer.region = RegionScope("local", "v1", tuple(MEMBERS), 30, enabled=True)
                        observer.scheduler.region = Mock(recommend=Mock(side_effect=self.region_advice))
                    controller = pipeline.green_wave_shadow.strategy
                    original = controller.recommend
                    returned, blocked = Event(), Event()

                    def unsafe_suggestion(*args, **kwargs):
                        # 如果正式链仍在等待策略，下面的事件就无法及时置位。
                        if not returned.wait(3):
                            blocked.set()
                        proposal = original(*args, **kwargs)
                        proposal["roads"]["1700125"]["stage_greens_seconds"] = [76, 0]
                        return proposal

                    with patch.object(controller, "recommend", wraps=original) as recommend:
                        if failure:
                            recommend.side_effect = RuntimeError("injected")
                        if unsafe:
                            recommend.side_effect = unsafe_suggestion
                        result = pipeline.run_once()
                        returned.set()
                        pipeline.green_wave_shadow.worker.join(timeout=3)
                        self.assertFalse(pipeline.green_wave_shadow.worker.is_alive())
                        self.assertFalse(blocked.is_set())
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
                if not enabled:
                    self.assertFalse(events)
                    return frames, permits, None
                event, = events
                if region:
                    observer.scheduler.region.recommend.assert_called_once()
                    combined, = [json.loads(c.args[1]) for c in logger.info.call_args_list
                                 if c.args[0] == "%s" and '"aitc.strategy_shadow"' in c.args[1]]
                    self.assertNotIn("region", event)
                    self.assertEqual(event["roads"].keys(), combined["roads"].keys())
                    for road, row in event["roads"].items():
                        self.assertNotIn("region_id", row)
                        self.assertEqual(combined["roads"][road], dict(row, region_id="local"))
                    event = combined
                self.assertTrue(event["read_only"])
                self.assertEqual(event["batch_id"], batch_id)
                self.assertEqual(event["decision_traces"], {r: decisions[r]["trace_id"] for r in MEMBERS})
                if check_http:
                    self.check_wave_query(app, logger, decisions["1700125"], missing)
                return frames, permits, event

    def check_wave_query(self, app, logger, decision, missing):
        when = datetime.fromtimestamp(decision["input_timestamp"], ZoneInfo("Asia/Shanghai"))
        body = dict(intent="query_round_green_wave", cross_id="1700125", batch_id=decision["batch_id"],
                    date=when.date().isoformat(), time=when.strftime("%H:%M:%S"))
        with TemporaryDirectory() as tmp, patch.dict(os.environ, AITC_DIAGNOSTIC_LOG_DIR=tmp):
            # 按真实输出顺序保存整批日志，影子事件和路口决策可能乱序。
            with (Path(tmp) / "server.log").open("w", encoding="utf-8") as stream:
                for call in logger.info.call_args_list:
                    if call.args[0] == "%s":
                        print("INFO", call.args[1], file=stream)
            app.http_server.port = 0
            app.http_server.start()
            conn = HTTPConnection(*app.http_server.address, timeout=10)
            try:
                conn.request("POST", "/api/agent/query", json.dumps(body), {"Content-Type": "application/json"})
                response = conn.getresponse()
                result = json.loads(response.read())
                self.assertEqual(response.status, 200, result.get("error"))
            finally:
                conn.close()
        self.assertEqual(result["status"], "ok")
        self.assertIn("只读", result["summary"])
        data = result["data"]
        self.assertEqual(data["batch_id"], decision["batch_id"])
        self.assertEqual(data["decision"]["trace_id"], decision["trace_id"])
        wave = data["green_wave"]
        if missing:
            self.assertEqual(wave["choice"], "retain_original_path")
            self.assertIn("1700125 灯态缺少反馈方案号", result["summary"])
        else:
            self.assertEqual(wave["choice"], "compare_green_wave")
            self.assertEqual(wave["original_s"], [42, 35])
            self.assertEqual(wave["proposed_s"], [42, 34])
            self.assertEqual(wave["green_start_s"], 20)
            self.assertEqual(wave["common_cycle_seconds"], 89)

    def test_read_only_http_query_uses_real_batch_and_road_trace(self):
        for missing in (False, True):
            with self.subTest(missing_feedback_program=missing):
                self.run_batch(missing=missing, check_http=True)

    def test_wave_evidence_rejects_conflicting_recommendation_or_publication(self):
        from agents.green_wave_evidence import lookup

        _, _, event = self.run_batch()
        road = "1700125"
        decision = {"trace_id": event["decision_traces"][road], "published": {
            "program": MEMBERS[road][0], "greens": [42, 35],
        }}
        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "server.log"
            for proposed, published, expected in (
                ([42, 34], [42, 35], "matched"), ([42, 33], [42, 35], "conflict"),
                ([42, 99], [42, 35], "conflict"), ([42, 34], [42, 34], "conflict"),
            ):
                with self.subTest(proposed=proposed, published=published):
                    event["roads"][road]["proposed_s"] = proposed
                    decision["published"]["greens"] = published
                    log.write_text(json.dumps(event))
                    audit = {}
                    detail = lookup(log, road, event["batch_id"], decision, audit)
                    self.assertEqual(audit["state"], expected)
                    self.assertEqual(detail is not None, expected == "matched")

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

    @staticmethod
    def region_advice(batch, scope, *, evaluated_at_ms):
        # 只模拟建议契约，验证双策略接入，不用溢出信号推测截流量。
        roads = {}
        for road in scope.members:
            candidate = batch["roads"][road]["candidate"]
            roads[road] = dict(program=candidate["program"], config_version=candidate["config_version"],
                               before={"stage_greens_seconds": [42, 35]}, stage_greens_seconds=[43, 34])
        return dict(batch_id=batch["batch_id"], region_id=scope.region_id, config_version=scope.config_version,
                    status="recommended", roads=roads, valid_until_ms=evaluated_at_ms + 2000)

    def test_dual_strategy_conflict_or_incomplete_feedback_does_not_change_results_or_permits(self):
        baseline = self.run_batch(enabled=False)[:2]
        for missing in (False, True):
            with self.subTest(missing=missing):
                frames, permits, event = self.run_batch(region=True, missing=missing)
                self.assertEqual((frames, permits), baseline)
                self.assertTrue(all(r["choice"] == "retain_original_path" for r in event["roads"].values()))
                wave_reasons = {row["reason"] for row in event["corridors"]["fixture"]["issues"]}
                region_reasons = {row["reason"] for row in event["region"]["issues"]}
                self.assertEqual(wave_reasons, {"feedback_program_missing" if missing else "strategy_conflict"})
                self.assertEqual(region_reasons, {"feedback_program_mismatch" if missing else "strategy_conflict"})

    def test_missing_feedback_program_blocks_entire_corridor(self):
        _, _, event = self.run_batch(missing=True)
        self.assertEqual(event["corridors"]["fixture"]["issues"],
                         [{"reason": "feedback_program_missing", "road": "1700125"}])
        self.assertTrue(all(r["choice"] == "retain_original_path" for r in event["roads"].values()))

    def test_unsafe_slow_proposal_does_not_block_publication_or_change_permissions(self):
        baseline = self.run_batch(enabled=False)
        frames, permits, event = self.run_batch(unsafe=True)
        self.assertEqual((frames, permits), baseline[:2])
        review = event["corridors"]["fixture"]
        self.assertEqual(review["safety"]["1700125"]["status"], "invalid")
        self.assertIn({"road": "1700125", "reason": "phase_1_out_of_bounds"}, review["issues"])
        self.assertTrue(all(r["choice"] == "retain_original_path" for r in event["roads"].values()))

    def test_wave_expiring_during_review_keeps_published_frames_and_permits(self):
        from safety.coordination import check_advice

        baseline = self.run_batch(enabled=False)[:2]

        def expire_during_check(*args, **kwargs):
            checked = check_advice(*args, **kwargs)
            clock.return_value = kwargs["expires"]
            return checked

        with (patch("control.dispatch.scheduler._now_ms", return_value=FIXED_TIME * 1000) as clock,
              patch("control.dispatch.coordination_shadow.check_advice", side_effect=expire_during_check)):
            frames, permits, event = self.run_batch()
        self.assertEqual((frames, permits), baseline)
        report = event["corridors"]["fixture"]
        self.assertLess(report["received_at_ms"], report["valid_until_ms"])
        self.assertEqual(event["as_of_ms"], report["valid_until_ms"])
        self.assertEqual(report["issues"], [{"reason": "recommendation_expired"}])
        self.assertTrue(all(r["choice"] == "retain_original_path" for r in event["roads"].values()))

    def test_failure_retains_original_results(self):
        baseline = self.run_batch(enabled=False)
        frames, permits, event = self.run_batch(failure=True)
        self.assertEqual((frames, permits), baseline[:2])
        self.assertEqual(event["corridors"]["fixture"]["issues"][0]["reason"], "strategy_error")
        self.assertTrue(all(r["choice"] == "retain_original_path" for r in event["roads"].values()))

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
