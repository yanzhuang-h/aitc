import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from lib.control_functions.global_processors.flow_control import process_flow_intersection
from lib.fine_turn_reference import approved_slot, fine_turn_roads, uses_fine_turn
from lib.road_groups import TONGZHOU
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

    def _partial_capacity_candidate(self, *, split):
        from lib.data_ANS.flow_allocator_shadow import select_pilot_schedule

        road = "1700125"
        layout = {"phase": {"1": "LR", "2": "UD", "3": "L", "4": "R"}, "Cycle": [[1, 2], [3, 4, 2]],
                  "LaneNo": {"L": {"1": "1B"}, "R": {"1": "1B", "2": "1B"},
                             "U": {"1": "1B"}, "D": {"1": "1B"}}}
        states = {"7": {"phase": ["L", "R", "UD"], "min_pass_time": [20]*3, "max_pass_time": [120]*3},
                  "8": {"phase": ["LR", "UD"], "min_pass_time": [20]*2, "max_pass_time": [120]*2}}
        tables = {"L": {"52": [0, 30], "101": [0, 90]}, "R": {"52": [0, 20, 0]},
                  "U": {"48": [0, 30]}, "D": {"40": [0, 30]}}
        flow = {self.now-100: {"pass": {d: [0, 12] for d in tables}}}
        cycle = [3]*40 + [4]*40 + [2]*40 if split else [1]*60 + [2]*40
        extend = {t: [{"CrossId": road, "curStageNo": cycle[i % len(cycle)]}]
                  for i, t in enumerate(range(int(self.now)-599, int(self.now)+1))}
        folder = self.enterContext(TemporaryDirectory())
        config, table, programs = (Path(folder)/name for name in ("cross.json", "table.json", "road.json"))
        config.write_text(json.dumps({road: layout}))
        table.write_text(json.dumps({road: tables}))
        programs.write_text(json.dumps({road: states}))
        self.enterContext(patch("lib.data_ANS.flow_time_allocator.ROAD_INFO_PATH", programs))
        self.enterContext(patch.dict(
            "os.environ", AITC_FLOW_ALLOCATOR_PILOT_MODE="new", AITC_FLOW_ALLOCATOR_PILOT_ROADS=road,
            AITC_FLOW_ALLOCATOR_SHADOW_ENABLED="1", AITC_FLOW_ALLOCATOR_SHADOW_TABLE=str(table),
            AITC_FLOW_ALLOCATOR_SHADOW_LOG_DIR=folder, AITC_FLOW_ALLOCATOR_SHADOW_CROSS_INFO=str(config),
        ))
        context = {}
        vector = select_pilot_schedule(road, [0]*10, flow, extend, coordinate_set=context)

        def decide(program):
            slot = {"program": program, "start": "00:00", "end": "24:00",
                    "phase_times": [60, 40] if program == "8" else [50, 30, 40],
                    "stage_numbers": ["1", "2"] if program == "8" else ["3", "4", "2"]}
            return process_flow_intersection(
                road, vector, states, 14, lambda _, program: program, lambda _: {},
                flow_evidence=context["platform_flow_evidence"], decision_timestamp=self.now,
                cold_start_phase_plan=context.get("cold_start_phase_plan"),
                observed_until={m: self.now+60 for m in tables}, resolved_timetable=(states, slot),
            )

        return vector, context, decide

    def test_partial_capacity_never_turns_unrelated_longest_time_into_stage_demand(self):
        vector, context, decide = self._partial_capacity_candidate(split=False)
        self.assertEqual(context["platform_flow_evidence"]["unverified_capacity_movements"], ["R"])
        self.assertEqual(vector[3], 101)
        plan, report = decide("8")
        self.assertEqual(plan[:2], [60, 48])
        self.assertEqual(report["fine_turn"]["unverified_capacity_movements"], ["R"])

    def test_program_switch_cannot_restore_unverified_borrowed_time_after_cold_start(self):
        vector, context, decide = self._partial_capacity_candidate(split=True)
        self.assertEqual(context["cold_start_phase_plan"]["base_direction_times"]["R"], 101)
        self.assertEqual(vector[3], 40)
        # 普通分配器路径（非方向底数）同样要满足这条安全约束。
        with patch("lib.control_functions.global_processors.flow_control.uses_fine_turn", return_value=False):
            matched, same_report = decide("7")
            self.assertEqual(matched[:3], [52, 40, 48])
            self.assertNotIn("unverified_capacity_reference", same_report)
            switched, switch_report = decide("8")
            self.assertEqual(switched[:2], [60, 48])
            self.assertEqual(switch_report["unverified_capacity_reference"], {"R": 60})

    def test_budget_varies_and_no_evidence_keeps_asymmetric_split(self):
        self.assertEqual(len(TONGZHOU), 99)
        self.assertEqual(set(fine_turn_roads()), TONGZHOU)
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

        def feedback(period, first_green):
            return {
                t: [{"CrossId": self.road, "time": t * 1000, "curStageNo": 5 if i % period < first_green else 8}]
                for i, t in enumerate(range(int(self.now) - 599, int(self.now) + 1))
            }

        def decide(vector, evidence):
            return process_flow_intersection(
                self.road, vector, {"3": state}, 14, lambda road, program: program, lambda _: {},
                flow_evidence=evidence, decision_timestamp=self.now,
                observed_until={m: self.now + 60 for m in ("U", "UTL", "L")},
                resolved_timetable=({"3": state}, slot),
            )

        regular, sparse = feedback(85, 50), feedback(600, 300)
        with TemporaryDirectory() as folder:
            config, table = Path(folder) / "cross.json", Path(folder) / "table.json"
            config.write_text(json.dumps({self.road: layout}))
            table.write_text(json.dumps({self.road: {"U": {"55": [0, 0, 10], "70": [0, 0, 20], "90": [0, 8, 0]},
                                                       "L": {"35": [0, 10]}}}))
            with patch.dict("os.environ", AITC_FLOW_ALLOCATOR_PILOT_MODE="new",
                            AITC_FLOW_ALLOCATOR_PILOT_ROADS=self.road, AITC_FLOW_ALLOCATOR_SHADOW_ENABLED="1",
                            AITC_FLOW_ALLOCATOR_SHADOW_TABLE=str(table), AITC_FLOW_ALLOCATOR_SHADOW_LOG_DIR=folder,
                            AITC_FLOW_ALLOCATOR_SHADOW_CROSS_INFO=str(config)):
                # 整窗覆盖有效，但只有一个周期时，缺经验的北左转不能触发冷启动。
                for demand, extend in ((16, regular), (17, regular), (16, sparse), (17, sparse)):
                    flow = {self.now - 300: {"pass": {"U": [0, 0, demand], "L": [0, 5]}}}
                    context = {}
                    vector = select_pilot_schedule(self.road, [0] * 10, flow, extend, coordinate_set=context)
                    self.assertEqual(vector[0], 70)
                    plan, report = decide(vector, context["platform_flow_evidence"])
                    trace = report["fine_turn"]
                    expected_issue = "insufficient_stable_stage_feedback" if extend is sparse else None
                    self.assertEqual(context["platform_flow_evidence"]["input_issue"], expected_issue)
                    self.assertIsNone(trace["input_issue"])
                    self.assertEqual(trace.get("cold_start_issue"), expected_issue)
                    if expected_issue:
                        for invalid in ({"experience_revision": None}, {"direction_vector": [0] * 10},
                                        {"input_issue": "stage_feedback_stuck_on_one_stage"}):
                            evidence = {**context["platform_flow_evidence"], **invalid}
                            rejected, _ = decide(vector, evidence)
                            self.assertEqual(rejected[:2], [50, 35])
                    self.assertEqual("U" in trace["matched_targets"], demand == 16)
                    self.assertEqual(trace["over_capacity_targets"], {"U": 70} if demand == 17 else {})
                    self.assertEqual(plan[:2], [70, 35])
                    self.assertEqual(report["flow_dispatch"]["checked_greens"], [70, 35])
                    self.assertEqual(trace["stage_reasons"][0], "方向经验" if demand == 16 else "超出经验容量，只加不减")

                context = {}
                flow = {self.now - 300: {"pass": {"U": [0, 0, 17], "L": [0, 5]}}}
                vector = select_pilot_schedule(self.road, [0] * 10, flow, {}, coordinate_set=context)
                evidence = context["platform_flow_evidence"]
                self.assertEqual(evidence["input_issue"], "runtime_input_quality_not_passed")
                self.assertEqual(vector, [0] * 10)
                self.assertEqual(decide(vector, evidence)[0][:2], [50, 35])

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
        self._assert_no_baseline_candidate(report)

    def _assert_no_baseline_candidate(self, report):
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

    def test_insufficient_feedback_keeps_current_experience_only(self):
        issue = "insufficient_stable_stage_feedback"
        idle = {"idle_seconds": 10, "service_floor_seconds": 30}
        service = {"phase_names": ["U", "L"], "stages": [idle, idle], "valid_until": self.now+20}
        plan, report = self.decide(hits={"U": 55}, input_issue=issue, service=service)
        self.assertEqual(plan[:2], [55, 35])
        self.assertEqual(report["fine_turn"]["stage_reasons"], ["方向经验", "缺经验守底数"])
        self.assertEqual(self.decide(input_issue=issue, service=service)[0][:2], [50, 35])
        # 这轮能使用已发布经验，仍不能反过来当作长期底数学习材料。
        self._assert_no_baseline_candidate(report)

    def test_evening_partial_observation_keeps_over_capacity_targets_across_sparse_round(self):
        # 1700269 调度 2 的晚峰切片，右侧缺测，南左转有需求但无经验。
        road = "1700269"
        states = {"10": {"phase": ["U", "LR", "D", "LR"], "min_pass_time": [20, 20, 20, 35],
                         "max_pass_time": [200] * 4}}
        slot = {"schedule_id": "2", "program": "10", "start": "16:30", "end": "20:00",
                "phase_times": [20, 38, 25, 47], "stage_numbers": ["1001", "1002", "1003", "1004"]}
        vector = [50, 72, 48, 0, 0, 0, 0, 0, 0, 0]
        now = timestamp("2026-12-15T17:55:50")
        flows = {"U": 214, "D": 144, "L": 61, "DTL": 81}
        evidence = {"direction_vector": vector, "movement_flows": flows, "experience_revision": "v1",
                    "over_capacity_green_times": {"U": 50, "D": 72, "L": 48},
                    "input_issue": "insufficient_stable_stage_feedback"}

        def decide():
            return process_flow_intersection(
                road, vector, states, 17, lambda _, program: program, lambda _: {},
                flow_evidence=evidence, decision_timestamp=now, observed_until={m: now + 60 for m in flows},
                resolved_timetable=(states, slot),
            )

        plan, report = decide()
        self.assertEqual((plan[:4], plan[-1]), ([50, 38, 72, 47], 10))
        self.assertEqual(report["flow_dispatch"]["mode"], "phase_service")
        self.assertEqual(report["fine_turn"]["matched_targets"], {})
        self.assertEqual(report["fine_turn"]["over_capacity_targets"], {"U": 50, "D": 72, "L": 48})
        for change in ({"experience_revision": None}, {"input_issue": "runtime_input_quality_not_passed"}):
            with patch.dict(evidence, change):
                fallback, audit = decide()
                self.assertEqual(fallback[:4], slot["phase_times"])
                self.assertEqual(audit["flow_dispatch"]["mode"], "reference")
        # 关掉方向底数后，同一份证据仍应触发普通策略的分时回退。
        with patch("lib.control_functions.global_processors.flow_control.uses_fine_turn", return_value=False):
            plan, report = decide()
            self.assertEqual(plan[:4], slot["phase_times"])
            self.assertEqual(report["timing_source"], "controller_period")

    def test_partial_over_capacity_still_requires_current_observations(self):
        issue = "insufficient_stable_stage_feedback"
        for reporting, expected in ((("L", "U"), [70, 35]), (("R", "U"), [50, 35])):
            plan, report = self.decide(("LR", "U"), limited={"L": 70}, reporting=reporting,
                                       flows={"L": 32, "U": 10}, input_issue=issue)
            self.assertEqual(plan[:2], expected)
            if "L" in reporting:
                self.assertEqual(report["flow_dispatch"]["mode"], "phase_service")
                self._check_partial_frame_expires(plan, report["flow_dispatch"])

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
            expanded = Path(temp) / "expanded.log"
            expanded.write_text("\n".join(row.replace(self.road, "1700035") for row in records))
            self.assertEqual(propose([expanded], min_days=2)["roads"]["1700035"], proposal["roads"][self.road])
            historical = Path(temp) / "historical.log"
            historical.write_text("\n".join(row.replace(self.road, "1300035") for row in records))
            self.assertEqual(propose([historical], min_days=2)["roads"], {})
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

    def test_all_tongzhou_roads_use_fine_turn(self):
        for scope in ("", "pilot", "invalid", "tongzhou"):
            with self.subTest(scope=scope), patch.dict("os.environ", AITC_FINE_TURN_SCOPE=scope,
                    AITC_FLOW_ALLOCATOR_PILOT_MODE="new", AITC_FLOW_ALLOCATOR_SHADOW_ENABLED="1",
                    AITC_FLOW_ALLOCATOR_PILOT_ROADS="", AITC_FLOW_ALLOCATOR_SHADOW_ROADS=""):
                self.assertEqual(set(fine_turn_roads()), TONGZHOU)
                self.assertEqual(set(filter(uses_fine_turn, TONGZHOU)), TONGZHOU)

    def test_scope_still_respects_allocator_and_district(self):
        with patch.dict("os.environ", AITC_FLOW_ALLOCATOR_PILOT_MODE="new",
                        AITC_FLOW_ALLOCATOR_PILOT_ROADS="1700035,1300035,2702794", AITC_FLOW_ALLOCATOR_SHADOW_ENABLED="1"):
            self.assertTrue(uses_fine_turn("1700035"))
            self.assertFalse(uses_fine_turn("1300035"))
            self.assertFalse(uses_fine_turn("1700344"))
            self.assertTrue(uses_fine_turn("2702794"))
            with patch.dict("os.environ", AITC_FLOW_ALLOCATOR_PILOT_MODE="legacy"):
                self.assertFalse(uses_fine_turn("1700035"))
                self.assertFalse(uses_fine_turn("2702794"))
            with patch.dict("os.environ", AITC_FLOW_ALLOCATOR_SHADOW_ENABLED="0"):
                self.assertFalse(uses_fine_turn("1700035"))
