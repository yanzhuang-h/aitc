"""缺测路口须有可核对的分时参考，逐车 FLOW 的有效零需求可继续采用。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from app import paths
from datahub import ResultSender, ResultWarehouse
from datahub.classifier import DataKind
from lib.control_functions.global_processors.flow_control import process_flow_intersection
from lib.platform_flow_coverage import (
    flow_dispatch_permission,
    flow_observed_until,
    missing_flow,
    sensor_layout_digest,
)
from phase_check import PeriodDispatchGuard
from test.fixtures.v2_acceptance import acceptance_application
from test.fixtures.v2_baseline_controller import FIXED_TIME, isolated_runtime
from test.integration.test_decision_tracing import records


ROAD = "1700035"
STATE = {"phase": ["LR", "U"], "min_pass_time": [20, 35], "max_pass_time": [100, 100]}
PERIOD = {"start": "07:00", "end": "09:00", "phase_times": [60, 42]}
REFERENCE = dict(STATE, controller_periods={"workday": [PERIOD]})


def frame(road=ROAD, greens=(60, 42), program=1):
    return {
        "additional": {
            "tlLogic": {"id": road, "programID": program, "phase": [{"duration": v} for v in greens]}
        }
    }


class PlatformFlowCoverageTests(TestCase):
    def setUp(self):
        # 这些用例自带分时参考，不能让外置运行快照覆盖测试输入。
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(paths, "CONTROLLER_TIMETABLE_PATH", root / "controller_timetable.json"))

    def test_camera_reporting_on_another_mapped_lane_distinguishes_zero_from_missing(self):
        config = {
            "jtll_ddbh": {"101": "L", "102": "R"},
            "LaneNo": {"L": {"1": "1B", "2": "1A", "3": "1C"}, "R": {"1": "1B", "2": "1A", "4": "unknown"}},
        }
        # 左转车道上没有过车，同一摄像机在其他已映射车道有上报。
        seen = {("101", "L", 3): FIXED_TIME - 0.25, ("102", "R", 1): FIXED_TIME - 2.5}
        proof = flow_observed_until(seen, 600, config, 10)
        self.assertEqual(missing_flow(["LR", "LRL"], proof, FIXED_TIME), ([], [], FIXED_TIME + 597.5))
        self.assertEqual(missing_flow(["LR"], proof, FIXED_TIME + 597.5)[0], ["R"])
        for camera, direction, lane in [("103", "R", 1), ("101", "R", 1), ("102", "R", 9), ("102", "R", 4)]:
            with self.subTest(camera=camera, direction=direction, lane=lane):
                incomplete = {("101", "L", 1): FIXED_TIME, (camera, direction, lane): FIXED_TIME}
                proof = flow_observed_until(incomplete, 600, config, 10)
                self.assertEqual(missing_flow(["LR"], proof, FIXED_TIME)[0], ["R"])
        for invalid in [None, [], {"jtll_ddbh": []}, {"LaneNo": {"R": []}}]:
            self.assertEqual(flow_observed_until(seen, 600, invalid, 10), {})
        config["jtll_ddbh"]["103"] = "R"
        self.assertEqual(
            missing_flow(["LR"], flow_observed_until(seen, 600, config, 10), FIXED_TIME)[0], ["R"]
        )

    def test_reported_approach_without_a_lane_for_the_selected_phase(self):
        # 固定历史缺口，避免运维补齐车道映射后，缺测分支失去覆盖。
        for road, program, phases, lanes, approach in [
            ("1700447", "2", ["D", "L"], {"D": {}, "L": {"1": "1A"}}, "D"),
            ("2706150", "1", ["UD", "LR"],
             {"U": {"1": "1B"}, "D": {"1": "1B"}, "L": {"1": "1A", "3": "1C"}, "R": {"1": "2A"}}, "L"),
        ]:
            with self.subTest(road=road):
                cameras = {str(i): direction for i, direction in enumerate(lanes, 1)}
                config = {"jtll_ddbh": cameras, "LaneNo": lanes}
                seen = {(camera, direction, 1): FIXED_TIME for camera, direction in cameras.items()}
                proof = flow_observed_until(seen, 600, config, 10)
                permit = flow_dispatch_permission(program, dict(STATE, phase=phases), proof, FIXED_TIME)
                self.assertEqual(permit["missing_approaches"], [approach])
                self.assertIn(approach, permit["unobservable_movements"])
                self.assertEqual(permit["mode"], "withheld")
                if approach == "L":
                    # 西进口左转可观测，仅在放行西左转的阶段有用。
                    self.assertEqual(missing_flow(["L"], proof, FIXED_TIME)[0], [])

    def test_restored_south_lane_allows_observed_flow_for_1700447(self):
        config = {"jtll_ddbh": {"900001": "D", "900002": "L"},
                  "LaneNo": {"D": {"1": "1B", "2": "1C"}, "L": {"1": "1A", "2": "1A"}}}
        state = dict(STATE, phase=["D", "L"], min_pass_time=[25, 25])
        seen = {("900001", "D", 1): FIXED_TIME, ("900002", "L", 1): FIXED_TIME}
        proof = flow_observed_until(seen, 600, config, 10)
        permit = flow_dispatch_permission("2", state, proof, FIXED_TIME)
        self.assertEqual(permit["missing_approaches"], [])
        self.assertEqual(permit["mode"], "observed_flow")

    def test_missing_flow_overrides_changed_direction_vector_and_never_uses_minimum_table(self):
        loader = Mock(side_effect=AssertionError("缺测不能进入合成时刻表"))
        vector = [45, 0, 25, 25, 0, 0, 0, 0, 0, 0]
        evidence = {"direction_vector": [22] * 10, "movement_flows": {"L": 12}}
        for config, expected in [
            (REFERENCE, [60, 42]),
            (STATE, None),
            (dict(STATE, controller_periods={"workday": [dict(PERIOD, start="09:30", end="10:00")]}), None),
            (
                dict(
                    STATE,
                    controller_periods={
                        "workday": [{"start": "07:00", "end": "09:00", "min_phase_times": [25, 40]}]
                    },
                ),
                None,
            ),
            (dict(STATE, controller_periods={"workday": [dict(PERIOD, phase_times=[60, 10])]}), None),
        ]:
            with self.subTest(config=config):
                plan, audit = process_flow_intersection(
                    ROAD,
                    vector.copy(),
                    {"1": config, "2": REFERENCE},
                    8,
                    lambda *_: "1",
                    loader,
                    flow_evidence=evidence,
                    decision_timestamp=FIXED_TIME,
                    observed_until={"L": FIXED_TIME + 600},
                )
                if expected:
                    self.assertEqual(plan, expected + [0] * 7 + [1])
                    self.assertEqual(audit["timing_source"], "controller_period")
                else:
                    self.assertIsNone(plan)
                    self.assertEqual(audit["flow_dispatch"]["mode"], "withheld")
                self.assertEqual(audit["flow_dispatch"]["missing_approaches"], ["R", "U"])
        loader.assert_not_called()

    def test_observed_zero_through_demand_keeps_the_healthy_candidate(self):
        vector = [50, 0, 28, 28] + [0] * 6
        evidence = {"direction_vector": vector, "movement_flows": {"U": 12, "L": 0, "R": 0}}
        observed = dict.fromkeys(["U", "L", "R"], FIXED_TIME + 600)

        def choose(config):
            return process_flow_intersection(
                ROAD,
                vector.copy(),
                {"1": config},
                8,
                lambda *_: "1",
                Mock(),
                flow_evidence=evidence,
                decision_timestamp=FIXED_TIME,
                observed_until=observed,
            )

        plan, audit = choose(REFERENCE)
        self.assertEqual(audit["flow_dispatch"]["mode"], "observed_flow")
        self.assertEqual(plan, [28, 50, 0, 0, 0, 0, 0, 0, 0, 1])
        self.assertEqual(plan, choose(STATE)[0])
        self.assertNotEqual(plan[:2], PERIOD["phase_times"])
        self.assertNotIn("reference_unavailable", audit)

    def test_sender_revokes_old_batch_and_reference_must_still_match(self):
        store, sock = ResultWarehouse(), Mock()
        guard = PeriodDispatchGuard(store.flow_permission)
        sender = ResultSender(frame_allowed=guard.allows)
        observed = {"L": FIXED_TIME + 15, "R": FIXED_TIME + 30, "U": FIXED_TIME + 45}
        permit = flow_dispatch_permission("1", STATE, observed, FIXED_TIME)
        cross = json.loads(Path("lib/cross_info.json").read_text())[ROAD]
        permit.update(flow_layout_sha256=sensor_layout_digest(cross), checked_greens=[60, 42])
        ref = flow_dispatch_permission("1", REFERENCE, {}, FIXED_TIME)
        payload = frame()
        live = {ROAD: {"1": REFERENCE}}
        static = {}
        with (
            patch("phase_check._load_road_info_config", return_value=live),
            patch("phase_check.get_intersection_result_config", return_value=static),
            patch("time.time", return_value=FIXED_TIME),
        ):
            store.replace([payload], batch_id="old", flow_permissions={ROAD: permit})
            old, batch = store.snapshot_with_batch()
            sender.send_batch([sock], old, batch_id=batch)
            self.assertEqual(sock.sendall.call_count, 1)
            store.withdraw_unobserved({ROAD: observed}, FIXED_TIME)
            self.assertIs(store.flow_permission(ROAD, batch), permit)
            self.assertEqual(store.snapshot(), old)
            store.replace([payload], batch_id="layout", flow_permissions={ROAD: permit})
            with patch("phase_check.load_json_cached", return_value={ROAD: dict(cross, LaneNo={})}):
                self.assertFalse(guard.allows(payload, "layout"))
            store.replace([payload], batch_id=batch, flow_permissions={ROAD: permit})
            self.assertFalse(guard.allows(payload, batch, checked_at=FIXED_TIME + 15))
            store.withdraw_unobserved({ROAD: {"L": FIXED_TIME + 600}}, FIXED_TIME)
            self.assertEqual(store.snapshot(), [])
            store.withdraw_unobserved({ROAD: observed}, FIXED_TIME)
            self.assertIsNone(store.flow_permission(ROAD, batch))
            store.replace([payload], batch_id="next", flow_permissions={ROAD: ref})
            reconnect = ResultSender(frame_allowed=PeriodDispatchGuard(store.flow_permission).allows)
            reconnect.send_batch([sock], old, batch_id=batch)
            sender.send_batch([sock], [payload], batch_id="next")
            self.assertEqual(sock.sendall.call_count, 2)
            self.assertFalse(guard.allows(payload, "next", checked_at=ref["valid_until"]))
            store.replace([payload], batch_id="after-gap", flow_permissions={ROAD: ref})
            self.assertFalse(guard.allows(payload, "after-gap", checked_at=FIXED_TIME + 86400))
            for tag, changed in [
                ("time", frame(greens=(59, 43))),
                ("plan", frame(program=2)),
                ("empty", frame(greens=(), program=0)),
            ]:
                store.replace([payload], batch_id=tag, flow_permissions={ROAD: ref})
                self.assertFalse(guard.allows(changed, tag))
            store.replace([payload], batch_id="limits", flow_permissions={ROAD: ref})
            static[ROAD] = {"1": {"0": [70, 100]}}
            self.assertFalse(guard.allows(payload, "limits"))

    def test_resend_checks_updated_bounds_and_withdrawal_during_validation(self):
        store, sock = ResultWarehouse(), Mock()
        guard = PeriodDispatchGuard(store.flow_permission)
        observed = dict.fromkeys(["L", "R", "U"], FIXED_TIME + 600)
        permit = flow_dispatch_permission("1", STATE, observed, FIXED_TIME)
        cross = json.loads(Path("lib/cross_info.json").read_text())[ROAD]
        permit.update(flow_layout_sha256=sensor_layout_digest(cross), checked_greens=[60, 42])
        live = {ROAD: {"1": STATE}}
        static = {}
        with (
            patch("phase_check._load_road_info_config", return_value=live),
            patch("phase_check.get_intersection_result_config", return_value=static),
            patch("time.time", return_value=FIXED_TIME),
        ):
            store.replace([frame()], batch_id="edited", flow_permissions={ROAD: permit})
            self.assertFalse(guard.allows(frame(greens=(59, 43)), "edited"))
            store.replace([frame()], batch_id="bounds", flow_permissions={ROAD: permit})
            static[ROAD] = {"1": {"0": [70, 100]}}
            self.assertFalse(guard.allows(frame(), "bounds"))
            # Nacos 更宽时也必须遵守 road_info 单独收紧的范围，上下限分别验证。
            static[ROAD] = {"1": {"0": [20, 100]}}
            for tag, tighter in [
                ("road_min", {"min_pass_time": [65, 35]}),
                ("road_max", {"max_pass_time": [55, 100]}),
            ]:
                with self.subTest(tag=tag):
                    live[ROAD]["1"] = dict(STATE, **tighter)
                    store.replace([frame()], batch_id=tag, flow_permissions={ROAD: permit})
                    self.assertFalse(guard.allows(frame(), tag))
            live[ROAD]["1"] = STATE
            static.clear()
            store.replace([frame()], batch_id="in-check", flow_permissions={ROAD: permit})

            def revoke(_path):
                store.withdraw_unobserved({ROAD: {}}, FIXED_TIME)
                return {ROAD: cross}

            with patch("phase_check.load_json_cached", side_effect=revoke):
                ResultSender(frame_allowed=guard.allows).send_batch([sock], [frame()], batch_id="in-check")
            sock.sendall.assert_not_called()
            ref = flow_dispatch_permission("1", REFERENCE, {}, FIXED_TIME)
            store.replace([frame()], batch_id="reference", flow_permissions={ROAD: ref})
            store.withdraw_unobserved({ROAD: {}}, FIXED_TIME)
            self.assertTrue(store.snapshot())
            # 即使新窗还没算完，当前配置已撤下的时段表也不能重发。
            self.assertFalse(guard.allows(frame(), "reference", checked_at=FIXED_TIME))
            live[ROAD]["1"] = REFERENCE
            store.replace([frame()], batch_id="valid-reference", flow_permissions={ROAD: ref})
            store.withdraw_unobserved({ROAD: {}}, FIXED_TIME)
            self.assertTrue(guard.allows(frame(), "valid-reference", checked_at=FIXED_TIME))
            store.withdraw_unobserved({ROAD: {}}, ref["valid_until"])
            self.assertEqual(store.snapshot(), [])
            store.replace([frame()], batch_id="removed", flow_permissions={ROAD: ref})
            store.withdraw_unobserved({}, FIXED_TIME)
            self.assertEqual(store.snapshot(), [])

    def test_real_pipeline_keeps_healthy_neighbor_and_drops_invalid_final_reference(self):
        states = json.loads((paths.PROJECT_ROOT / "lib" / "road_info.json").read_text(encoding="utf-8"))
        states[ROAD]["1"]["controller_periods"] = REFERENCE["controller_periods"]
        del states["2706150"], states["1700125"]

        config_path = Path(self.enterContext(TemporaryDirectory())) / "road_info.json"
        config_path.write_text(json.dumps(states), encoding="utf-8")
        with (
            isolated_runtime(),
            patch.object(paths, "ROAD_INFO_PATH", config_path),
            acceptance_application() as (app, logger),
        ):
            pipeline = app.decision_pipeline
            stream = app.datahub.watch_tongzhou_corridor([ROAD, "1700452", "1700125"], max_feedback_age_seconds=30)
            for camera in ["110128", "110149", "110150", "110151"]:
                app.datahub.cache.add(
                    DataKind.FLOW,
                    {"jtll_ddbh": camera, "ycsb_cdbh": "1", "ts": (FIXED_TIME - 2) * 1000, "ycsb_xsfx": "1B"},
                    timestamp=FIXED_TIME - 1,
                )
            from lib import Global_intersection_coordinate as control

            finalize = control.finalize_plan_values

            def check_floating(action, **kwargs):
                self.assertEqual(list(action[ROAD][:2]), [60, 42])
                self.assertIn("1700452", action)
                return finalize(action, **kwargs)

            with patch.object(control, "finalize_plan_values", side_effect=check_floating) as floating:
                plans = {r["additional"]["tlLogic"]["id"]: r for r in pipeline.run_once()}
                floating.assert_called_once()
            decisions = {row["intersection_id"]: row for row in records(logger)}
            snapshot = stream.read(decisions[ROAD]["batch_id"])
            candidate = snapshot["roads"][ROAD]["candidate"]
            self.assertEqual([s["green_s"] for s in candidate["stages"]], [60, 42])
            self.assertEqual(snapshot["roads"]["1700452"]["candidate"]["mode"], "observed_flow")
            self.assertIsNone(snapshot["roads"]["1700125"]["candidate"])
            reference = decisions[ROAD]
            self.assertEqual(reference["status"], "published", reference["fallback_reason"])
            self.assertEqual(reference["flow_dispatch"]["mode"], "reference")
            self.assertEqual(
                plans[ROAD]["additional"]["tlLogic"]["phase"], frame()["additional"]["tlLogic"]["phase"]
            )
            self.assertIn("1700452", plans)
            for road in ("2706150", "1700125"):
                self.assertNotIn(road, plans)
                self.assertIn("flow_program_not_verified", decisions[road]["fallback_reason"])
            self.assertEqual(decisions["1700452"]["flow_dispatch"]["mode"], "observed_flow")
            original = pipeline.select_data_to_send

            def changed(road, *args):
                payload = original(road, *args)
                if road == "1700452":
                    payload["additional"]["tlLogic"] = ["malformed"]
                    return payload
                if road == ROAD:
                    payload["additional"]["tlLogic"]["phase"][0]["duration"] += 1
                return payload

            with patch.object(pipeline, "select_data_to_send", side_effect=changed):
                pipeline.run_once()
            result_ids = {r["additional"]["tlLogic"]["id"] for r in pipeline.result_warehouse.snapshot()}
            self.assertNotIn(ROAD, result_ids)
            self.assertNotIn("1700452", result_ids)
            self.assertIn("1300068", result_ids)
            malformed = [r for r in records(logger) if r["intersection_id"] == "1700452"][-1]
            self.assertEqual(malformed["status"], "withheld")
            self.assertIn("invalid_flow_frame", malformed["fallback_reason"])
            trace = [r for r in records(logger) if r["intersection_id"] == ROAD][-1]
            self.assertEqual(trace["status"], "withheld")
            self.assertIn("formatted_greens_differ_from_controller_reference", trace["fallback_reason"])
            self.assertIsNone(trace["final_signal_plan"])

    def test_floating_override_publishes_configured_timing(self):
        states = json.loads((paths.PROJECT_ROOT / "lib" / "road_info.json").read_text(encoding="utf-8"))
        states[ROAD]["1"]["controller_periods"] = REFERENCE["controller_periods"]
        del states["2706150"], states["1700125"]
        config_path = Path(self.enterContext(TemporaryDirectory())) / "road_info.json"
        config_path.write_text(json.dumps(states), encoding="utf-8")
        with (
            isolated_runtime(),
            patch.object(paths, "ROAD_INFO_PATH", config_path),
            acceptance_application() as (app, logger),
        ):
            pipeline = app.decision_pipeline
            app.datahub.watch_tongzhou_corridor([ROAD, "1700452", "1700125"], max_feedback_age_seconds=30)
            for camera in ["110128", "110149", "110150", "110151"]:
                app.datahub.cache.add(
                    DataKind.FLOW,
                    {"jtll_ddbh": camera, "ycsb_cdbh": "1", "ts": (FIXED_TIME - 2) * 1000, "ycsb_xsfx": "1B"},
                    timestamp=FIXED_TIME - 1,
                )
            from lib import Global_intersection_coordinate as control

            finalize = control.finalize_plan_values

            def floating(action, **kwargs):
                plans, report = finalize(action, **kwargs)
                plans[ROAD] = [63, 42] + [0] * 7 + [1]
                return plans, report

            with patch.object(control, "finalize_plan_values", side_effect=floating):
                plans = {r["additional"]["tlLogic"]["id"]: r for r in pipeline.run_once()}
            decisions = {row["intersection_id"]: row for row in records(logger)}
            published = decisions[ROAD]
            self.assertEqual(published["status"], "published", published["fallback_reason"])
            self.assertEqual(published["flow_dispatch"]["mode"], "configured")
            self.assertEqual(published["flow_dispatch"]["configured_reason"], "floating_value")
            self.assertEqual(published["flow_dispatch"]["baseline_greens"], [60, 42])
            self.assertEqual(
                [stage["duration"] for stage in plans[ROAD]["additional"]["tlLogic"]["phase"]], [63, 42]
            )
