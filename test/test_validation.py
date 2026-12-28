"""运行数据校验测试。"""

from __future__ import annotations

import unittest

from datahub import is_millisecond_timestamp


class MillisecondTimestampTest(unittest.TestCase):
    def test_accepts_numeric_timestamps(self) -> None:
        self.assertTrue(is_millisecond_timestamp(1755588726000))
        self.assertTrue(is_millisecond_timestamp("1755588726000"))

    def test_rejects_missing_or_invalid_timestamps(self) -> None:
        self.assertFalse(is_millisecond_timestamp(None))
        self.assertFalse(is_millisecond_timestamp(""))
        self.assertFalse(is_millisecond_timestamp("not-a-timestamp"))
        self.assertFalse(is_millisecond_timestamp(True))

    def test_old_import_and_int_contract(self) -> None:
        from core.datahub.validation import is_millisecond_timestamp as check
        from datahub.validation import is_millisecond_timestamp as old

        self.assertIs(check, old)
        self.assertIs(check, is_millisecond_timestamp)
        for value in (0, -1, " 12 ", b"5", 3.9):
            self.assertTrue(check(value))
        for value in (None, False, True, [], float("nan"), "3.9"):
            self.assertFalse(check(value))
        # 原函数只拦截 TypeError 和 ValueError，不能改成吞掉所有异常。
        with self.assertRaises(OverflowError):
            check(float("inf"))

    def test_injected_prediction_checks_preserve_original_values(self) -> None:
        from unittest.mock import Mock, patch
        from test.fixtures.v2_acceptance import acceptance_application
        from test.fixtures.v2_baseline_controller import isolated_runtime

        with isolated_runtime(), acceptance_application() as (app, _):
            pipeline = app.decision_pipeline
            self.assertIs(pipeline.is_millisecond_timestamp, is_millisecond_timestamp)
            processor = Mock()
            processor.flow.return_value = ({"all": 1}, {})
            processor.flow_duration.return_value = ({"short": 2}, {})
            processor.queue.return_value = ({"queue": 3}, {})
            with (patch.object(pipeline, "data_processor", processor),
                  patch.object(pipeline, "writer") as writer,
                  patch.object(pipeline, "flow_predictor") as flow,
                  patch.object(pipeline, "queue_predictor") as queue):
                for value in (False, "not-a-time", "123"):
                    pipeline._build_flow_data([{"ts": value}], set())
                    pipeline._build_queue_data([{"start_time": value}])
                flow.flow_pre_json_gen.assert_called_once_with({"all": 1}, {"short": 2}, "123")
                queue.queue_pre_json_gen.assert_called_once_with({"queue": 3}, "123")
                writer.write_flow_prediction.assert_called_once_with(flow.flow_pre_json_gen.return_value)
                writer.write_queue_prediction.assert_called_once_with(queue.queue_pre_json_gen.return_value)
                self.assertEqual((processor.flow.call_count, processor.queue.call_count), (3, 3))


if __name__ == "__main__":
    unittest.main()
