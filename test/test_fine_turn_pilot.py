import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from lib.control_functions.global_processors.flow_control import process_flow_intersection
from lib.fine_turn_reference import PILOT_ROADS, approved_slot
from tools.fine_turn_candidates import propose
from phase_check import select_flow_frame
from lib.platform_flow_coverage import sensor_layout_digest
from lib import platform_timetable
from test.test_controller_timetable import timestamp


class FineTurnPilotTests(TestCase):
    now = timestamp("2026-12-08T14:42")
    road = "1700344"

    def decide(self, phases=("U", "L"), base=(50, 35), *, hits=None, limited=None, flows=None, input_issue=None,
               reporting=("U", "L"), service=None, state=None, allow_phase_adjustment=True, **slot_fields):
        self.config = {"phase": list(phases), "min_pass_time": [25] * len(phases),
                       "max_pass_time": [100] * len(phases), **(state or {})}
        self.slot = {"program": "3", "start": "09:30", "end": "16:30", "phase_times": list(base),
                     "stage_numbers": [str(i+1) for i in range(len(phases))], **slot_fields}
        observed = {m: self.now+60 for m in reporting}
        evidence = {"direction_vector": [1]*10, "matched_green_times": hits or {},
                    "over_capacity_green_times": limited or {}, "input_issue": input_issue,
                    "movement_flows": flows if flows is not None else {m: 12 for m in reporting},
                    "experience_revision": "v1", "phase_service": service}
        return process_flow_intersection(self.road, [1]*10, {"3": self.config}, 14,
                                         lambda road, program: program, lambda _: {},
                                         flow_evidence=evidence, observed_until=observed, allow_phase_adjustment=allow_phase_adjustment,
                                         decision_timestamp=self.now, resolved_timetable=({"3": self.config}, self.slot))

    def test_budget_varies_and_no_evidence_keeps_asymmetric_split(self):
        self.assertEqual(len(PILOT_ROADS), 6)
        plan, report = self.decide(hits={"U": 55, "L": 45})
        self.assertEqual(plan[:2], [55, 45])
        trace = report["fine_turn"]
        self.assertEqual((trace["above_minimum"]["U"], trace["above_minimum"]["L"]), (25, 10))
        self.assertEqual(trace["matched_targets"], {"U": 55, "L": 45})
        self.assertEqual(self.decide()[0][:2], [50, 35])

    def test_capacity_limit_is_not_a_threshold_hit_or_missing_table(self):
        from lib.data_ANS.flow_allocator_shadow import select_pilot_schedule

        layout = {"phase": {"5": "U", "8": "L"}, "Cycle": [[5, 8]],
                  "LaneNo": {"U": {"1": "1A", "2": "1B"}, "L": {"1": "1B", "2": "1C"}}}
        state = {"phase": ["U", "L"], "min_pass_time": [25, 25], "max_pass_time": [100, 100]}
        slot = {"program": "3", "start": "09:30", "end": "16:30",
                "phase_times": [50, 35], "stage_numbers": ["5", "8"]}
        extend = {self.now - 599 + i: [{"CrossId": self.road, "time": (self.now - 599 + i) * 1000,
                                      "curStageNo": 5 if i % 85 < 50 else 8}] for i in range(600)}
        with TemporaryDirectory() as folder:
            config, table = Path(folder) / "cross.json", Path(folder) / "table.json"
            config.write_text(json.dumps({self.road: layout}))
            table.write_text(json.dumps({self.road: {"U": {"55": [0, 0, 10], "70": [0, 0, 20], "90": [0, 8, 0]},
                                                       "L": {"35": [0, 10]}}}))
            with patch.dict("os.environ", AITC_FLOW_ALLOCATOR_PILOT_MODE="new",
                            AITC_FLOW_ALLOCATOR_PILOT_ROADS=self.road, AITC_FLOW_ALLOCATOR_SHADOW_ENABLED="1",
                            AITC_FLOW_ALLOCATOR_SHADOW_TABLE=str(table), AITC_FLOW_ALLOCATOR_SHADOW_LOG_DIR=folder,
                            AITC_FLOW_ALLOCATOR_SHADOW_CROSS_INFO=str(config)):
                for demand in (16, 17):
                    flow = {self.now - 300: {"pass": {"U": [0, 0, demand], "L": [0, 5]}}}
                    context = {}
                    vector = select_pilot_schedule(self.road, [0] * 10, flow, extend, coordinate_set=context)
                    self.assertEqual(vector[0], 70)
                    plan, report = process_flow_intersection(
                        self.road, vector, {"3": state}, 14, lambda road, program: program, lambda _: {},
                        flow_evidence=context["platform_flow_evidence"], decision_timestamp=self.now,
                        observed_until={m: self.now + 60 for m in ("U", "UTL", "L")},
                        resolved_timetable=({"3": state}, slot),
                    )
                    trace = report["fine_turn"]
                    self.assertEqual("U" in trace["matched_targets"], demand == 16)
                    self.assertEqual(trace["over_capacity_targets"], {"U": 70} if demand == 17 else {})
                    self.assertEqual(plan[:2], [70, 35])
                    self.assertEqual(report["flow_dispatch"]["checked_greens"], [70, 35])
                    self.assertEqual(trace["stage_reasons"][0], "方向经验" if demand == 16 else "超出经验容量，只加不减")

    def test_over_capacity_respects_baseline_observation_and_timing_guards(self):
        for kwargs, expected in (
            ({"limited": {"U": 40}}, [50, 35]),
            ({"limited": {"U": 110}}, [100, 35]),
            ({"limited": {"U": 70}, "fixed_only": True}, [50, 35]),
            ({"limited": {"U": 70}, "allow_phase_adjustment": False}, [50, 35]),
            ({"limited": {"U": 70}, "reporting": ("L",), "flows": {"U": 17}}, [50, 35]),
            ({"limited": {"U": 70}, "input_issue": "runtime_input_quality_not_passed"}, [50, 35]),
            ({"limited": {"U": 70}, "flows": {"U": 0}}, [50, 35]),
        ):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self.decide(**kwargs)[0][:2], expected)
        row = {"start": "09:30", "end": "16:30", "max_total_green": 90}
        plan, report = self.decide(limited={"U": 70}, state={"controller_periods": {"workday": [row]}})
        self.assertEqual(plan[:2], [50, 35])
        self.assertEqual(report["fine_turn"]["stage_reasons"][0], "整轮约束守底数")
        self.assertEqual(self.decide(("LR", "U", "LR", "U"), (60, 30, 40, 30),
                                     limited={"U": 85})[0][:4], [60, 30, 40, 30])

    def test_shared_over_capacity_uses_larger_target_and_expires_as_partial_evidence(self):
        for hit, limited, expected in ((26, 40, 50), (60, 70, 70), (80, 70, 80)):
            plan, report = self.decide(("LR", "U"), hits={"L": hit}, limited={"R": limited},
                                       reporting=("L", "R", "U"))
            self.assertEqual(plan[:2], [expected, 35])
            self.assertEqual(report["fine_turn"]["matched_targets"], {"L": hit})
        plan, report = self.decide(("LR", "U"), limited={"L": 70}, reporting=("L", "U"))
        self.assertEqual(plan[:2], [70, 35])
        permit = report["flow_dispatch"]
        self.assertEqual(permit["mode"], "phase_service")
        self.assertEqual(permit["valid_until"], self.now + 60)
        self.assertEqual(permit["baseline_greens"], [50, 35])
        self.assertEqual(permit["checked_greens"], [70, 35])
        self._check_partial_frame_expires(plan, permit)

    def test_over_capacity_is_not_learned_as_a_matched_baseline(self):
        plan, report = self.decide(("LR", "U"), hits={"R": 60}, limited={"L": 70},
                                   reporting=("L", "R", "U"))
        self.assertEqual(plan[:2], [70, 35])
        self.assertEqual(report["fine_turn"]["stage_reasons"][0], "超出经验容量，只加不减")
        with TemporaryDirectory() as temp:
            log = Path(temp) / "server.log"
            report["fine_turn"]["source_signature"] = "config-test"
            with log.open("w") as stream:
                for day in ("08", "09"):
                    report["fine_turn"]["observed_at"] = f"2026-12-{day}T14:42:00+08:00"
                    stream.write("flow_control " + json.dumps({**report, "batch_id": day}) + "\n")
            self.assertEqual(propose([log], min_days=2)["roads"], {})

    def test_cold_feedback_and_experience_each_apply_once(self):
        idle = {"idle_seconds": 10, "service_floor_seconds": 30}
        service = {"phase_names": ["U", "L"], "stages": [idle, idle], "valid_until": self.now+20}
        plan, report = self.decide(hits={"U": 55}, service=service)
        self.assertEqual(plan[:2], [55, 32])
        self.assertEqual(report["fine_turn"]["stage_reasons"], ["方向经验", "冷启动阶段反馈"])
        self.assertEqual(report["flow_dispatch"]["baseline_greens"], [55, 35])

    def test_missing_peer_protected_and_expiry_revalidates_original_table(self):
        plan, report = self.decide(("LR", "U"), hits={"L": 26, "U": 49}, reporting=("L", "U"))
        self.assertEqual(plan[:2], [50, 49])
        permit = report["flow_dispatch"]
        self.assertEqual(permit["baseline_greens"], [50, 35])
        self.assertEqual(permit["mode"], "phase_service")
        self._check_partial_frame_expires(plan, permit)

    def _check_partial_frame_expires(self, plan, permit):
        batch = {**permit, "flow_layout_sha256": sensor_layout_digest({})}
        frame = {"id": self.road, "programID": 3, "phase": [{"duration": v} for v in plan[:2]]}
        states = {"3": self.config}
        with patch("phase_check.resolve_timetable", return_value=(states, self.slot)), \
             patch("phase_check.load_json_cached", return_value={self.road: {}}):
            kept, _ = select_flow_frame(self.road, frame, batch, self.now, states=states)
            self.assertIs(kept, frame)
            fallback, _ = select_flow_frame(self.road, frame, batch, self.now+61, states=states)
            self.assertEqual([p["duration"] for p in fallback["phase"]], [50, 35])

    def test_missing_repeated_zero_fixed_and_cap(self):
        plan, report = self.decide(reporting=(), hits={"U": 99})
        self.assertEqual((plan[:2], report["flow_dispatch"]["mode"]), ([50, 35], "reference"))
        self.assertEqual(self.decide(("LR","U","LR","U"), (60,30,40,30), hits={"U": 85})[0][:4],
                         [60,30,40,30])
        self.assertEqual(self.decide(("U","U","L"), (0,50,35), reporting=(),
                                    state={"_skip_first_stage": True})[0][:3], [0,50,35])
        self.assertEqual(self.decide(hits={"U":95}, fixed_only=True)[0][:2], [50,35])
        row = {"start":"09:30","end":"16:30","max_total_green":90}
        self.assertEqual(self.decide(hits={"U":75}, state={"controller_periods":{"workday":[row]}})[0][:2],
                         [50,35])

    def test_candidate_counts_dates_and_only_approved_matching_window_is_consumed(self):
        plan, report = self.decide(hits={"U": 56})
        trace = report["fine_turn"]
        trace["source_signature"] = "config-v1"
        with TemporaryDirectory() as temp:
            log = Path(temp) / "server.log"
            records = []
            for day, minute in ((8, 42), (8, 43), (9, 41)):
                trace.update(observed_at=f"2026-12-{day:02d}T14:{minute}:00+08:00",
                             sample_bucket=f"2026-12-{day:02d}T14:30:00+08:00")
                records.append("flow_control " + json.dumps({**report, "batch_id": f"{day}-{minute}"}))
            log.write_text("\n".join(records))
            with log.open("a") as f:
                f.write("\nflow_control {truncated")
            proposal = propose([log, log], min_days=2)
            self.assertEqual(propose([log], min_days=3)["roads"], {})
            self.assertEqual(proposal["malformed_records"], 2)
            item = proposal["roads"][self.road]["config-v1"]["14:30"]
            self.assertEqual(item["phase_times"], [56,35])
            self.assertEqual(item["days_per_stage"], {"0":2})
            profile = Path(temp) / "reviewed.json"
            def read(key="config-v1", minute="14:42"):
                with patch.dict("os.environ", AITC_APPROVED_FINE_TURN_PATH=str(profile)):
                    return approved_slot(self.road, self.slot, minute, key, [25,25], [100,100],
                                         self.slot, "off_peak")
            profile.write_text(json.dumps(proposal))
            self.assertEqual(read()["phase_times"], [50,35])
            proposal["status"] = "approved"
            profile.write_text(json.dumps(proposal))
            self.assertEqual(read()["phase_times"], [56,35])
            self.assertEqual((read()["start"], read()["end"]), ("14:30","15:00"))
            self.assertEqual(read("new-config")["phase_times"], [50,35])
            self.assertEqual(read(minute="15:00")["phase_times"], [50,35])
            item["phase_times"][0] = 999
            profile.write_text(json.dumps(proposal))
            self.assertIn("baseline_issue", read())

    def test_published_baseline_matches_stage_layout_and_expires_at_half_hour(self):
        self.decide()
        slot = {**self.slot, "schedule_id": "1"}
        snapshot = {"roads": {self.road: [slot]}}
        cross = {self.road: {"phase": {"1": "U", "2": "L"}, "LaneNo": {}}}
        states = {"3": self.config}
        def load(path):
            return snapshot if path == platform_timetable.paths.CONTROLLER_TIMETABLE_PATH else cross
        def run(now):
            return process_flow_intersection(self.road, [0]*10, states, 14, lambda road, program: program,
                                             lambda _: {}, decision_timestamp=now, observed_until={})
        with TemporaryDirectory() as tmp, patch.object(platform_timetable, "load_json_cached", side_effect=load):
            _, before = run(self.now)
            sig = before["fine_turn"]["source_signature"]
            profile = Path(tmp) / "approved.json"
            profile.write_text(json.dumps({"status":"approved", "version":"reviewed-1",
                                           "roads":{self.road:{sig:{"14:30":{"phase_times":[55,36]}}}}}))
            with patch.dict("os.environ", AITC_APPROVED_FINE_TURN_PATH=str(profile)):
                candidate, report = run(self.now)
                self.assertEqual(candidate[:2], [55,36])
                self.assertEqual(report["fine_turn"]["baseline_version"], "reviewed-1")
                permit = report["flow_dispatch"]
                frame = {"id":self.road, "programID":3, "phase":[{"duration":v} for v in candidate[:2]]}
                self.assertIs(select_flow_frame(self.road, frame, permit, self.now, states=states)[0], frame)
                end = timestamp("2026-12-08T15:00")
                with self.assertRaises(ValueError):
                    select_flow_frame(self.road, frame, permit, end, states=states)
                self.assertEqual(run(end)[0][:2], [50,35])
                cross[self.road]["LaneNo"] = {"U":{"2":"1A"}}
                self.assertEqual(run(self.now)[0][:2], [50,35])

    def test_legacy_allocator_leaves_pilot_off(self):
        with patch.dict("os.environ", AITC_FLOW_ALLOCATOR_PILOT_MODE="legacy"):
            _, report = self.decide()
        self.assertNotIn("fine_turn", report)

    def test_coordination_and_zero_placeholder(self):
        plan, proof = self.decide(hits={"U":80}, allow_phase_adjustment=False)
        self.assertEqual(plan[:2], [50,35])
        self.assertEqual(proof["flow_dispatch"]["checked_greens"], [50,35])
        plan, _ = self.decide(("U","U","L"), (0,50,35), hits={"U":80},
                              state={"_skip_first_stage": True})
        self.assertEqual(plan[:3], [0,80,35])

    def test_offline_road_has_no_live_pilot(self):
        from lib import fine_turn_reference as pilots
        self.assertFalse(pilots.uses_fine_turn("2702794"))
        with patch.object(pilots, "LIVE_PILOT_ROADS", pilots.PILOT_ROADS):
            self.assertTrue(pilots.uses_fine_turn("2702794"))
