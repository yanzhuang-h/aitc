"""2709471 的零秒是阶段位置，须保留到 TCP 报文。"""

import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from datahub import ResultSender
from lib import platform_timetable as table
from lib.control_functions.global_processors.flow_control import process_flow_intersection
from phase_check import PeriodDispatchGuard, phase_check
from runtime.result_formatter import format_result
from safety.service import ControlSafetyEngine


class SkippedStageTests(TestCase):
    def test_sender_keeps_zero_and_other_stages(self):
        road = "2709471"
        stages = ["9", "1", "7", "3"]
        names = ["UD", "UD", "D", "LR"]
        rows = [dict(seqNo=i, stageNo=s, stageTime=t) for i, (s, t) in
                enumerate(zip(stages, [0, 150, 60, 80]), 1)]
        snapshot = table.compile_timetable({road: {"7": rows}}, {road: {"1": {"00:00": "7_61"}}})
        states = {road: {"7": dict(phase=names, min_pass_time=[20]*4, max_pass_time=[100]*4)}}
        maps = {road: {"phase": dict(zip(stages, names))}}
        static = {road: {"7": {str(i): [20, 200] for i in range(4)}}}
        now = 1800000000
        def load(path):
            return snapshot if path == table.paths.CONTROLLER_TIMETABLE_PATH else maps
        with (patch.object(table, "load_json_cached", side_effect=load),
              patch("phase_check._load_road_info_config", return_value=states),
              patch("phase_check.get_intersection_result_config", return_value=static),
              patch("time.time", return_value=now)):
            times, report = process_flow_intersection(road, [0]*10, states[road], 8,
                lambda _, state: state, Mock(), observed_until={}, decision_timestamp=now,
                static_programs=static[road])
            self.assertEqual(times[:4], [0, 100, 60, 80])
            engine = ControlSafetyEngine(config_supplier=lambda: static, phase_check=phase_check)
            final, _ = engine.finalize({road: times})
            payload = format_result(road, final[road], [], [],
                                    lambdas_module=SimpleNamespace(location_to_intersection_lambda={}))
            guard = PeriodDispatchGuard(lambda *args: report["flow_dispatch"])
            sock = Mock()
            ResultSender(frame_allowed=guard.allows).send_batch([sock], [payload], batch_id="test")
            sock.sendall.assert_called_once()
            wire = sock.sendall.call_args.args[0]
            self.assertIn(b'"duration"', wire)
            start, end = wire.index(b"{"), wire.rindex(b"}")
            plan = json.loads(wire[start:end+1])["additional"]["tlLogic"]
            self.assertEqual(plan["programID"], 7)
            self.assertEqual([p["duration"] for p in plan["phase"]], [0, 100, 60, 80])
            demand = [30, 20, 40, 50] + [0]*6
            adaptive, audit = process_flow_intersection(
                road, demand, states[road], 8, lambda _, state: state, Mock(),
                observed_until=dict.fromkeys("LRUD", now + 60), decision_timestamp=now,
                static_programs=static[road])
            self.assertEqual(audit["flow_dispatch"]["mode"], "observed_flow")
            self.assertEqual(adaptive[0], 0)
            self.assertTrue(all(0 < value <= 100 for value in adaptive[1:4]))
        for other, number in ((road, "1"), ("other", "7")):
            with self.assertRaises(ValueError):
                table._plan_stages(rows, other, number)
