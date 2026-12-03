"""Run real input aggregators and the online selector against time-stamped lane observations."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

import Lambdas
from datahub.cache_processor import process_extend_data, process_flow_data, process_queue_data
from lib.DQN_Select import DQN_select
from lib.data_ANS import flow_allocator_shadow as shadow
from lib.data_ANS.flow_time_allocator import allocate_from_runtime_data


ROAD = "1700240"
START = 1795734000
CAMERAS = {"110192": "U", "110190": "D", "110191": "L", "110189": "R"}
FIRST, SECOND, LIVE = 6, 62, 112
ENDS = (37, 89)


class PhaseServiceTest(TestCase):
    def setUp(self):
        self.config = {"phase": {"1": "UD", "2": "LR", "3": "D"}, "Cycle": [[1, 2]],
                       "jtll_ddbh": CAMERAS, "LaneNo": {d: {"1": "1B"} for d in "UDLR"}}
        self.flow, self.queue, self.extend = [], [], []
        stages = [2] * FIRST + [1] * 32 + [2] * 24 + [1] * 28 + [2] * 22 + [1] * 7
        for offset, stage in enumerate(stages):
            second = START + offset
            self.extend.append((float(second), {"CrossId": ROAD, "time": second * 1000,
                                               "curStageNo": str(stage), "curStageRemainLen": "0"}))
        self.now = START + len(stages) - 1
        self.overflow = {}
        self.passes("U", FIRST + 4, SECOND + 5, LIVE + 2)
        self.passes("D", FIRST + 8, SECOND + 10, LIVE + 3)

    def passes(self, approach, *offsets, lane=1):
        camera = next(k for k, value in CAMERAS.items() if value == approach)
        self.flow.extend({"jtll_ddbh": camera, "ycsb_cdbh": lane, "ts": (START + t) * 1000}
                         for t in offsets)

    def queued(self, approach, offset, length, lane=1, **fields):
        camera = next(k for k, value in CAMERAS.items() if value == approach)
        row = {"ycsb_cdbh": lane, "queue": length, "all": 2, **fields}
        self.queue.append({"jtll_ddbh": camera, "start_time": (START + offset) * 1000, "car_nums": [row]})

    def terminal_traffic(self, **fields):
        for direction in "UD":
            for end in ENDS:
                self.passes(direction, end - 6, end - 1)
                self.queued(direction, end - 1, 3 if direction == "U" else 0, **fields)
            self.queued(direction, LIVE + 3, 4 if direction == "U" else 0, **fields)

    def maps(self):
        _, flow = process_flow_data(self.flow, Lambdas, window_seconds=600, as_of=self.now)
        _, queue = process_queue_data(self.queue, Lambdas)
        extend = process_extend_data(self.extend, Lambdas)
        return flow[ROAD], queue[ROAD], extend[ROAD]

    def evidence(self):
        flow, queue, extend = self.maps()
        result = allocate_from_runtime_data(
            ROAD, flow, extend, experience_table={}, cross_info={ROAD: self.config}, road_info={},
            phase_service_inputs={"as_of": self.now, "queue_map": queue, "overflow_map": self.overflow})
        return result.get("phase_service")

    def test_two_cycles_all_lanes_use_smallest_tail_and_longest_served_floor(self):
        phase = self.evidence()
        self.assertEqual(phase["phase_names"], ["UD", "LR"])
        self.assertEqual(phase["stages"][0], {"stage_seconds": 32, "idle_seconds": 7, "service_floor_seconds": 21,
                                              "residual_queue": False, "receiving_clear": False})
        self.assertEqual(phase["stages"][1]["idle_seconds"], 0)
        self.assertEqual(phase["valid_until"], self.now + 50)  # shorter of the two actual cycles

    def test_shrink_lives_one_observed_cycle_but_reusing_stale_extend_cannot_renew_it(self):
        source = self.now
        first = self.evidence()
        self.assertEqual(first["valid_until"], source + 50)
        self.now += 22
        self.assertEqual(self.evidence()["valid_until"], first["valid_until"])
        self.now = source + 30
        self.assertIsNone(self.evidence())

    def test_queue_only_discharge_requires_two_observed_releases_and_current_downstream_clear(self):
        self.flow.clear()
        for start, end in zip((FIRST, SECOND), ENDS):
            self.queued("U", start + 1, 8, downstream_blocked=False)
            self.queued("U", end, 3, downstream_blocked=False)
        self.queued("U", LIVE + 2, 4, downstream_blocked=False)
        service = self.evidence()
        self.assertEqual(service["stage_numbers"], ["1", "2"])
        stage = service["stages"][0]
        self.assertFalse(stage["receiving_clear"])
        self.assertEqual(stage["queue_discharge_until"], {"U": START + LIVE + 2 + 30})
        self.queued("D", LIVE + 2, 1, downstream_blocked=True)
        self.assertNotIn("queue_discharge_until", self.evidence()["stages"][0])
        self.queue.pop()
        self.queue.pop(0)  # 第一轮没有队列消退证据。
        self.assertNotIn("queue_discharge_until", self.evidence()["stages"][0])

    def test_queue_and_downstream_expire_before_spare_green(self):
        self.terminal_traffic(downstream_blocked=False)
        evidence = self.evidence()
        self.assertTrue(evidence["stages"][0]["receiving_clear"])
        self.assertEqual(evidence["valid_until"], START + LIVE + 2 + 30)
        self.now = evidence["valid_until"]
        self.assertFalse(self.evidence()["stages"][0]["receiving_clear"])

    def test_silent_required_lane_missing_camera_and_unrelated_lane_do_not_support_shrinking(self):
        self.config["LaneNo"]["U"]["2"] = "1B"
        self.passes("U", FIRST + 1, SECOND + 2, LIVE + 2, lane=3)
        self.assertEqual(self.evidence()["stages"][0]["idle_seconds"], 0)
        self.passes("U", FIRST + 1, SECOND + 6, LIVE + 1, lane=2)
        self.assertEqual(self.evidence()["stages"][0]["idle_seconds"], 7)
        self.config["jtll_ddbh"] = {**CAMERAS, "extra-camera": "D"}
        self.assertEqual(self.evidence()["stages"][0]["idle_seconds"], 0)
        self.config["jtll_ddbh"] = {k: d for k, d in CAMERAS.items() if d != "D"}
        self.assertEqual(self.evidence()["stages"][0]["idle_seconds"], 0)

    def test_later_same_lane_or_explicit_empty_report_brackets_the_tail(self):
        self.flow = [p for p in self.flow if p["ts"] < (START + LIVE) * 1000]
        self.queued("L", ENDS[-1], 0)
        self.assertEqual(self.evidence()["stages"][0]["idle_seconds"], 0)
        for approach in "UD":
            for end in ENDS:
                self.queued(approach, end, 0)
        self.assertEqual(self.evidence()["stages"][0]["idle_seconds"], 7)
        self.flow.clear()
        self.assertEqual(self.evidence()["stages"][0]["idle_seconds"], 0)

    def test_ambiguous_right_turn_can_only_help_with_measured_empty_queue(self):
        self.config["LaneNo"]["U"]["1"] = "2B"
        self.assertEqual(self.evidence()["stages"][0]["idle_seconds"], 0)
        for end in ENDS:
            self.queued("U", end, 0)
        self.assertEqual(self.evidence()["stages"][0]["idle_seconds"], 7)

    def test_1700452_straight_left_lanes_have_only_one_east_west_release(self):
        self.config["phase"] = {"1": "LR", "2": "U"}
        self.config["LaneNo"] = {"L": {"1": "2A"}, "R": {"1": "2A"}, "U": {"1": "2B", "2": "2A"}}
        self.flow.clear()
        self.passes("L", FIRST + 4, SECOND + 5, LIVE + 2)
        self.passes("R", FIRST + 8, SECOND + 10, LIVE + 3)
        self.assertEqual(self.evidence()["stages"][0]["idle_seconds"], 7)
        self.config["phase"]["2"] = "LRL"
        self.assertEqual(self.evidence()["stages"][0]["idle_seconds"], 0)
        self.config["phase"]["2"] = "U"
        self.config["LaneNo"]["R"]["1"] = "2B"
        self.assertEqual(self.evidence()["stages"][0]["idle_seconds"], 0)
        self.config["LaneNo"]["R"]["1"] = "2A"
        self.flow.pop()  # west/east symmetry: both lanes must still be reporting
        self.assertEqual(self.evidence()["stages"][0]["idle_seconds"], 0)

    def test_observed_program_change_with_same_stage_ids_resets_evidence(self):
        for index, (_, report) in enumerate(self.extend):
            report["stagePlanNo"] = "1" if index < SECOND else "2"
        self.assertIsNone(self.evidence())

    def test_missing_or_invalid_source_and_nonmatching_or_stale_cycles(self):
        self.now += 31
        self.assertIsNone(self.evidence())
        self.now -= 31
        self.config["Cycle"].append([1, 3])
        self.assertIsNone(self.evidence())
        self.config["Cycle"].pop()
        self.extend[SECOND + 5][1]["curStageNo"] = "-1"
        self.assertIsNone(self.evidence())
        self.extend[SECOND + 5][1]["curStageNo"] = "1"
        self.extend[SECOND + 5][1].pop("time")
        self.assertIsNone(self.evidence())

    def test_current_program_changed_stuck_or_window_started_mid_release(self):
        self.extend[-1][1]["curStageNo"] = "3"
        self.assertIsNone(self.evidence())
        self.extend[-1][1]["curStageNo"] = "1"
        clipped = self.extend[FIRST + 2:]
        for i in range(45):
            self.now += 1
            self.extend.append((float(self.now), {"CrossId": ROAD, "time": self.now * 1000, "curStageNo": "1"}))
        self.assertIsNone(self.evidence())
        self.extend = clipped
        self.now = int(self.extend[-1][0])
        self.assertIsNone(self.evidence())

    def test_repeated_real_queue_and_sustained_flow_still_need_downstream_confirmation(self):
        self.terminal_traffic()
        stage = self.evidence()["stages"][0]
        self.assertTrue(stage["residual_queue"])
        self.assertFalse(stage["receiving_clear"])
        self.assertEqual(stage["idle_seconds"], 0)
        self.queue.clear()
        self.terminal_traffic(downstream_blocked="false")
        self.assertFalse(self.evidence()["stages"][0]["receiving_clear"])

    def test_observed_queue_or_blockage_veto_quiet_tail_even_in_one_release(self):
        self.queued("L", ENDS[1], 10, downstream_blocked=True)
        self.assertEqual(self.evidence()["stages"][0]["idle_seconds"], 7)
        self.queued("U", ENDS[1], 5)
        stage = self.evidence()["stages"][0]
        self.assertEqual(stage["idle_seconds"], 0)
        self.assertFalse(stage["residual_queue"])
        self.queue.clear()
        self.queued("U", LIVE, 0, downstream_blocked=True)
        self.assertEqual(self.evidence()["stages"][0]["idle_seconds"], 0)
        self.queue.clear()
        self.overflow = {"overflow_U": {"createTime": str(self.now - 2), "distance": 2}}
        self.assertEqual(self.evidence()["stages"][0]["idle_seconds"], 0)
        self.overflow["overflow_U"]["createTime"] = str(self.now - 601)
        self.assertEqual(self.evidence()["stages"][0]["idle_seconds"], 7)

    def test_blocked_opposite_or_unknown_stale_or_cleared_witness_veto_extension(self):
        self.terminal_traffic(downstream_blocked=False)
        stage = self.evidence()["stages"][0]
        self.assertTrue(stage["receiving_clear"])
        self.queued("D", LIVE + 3, 0, downstream_blocked=True)
        self.assertFalse(self.evidence()["stages"][0]["receiving_clear"])
        self.queue.pop()
        self.queued("U", LIVE + 3, 4)  # duplicate of a clear witness with unknown state
        self.assertFalse(self.evidence()["stages"][0]["receiving_clear"])
        self.queue.pop()
        self.queued("U", LIVE + 4, 0, downstream_blocked=False)
        self.assertFalse(self.evidence()["stages"][0]["receiving_clear"])
        self.queue.pop()
        self.queue = [row for row in self.queue if not (row["jtll_ddbh"] == "110192" and
                      row["start_time"] >= (START + LIVE) * 1000)]
        self.now += 1
        self.assertFalse(self.evidence()["stages"][0]["receiving_clear"])

    def test_disagreeing_lane_queue_measurements_do_not_authorize_either_change(self):
        self.terminal_traffic(downstream_blocked=False)
        self.queued("U", ENDS[-1] - 1, 0, downstream_blocked=False)
        stage = self.evidence()["stages"][0]
        self.assertFalse(stage["residual_queue"])
        self.assertFalse(stage["receiving_clear"])
        self.assertEqual(stage["idle_seconds"], 0)

    def test_explicit_clear_without_repeated_terminal_passage_is_insufficient(self):
        self.terminal_traffic(downstream_blocked=False)
        self.flow = [row for row in self.flow if not (row["jtll_ddbh"] == "110192" and
                     row["ts"] == (START + ENDS[1] - 6) * 1000)]
        self.assertFalse(self.evidence()["stages"][0]["receiving_clear"])

    def test_normal_selector_publishes_phase_evidence_for_every_onboarding_group(self):
        self.terminal_traffic(downstream_blocked=False)
        flow, queue, extend = self.maps()
        for road in (ROAD, "1700125", "1700057", "2702794"):
            with (
                self.subTest(road=road),
                TemporaryDirectory() as folder,
                mock.patch.dict(os.environ, {"AITC_FLOW_ALLOCATOR_PILOT_MODE": "new",
                    "AITC_FLOW_ALLOCATOR_SHADOW_ENABLED": "1", "AITC_FLOW_ALLOCATOR_SHADOW_LOG_DIR": folder}),
                mock.patch.object(shadow, "_load_json_cached", return_value={road: self.config}),
                mock.patch.object(shadow, "load_experience_table", return_value={}),
            ):
                stages = {t: [{**stage, "CrossId": road} for stage in values] for t, values in extend.items()}
                def select(overflow):
                    _, coordinate, _, _ = DQN_select([5]*4, [0]*4, [5]*4, self.now, flow, queue, {}, {},
                                                      {}, {}, stages, overflow, {}, road, {})
                    return coordinate["platform_flow_evidence"]["phase_service"]

                service = select({})
                self.assertTrue(service["stages"][0]["receiving_clear"])
                audit = json.loads(next(Path(folder).glob("*.jsonl")).read_text())
                self.assertEqual(service, audit["phase_service"])
                blocked = select({"overflow_D": {"createTime": str(self.now)}})
                self.assertFalse(blocked["stages"][0]["receiving_clear"])

    def test_1700035_observed_west_lane_can_extend_approved_peak_reference(self):
        from lib.control_functions.global_processors.flow_control import process_flow_intersection
        from lib.platform_flow_coverage import flow_observed_until

        road = "1700035"
        config = {"phase": {"101": "LR", "102": "U"}, "Cycle": [[101, 102]],
                  "jtll_ddbh": {"110128": "L", "110129": "R"},
                  "LaneNo": {"L": {"1": "1B", "2": "1C", "3": "1C", "4": "2A"},
                             "R": {"1": "1B", "2": "1A", "3": "2B"}, "U": {}, "D": {}}}
        period = {"start": "07:00", "end": "09:00", "phase_times": [60, 42],
                  "max_total_green": 110, "reference_source": "verified_history"}
        program = {"1": {"phase": ["LR", "U"], "min_pass_time": [20, 35], "max_pass_time": [120, 100],
                         "controller_periods": {"workday": [period]}}}
        phases = [102]*4 + [101]*64 + [102]*42 + [101]*63 + [102]*41 + [101]*9
        now = START + len(phases) - 1
        raw_extend = [(START+i, {"CrossId": road, "curStageNo": str(n), "time": (START+i)*1000})
                      for i, n in enumerate(phases)]
        ends = (67, 172)
        offsets = [t for end in ends for t in (end-6, end-1)] + [len(phases)-3]
        raw_flow = [{"jtll_ddbh": "110128", "ycsb_cdbh": 1, "ts": (START+t)*1000} for t in offsets]
        recent_lanes = {road: {}}
        _, fm = process_flow_data(raw_flow, Lambdas, as_of=now, window_seconds=600, observed_lanes=recent_lanes)
        em = process_extend_data(raw_extend, Lambdas)
        coverage = flow_observed_until(recent_lanes[road], 600, config, 7)

        def row(camera, second, lane, flag):
            return {"jtll_ddbh": camera, "start_time": second*1000,
                    "car_nums": [{"ycsb_cdbh": lane, "queue": 4, "all": 6, "downstream_blocked": flag}]}

        west = [row("110128", START+t, 1, False) for t in (*ends, len(phases)-2)]

        def plan(raw_queue):
            _, qm = process_queue_data(raw_queue, Lambdas)
            vector, coord, _, _ = DQN_select([6,0,0,0], [0]*4, [6,0,0,0], now,
                                              fm[road], qm[road], {}, {}, {}, {}, em[road], {}, {}, road, {})
            evidence = coord["platform_flow_evidence"]
            output, report = process_flow_intersection(
                road, vector, program, 7, lambda _, default: "1", mock.Mock(), flow_evidence=evidence,
                observed_until=coverage, decision_timestamp=now, allow_phase_adjustment=True, static_programs={})
            return evidence["phase_service"]["stages"][0], output[:2], report["flow_dispatch"]

        with TemporaryDirectory() as folder, mock.patch.dict(os.environ, {
            "AITC_FLOW_ALLOCATOR_PILOT_MODE": "new", "AITC_FLOW_ALLOCATOR_SHADOW_ENABLED": "1",
            "AITC_FLOW_ALLOCATOR_SHADOW_LOG_DIR": folder,
        }), mock.patch.object(shadow, "_load_json_cached", return_value={road: config}), \
                mock.patch.object(shadow, "load_experience_table", return_value={}):
            stage, greens, permission = plan(west)
            self.assertEqual(stage["idle_seconds"], 0)
            self.assertTrue(stage["residual_queue"] and stage["receiving_clear"])
            self.assertEqual(greens, [63, 42])
            self.assertEqual(permission["baseline_greens"], [60, 42])
            self.assertIn("R", permission["missing_approaches"])
            # 两个网关相差一秒到达，保留同一设备观测时间。阶段证据、绿时和发送依据相同。
            em = process_extend_data(raw_extend + [(t + 1, event) for t, event in raw_extend], Lambdas)
            self.assertEqual(plan(west), (stage, greens, permission))
            stage, greens, _ = plan(west + [row("110129", now-1, 1, True)])
            self.assertFalse(stage["receiving_clear"])
            self.assertEqual(greens, [60, 42])
            # Moving the reporting queue to a mixed lane cannot borrow lane 1's passing traffic.
            mixed = [row("110128", START+t, 4, False) for t in (*ends, len(phases)-2)]
            stage, greens, _ = plan(mixed)
            self.assertFalse(stage["receiving_clear"])
            self.assertEqual(greens, [60, 42])
