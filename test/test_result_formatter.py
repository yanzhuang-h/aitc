import unittest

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
