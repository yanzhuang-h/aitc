import unittest
from unittest.mock import patch

import Lambdas
from runtime.result_formatter import format_result


class ResultFormatterTest(unittest.TestCase):
    def test_demo_report_labels_simulations_and_never_claims_execution(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from lib.AITC_tool import generate_rl_report

        with TemporaryDirectory() as folder:
            generate_rl_report("demo", [30, 40] + [0] * 7 + [1], 3, folder)
            text = next(Path(folder).glob("*.txt")).read_text(encoding="utf8")
        self.assertIn("离线演示", text)
        self.assertEqual(text.count("模拟得分"), 3)
        self.assertNotIn("最终执行方案", text)

    def test_batch_zero_survives_formatting_but_changed_schedule_blocks_publication(self):
        from phase_check import select_flow_frame

        road = "1700233"
        slot = {"program": "8", "stage_numbers": ["1", "2", "3"], "phase_times": [0, 40, 30]}
        permit = {"program": "8", "mode": "reference", "platform_schedule": slot}
        with patch("runtime.result_formatter.skips_leading_stage", return_value=False) as lookup:
            payload = format_result(road, [0, 40, 30] + [0]*6 + [8], [], [],
                                    lambdas_module=Lambdas, flow_permission=permit)
            lookup.assert_not_called()
        plan = payload["additional"]["tlLogic"]
        self.assertEqual([p["duration"] for p in plan["phase"]], [0, 40, 30])
        with (patch("phase_check._load_road_info_config", return_value={}),
              patch("phase_check.get_intersection_result_config", return_value={}),
              patch("phase_check.resolve_timetable", return_value=({}, {**slot, "program": "9"})),
              self.assertRaisesRegex(ValueError, "controller_schedule_changed")):
            select_flow_frame(road, plan, permit, 1800000000)

    def test_unconfirmed_zero_keeps_terminator_semantics(self):
        slot = {"program": "8", "stage_numbers": ["1", "2"], "phase_times": [0, 60]}
        for source in (None, {**slot, "program": "7"}, {**slot, "phase_times": [20, 60]}):
            with self.subTest(source=source):
                payload = format_result("1700233", [0, 60] + [0]*7 + [8], [], [],
                                        lambdas_module=Lambdas,
                                        flow_permission={"program": "8", "platform_schedule": source})
                self.assertEqual(payload["additional"]["tlLogic"]["phase"], [])

    def test_formats_existing_control_message_shape(self):
        result = format_result(
            "1300068",
            [15, 20, 0, 99, 99, 99, 99, 99, 99, "program-1"],
            [3, 4, 5, 6],
            [90, 1, 2, 3, 4, 5, 6, 7],
            lambdas_module=Lambdas,
        )

        self.assertEqual(result["additional"]["tlLogic"]["id"], "1300068")
        self.assertEqual(result["additional"]["tlLogic"]["programID"], "program-1")
        self.assertEqual(
            result["additional"]["tlLogic"]["phase"],
            [{"duration": 15}, {"duration": 20}],
        )
        self.assertEqual(len(result["traffic_vector"]), 4)
        self.assertEqual(result["modelInfo"]["score"], 3)


if __name__ == "__main__":
    unittest.main()
