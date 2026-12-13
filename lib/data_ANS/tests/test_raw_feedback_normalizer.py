import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import paths
from lib._local_json_store import write_json_object
from lib.platform_timetable import compile_timetable

from lib.data_ANS.raw_feedback_normalizer import (
    _complete_flow_window_green_runs,
    _flow_discharge_evidence,
    _movement_lane_configuration,
    _select_stable_cycles,
    build_near_capacity_candidate_samples,
    normalize_raw_feedback,
)


class RawFeedbackNormalizerTests(unittest.TestCase):
    def test_offset_two_hundred_second_cycles_get_three_stable_cycles(self):
        from lib.data_ANS.cycle_quality import compress_stage_layers
        stage_map = {0: "9"}
        second = 1
        for _ in range(5):
            for stage, duration in (("1", 100), ("2", 100)):
                for _ in range(duration):
                    stage_map[second] = stage
                    second += 1
        stage_map[second] = "9"
        cycles, audit = _select_stable_cycles(
            compress_stage_layers(stage_map), [["1", "2"]], 50, 649,
        )
        self.assertEqual(audit["cycle_observation_decision"]["initial_cycle_count"], 2)
        self.assertTrue(audit["cycle_observation_expanded"])
        self.assertEqual(len(cycles), 3)
        self.assertEqual(audit["status"], "accepted")

    def test_online_feedback_can_verify_two_in_window_cycles_with_a_crossing_third(self):
        # 180 秒周期偏离十分钟边界，窗内只有两个完整周期。
        base = 1_699_999_800
        with tempfile.TemporaryDirectory() as directory:
            flow_path = Path(directory) / "flow.txt"
            extend_path = Path(directory) / "extend.txt"
            for road in ("2702794", "1700125", "1300069"):
                with self.subTest(road=road):
                    config = {road: {"jtll_ddbh": {"10": "U"}, "LaneNo": {"U": {"1": "1B"}},
                                     "phase": {"1": "U", "2": "D"}, "Cycle": [[1, 2]]}}
                    extend_path.write_text("\n".join(json.dumps({
                        "CrossId": road, "time": (base + offset) * 1000,
                        "curStageNo": "1" if (offset + 15) % 180 < 90 else "2",
                    }) for offset in range(-225, 820)))
                    # 两次窗内尾车过车，加上两个窗外过车。
                    flow_path.write_text("\n".join(json.dumps({
                        "jtll_ddbh": "10", "ycsb_cdbh": 1, "ycsb_xsfx": "1B",
                        "ts": (base + offset) * 1000,
                    }) for offset in (-16, 254, 434, 614)))
                    observations, _ = normalize_raw_feedback(
                        flow_path, extend_path, None, config, "2023-11-14", base, base + 599,
                    )
                    if road == "1300069":
                        self.assertEqual(observations, [])
                        continue
                    self.assertEqual(len(observations), 1)
                    observed = observations[0]
                    audit = observed["cycle_evidence"]
                    self.assertEqual(audit["cycle_observation_decision"]["initial_cycle_count"], 2)
                    self.assertEqual(audit["selected_cycle_count"], 3)
                    self.assertEqual(observed["flow_window_green_run_count"], 2)
                    candidates, stats = build_near_capacity_candidate_samples(observations)
                    self.assertEqual(stats["accepted_samples"], 1)
                    sample = candidates["roads"][road]["directions"]["U"]["90"][0]
                    self.assertEqual(sum(sample["flow"]), 2)
                    self.assertEqual(sample["window_start"], base)

                    queue_path = Path(directory) / "queue.txt"
                    queue_path.write_text(json.dumps({
                        "jtll_ddbh": "10", "start_time": (base + 434) * 1000,
                        "car_nums": [{"ycsb_cdbh": 1, "queue": 2, "downstream_blocked": True}],
                    }))
                    blocked, _ = normalize_raw_feedback(
                        flow_path, extend_path, queue_path, config, "2023-11-14", base, base + 599,
                    )
                    self.assertTrue(blocked[0]["downstream_blocked"])
                    self.assertEqual(blocked[0]["capacity_lane_indexes"], [])
                    filtered, stats = build_near_capacity_candidate_samples(blocked)
                    self.assertEqual(filtered["roads"], {})
                    self.assertEqual(stats["excluded_downstream_blocked"], 1)

                    config[road]["LaneNo"]["U"]["2"] = "1B"
                    first_lane = [json.loads(line) for line in flow_path.read_text().splitlines()]
                    with flow_path.open("a") as stream:
                        for row in first_lane:
                            stream.write("\n" + json.dumps({**row, "ycsb_cdbh": 2}))
                    partial, _ = normalize_raw_feedback(
                        flow_path, extend_path, queue_path, config, "2023-11-14", base, base + 599,
                    )
                    filtered, stats = build_near_capacity_candidate_samples(partial)
                    sample = filtered["roads"][road]["directions"]["U"]["90"][0]
                    self.assertEqual(sample["metadata"]["capacity_lane_indexes"], [2])
                    self.assertEqual(sample["metadata"]["excluded_blocked_lane_indexes"], [1])
                    self.assertEqual(sample["flow"][1:3], [0, 2])

    def test_scheduled_chain_expands_learning_only_with_observed_discharges(self):
        road = "1700035"
        config = {road: {"jtll_ddbh": {"10": "U"}, "LaneNo": {"U": {"1": "1B"}},
                         "phase": {"1": "U", "2": "D", "3": "L"}, "Cycle": [[1, 3]]}}
        stages = [{"seqNo": i, "stageNo": i, "stageTime": 30} for i in (1, 2)]
        base = 1_699_999_800
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            flow, lights, snapshot = root / "flow", root / "lights", root / "table"
            write_json_object(snapshot, compile_timetable({road: {"4": stages}},
                                                          {road: {"1": {"00:00": "4"}}}))
            lights.write_text("\n".join(json.dumps({
                "CrossId": road, "time": (base + offset) * 1000,
                "curStageNo": "1" if (offset + 15) % 180 < 90 else "2",
            }) for offset in range(-225, 820)))
            passages = [json.dumps({"jtll_ddbh": "10", "ycsb_cdbh": 1,
                                    "ycsb_xsfx": "1B", "ts": (base + offset) * 1000})
                        for offset in (254, 434)]
            with patch.object(paths, "CONTROLLER_TIMETABLE_PATH", snapshot):
                for rows, expected in (([], 0), (passages, 1)):
                    flow.write_text("\n".join(rows))
                    observations, report = normalize_raw_feedback(
                        flow, lights, None, config, "2023-11-14", base, base + 599,
                    )
                    self.assertEqual(report["summary"].get("single_tail_only_lane_windows", 0), expected)
                    self.assertEqual(observations[0]["cycle_evidence"]["pattern_source"], "controller_timetable")
                    candidates, stats = build_near_capacity_candidate_samples(observations)
                    self.assertEqual(stats.get("accepted_samples", 0), expected)
                    if expected:
                        # 时段表填 30 秒，入池按实际灯态的 90 秒计。
                        points = candidates["roads"][road]["directions"]["U"]
                        self.assertEqual(list(points), ["90"])
                        self.assertEqual(points["90"][0]["metadata"]["observed_controller_stage_chain"], ["1", "2"])
                self.assertEqual(report["crosses"][road]["capacity_lane_windows"]["U:90:1"],
                                 {"eligible": 1, "single_tail_only": 1})
                # 日志跨日写入的下游阻塞证据仍须拒收相应车道，主日期没有 QUEUE 文件。
                late_queue = json.dumps({"jtll_ddbh": "10", "start_time": base + 598,
                                         "car_nums": [{"ycsb_cdbh": 1, "queue": 8, "downstream_blocked": True}]})
                observations, _ = normalize_raw_feedback(
                    flow, lights, None, config, "2023-11-14", base, base + 599,
                    late_inputs={"queue": [late_queue]},
                )
                self.assertTrue(observations[0]["downstream_blocked"])
                self.assertFalse(observations[0]["capacity_lane_indexes"])
                lights.write_text("")
                observations, _ = normalize_raw_feedback(flow, lights, None, config, "2023-11-14", base, base + 599)
                self.assertFalse(observations)

    def test_crossing_cycle_must_be_observed_consecutive_and_stable(self):
        from lib.data_ANS.cycle_quality import compress_stage_layers

        # 两个完整周期在 [165, 524]。左邻缺报、换方案或阶段时长跳变时均不能补齐。
        pair = [(1, 90), (2, 90)] * 2
        for neighbor in ([(1, 82), (2, 98), (-1, 1)], [(3, 90), (4, 90)],
                         [(1, 110), (2, 70)], []):
            with self.subTest(neighbor=neighbor):
                stamp = 165 - sum(duration for _, duration in neighbor)
                stages = {stamp - 1: "-1"}
                for stage, duration in neighbor + pair:
                    for second in range(stamp, stamp + duration):
                        stages[second] = str(stage)
                    stamp += duration
                stages[stamp] = "-1"
                cycles, _ = _select_stable_cycles(
                    compress_stage_layers(stages), [["1", "2"], ["3", "4"]],
                    0, 599, include_boundary_cycle=True,
                )
                self.assertEqual(cycles, [])

    def test_uncontrolled_right_turn_lane_is_not_a_capacity_lane(self):
        cross_config = {
            "LaneNo": {
                "U": {"1": "1A", "2": "1B", "3": "1C", "4": "2B"}
            }
        }

        base_lanes, excluded = _movement_lane_configuration(cross_config, "U")
        left_lanes, left_excluded = _movement_lane_configuration(
            cross_config,
            "UTL",
        )

        self.assertEqual(base_lanes, {2, 4})
        self.assertEqual(excluded, {3: "1C"})
        self.assertEqual(left_lanes, {1})
        self.assertEqual(left_excluded, {})

    def test_green_runs_outside_fixed_flow_window_are_excluded(self):
        runs = [
            {"start": 90, "end": 106},
            {"start": 100, "end": 106},
            {"start": 104, "end": 120},
        ]

        result = _complete_flow_window_green_runs(runs, 100, 110)

        self.assertEqual(result, [{"start": 100, "end": 106}])

    def test_three_vehicles_in_seven_seconds_is_not_an_empty_release(self):
        evidence = _flow_discharge_evidence(
            {"U": {1: [100, 102, 104, 120, 122, 124]}},
            "U",
            {1},
            [{"start": 100, "end": 106}, {"start": 120, "end": 126}],
        )

        self.assertEqual(
            evidence["saturation_state"],
            "near_capacity_all_lanes",
        )
        self.assertIsNone(evidence["saturation_confirmed"])
        self.assertEqual(evidence["near_capacity_lane_indexes"], [1])
        self.assertEqual(evidence["strict_likely_saturated_lane_indexes"], [1])

    def test_one_vehicle_in_the_final_seven_seconds_is_an_empty_release(self):
        evidence = _flow_discharge_evidence(
            {"U": {1: [100, 120]}},
            "U",
            {1},
            [{"start": 100, "end": 106}, {"start": 120, "end": 126}],
        )

        self.assertEqual(
            evidence["saturation_state"],
            "near_capacity_all_lanes",
        )
        self.assertIsNone(evidence["saturation_confirmed"])
        self.assertEqual(evidence["near_capacity_lane_indexes"], [1])

    def test_candidate_export_records_only_near_capacity_lanes(self):
        observations = [{
            "CrossId": "1",
            "direction": "U",
            "actual_green_time": 30,
            "source_date": "2026-07-01",
            "source_window_start": 100,
            "quality_gate_passed": True,
            "capacity_lane_indexes": [2],
            "candidate_observed_flow": [0, 0, 8] + [0] * 7,
            "flow_window_green_run_count": 3,
            "flow_discharge_evidence": {
                "near_capacity_max_clearance_seconds": 10,
                "strict_likely_saturated_lane_indexes": [],
                "excluded_uncontrolled_lane_indexes": [3],
            },
        }]

        candidates, stats = build_near_capacity_candidate_samples(observations)
        sample = candidates["roads"]["1"]["directions"]["U"]["30"][0]

        self.assertEqual(stats["accepted_samples"], 1)
        self.assertEqual(sample["flow"], [0, 0, 8] + [0] * 7)
        self.assertEqual(sample["metadata"]["capacity_lane_indexes"], [2])
        self.assertEqual(
            sample["metadata"]["excluded_uncontrolled_lane_indexes"],
            [3],
        )

    def test_normalizes_only_complete_windows_with_pre_green_queue_evidence(self):
        cross_info = {
            "1": {
                "jtll_ddbh": {"10": "U", "11": "D"},
                "LaneNo": {
                    "U": {"1": "1B"},
                    "D": {"1": "1B"},
                },
                "phase": {"1": "U", "2": "D"},
                "Cycle": [[1, 2]],
            }
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base_time = 1_699_999_800
            flow_path = root / "flow.txt"
            extend_path = root / "extend.txt"
            queue_path = root / "queue.txt"

            flow_rows = [
                {
                    "jtll_ddbh": "10",
                    "ts": str((base_time + index) * 1000),
                    "ycsb_cdbh": "1",
                    "ycsb_xsfx": "1B",
                }
                for index in range(12)
            ]
            flow_rows.extend(
                {
                    "jtll_ddbh": "11",
                    "ts": str((base_time + 20 + index) * 1000),
                    "ycsb_cdbh": "1",
                    "ycsb_xsfx": "1B",
                }
                for index in range(8)
            )
            extend_rows = []
            queue_rows = []
            for timestamp in range(base_time, base_time + 600):
                stage = "1" if ((timestamp - base_time) % 20) < 10 else "2"
                extend_rows.append({
                    "CrossId": "1",
                    "time": timestamp * 1000,
                    "curStageNo": stage,
                })
                for detector in ("10", "11"):
                    queue_rows.append({
                        "jtll_ddbh": detector,
                        "start_time": str(timestamp * 1000),
                        "car_nums": [{"ycsb_cdbh": "1", "queue": 2}],
                    })

            flow_path.write_text(
                "\n".join(json.dumps(row) for row in flow_rows),
                encoding="utf-8",
            )
            extend_path.write_text(
                "\n".join(json.dumps(row) for row in extend_rows),
                encoding="utf-8",
            )
            queue_path.write_text(
                "\n".join(json.dumps(row) for row in queue_rows),
                encoding="utf-8",
            )

            observations, report = normalize_raw_feedback(
                str(flow_path),
                str(extend_path),
                str(queue_path),
                cross_info,
                "2026-07-01",
                base_time,
                base_time + 599,
                target_cross_ids=["1"],
            )

        self.assertEqual(report["observation_count"], 2)
        by_direction = {row["direction"]: row for row in observations}
        self.assertEqual(set(by_direction), {"U", "D"})
        self.assertEqual(by_direction["U"]["actual_green_time"], 10)
        self.assertEqual(by_direction["U"]["observed_flow"][1], 12)
        self.assertEqual(by_direction["D"]["observed_flow"][1], 8)
        self.assertFalse(by_direction["U"]["saturation_confirmed"])
        self.assertEqual(
            by_direction["U"]["saturation_state"],
            "not_near_capacity_release",
        )
        self.assertEqual(by_direction["U"]["control_executed"], None)
        self.assertEqual(by_direction["U"]["downstream_blocked"], None)


if __name__ == "__main__":
    unittest.main()
