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


class PredictionCalendarTests(unittest.TestCase):
    def test_shared_calendar_at_boundaries(self):
        from datetime import datetime
        import Flow_predict
        import Queue_predict
        from core.datahub import prediction_windows as calendar

        for consumer in (Flow_predict, Queue_predict):
            self.assertIs(consumer.generate_target_windows, calendar.generate_target_windows)
            self.assertIs(consumer.is_workday, calendar.is_workday)
        windows = calendar.generate_target_windows
        friday = datetime(2026, 1, 2, 23, 50)
        saturday = datetime(2026, 1, 3)
        self.assertEqual(calendar.get_ten_minute_window(friday.replace(minute=59, second=59)),
                         (friday, saturday))
        self.assertEqual(calendar.get_ten_minute_window(saturday), (saturday, saturday.replace(minute=10)))
        self.assertEqual(windows("2026-01-05-23:59", 1, True), [(friday, saturday)])
        self.assertEqual(windows("2026-01-01-00:00", 1, False),
                         [(datetime(2025, 12, 28), datetime(2025, 12, 28, 0, 10))])
        self.assertEqual(windows("2026-01-01-00:00", 0, True), [])
        with self.assertRaises(ValueError):
            windows("2026-01-01", 1, True)


if __name__ == "__main__":
    unittest.main()
