"""经确认的零秒是阶段位置，须保留到 TCP 报文。"""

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
        cases = [
            ("2709471", "7", ["9", "1", "7", "3"], ["UD", "UD", "D", "LR"]),
            ("1700295", "6", ["5", "1", "6"], ["U", "UD", "R"]),
            ("2702794", "11", ["10", "3", "4", "1", "2"], ["LR", "LR", "LRL", "UD", "UDL"]),
            ("2702794", "12", ["10", "3", "4", "1", "5", "2"], ["LR", "LR", "LRL", "UD", "U", "UDL"]),
            ("2702794", "13", ["10", "3", "8", "4", "1", "2"], ["LR", "LR", "L", "LRL", "UD", "UDL"]),
        ]
        for case in cases:
            with self.subTest(road=case[0], program=case[1]):
                self.check_sender(*case)

    def check_sender(self, road, program, stages, names):
        size = len(stages)
        greens = [0, 150] + list(range(60, 60 + size - 2))
        expected = [0, 100, *greens[2:]]
        rows = [dict(seqNo=i, stageNo=s, stageTime=t) for i, (s, t) in
                enumerate(zip(stages, greens), 1)]
        snapshot = table.compile_timetable({road: {program: rows}}, {road: {"1": {"00:00": f"{program}_61"}}})
        states = {road: {program: dict(phase=names, min_pass_time=[20]*size, max_pass_time=[100]*size)}}
        maps = {road: {"phase": dict(zip(stages, names))}}
        static = {road: {program: {str(i): [20, 200] for i in range(size)}}}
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
            self.assertEqual(times[:size], expected)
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
            self.assertEqual(plan["programID"], int(program))
            self.assertEqual([p["duration"] for p in plan["phase"]], expected)
            demand = [30, 20, 40, 50] + [0]*6
            adaptive, audit = process_flow_intersection(
                road, demand, states[road], 8, lambda _, state: state, Mock(),
                observed_until=dict.fromkeys(("L", "R", "U", "D", "LTL", "RTL", "UTL", "DTL"), now + 60), decision_timestamp=now,
                static_programs=static[road])
            self.assertEqual(audit["flow_dispatch"]["mode"], "observed_flow")
            self.assertEqual(adaptive[0], 0)
            self.assertTrue(all(0 < value <= 100 for value in adaptive[1:size]))
        for other, number in ((road, "1"), ("other", "7")):
            with self.assertRaises(ValueError):
                table._plan_stages(rows, other, number)
