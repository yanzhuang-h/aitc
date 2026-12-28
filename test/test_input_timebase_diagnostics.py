"""生产时间诊断只读，摘要与业务输入、最终报文互不污染。"""

import copy
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from datahub.classifier import DataKind
from datahub.memory.short_term import ShortTermMemory
from datahub.runtime_processor import RuntimeDataProcessor
from runtime.input_diagnostics import summarize_input_timebases
from test.fixtures.v2_acceptance import acceptance_application, without_platform_observations
from test.fixtures.v2_baseline_controller import FIXED_TIME, isolated_runtime
from test.test_production_diagnostics import emitted


ROAD = "1700125"
STAMP = 1_790_000_000


class InputTimebaseDiagnosticsTests(unittest.TestCase):
    def summarize(self, flow=(), extend=()):
        return summarize_input_timebases(flow, extend, {1: (ROAD, "U"), 2: ("1300069", "L")})

    def test_milliseconds_seconds_and_source_order_have_explicit_statistics(self):
        flow = [(STAMP + 2, {"jtll_ddbh": "1", "ts": STAMP * 1000, "plate": "not-for-diagnostics"}),
                (STAMP + 3, {"jtll_ddbh": 1, "ts": STAMP}),
                (STAMP + 4, {"jtll_ddbh": 1, "ts": (STAMP - 1) * 1000})]
        original = copy.deepcopy(flow)
        result = self.summarize(flow)
        row = result["flow"]["by_road"][ROAD]
        self.assertEqual(row["cache_span_seconds"], 2)
        self.assertEqual(row["payload_span_seconds"], 1)
        self.assertEqual(row["cache_unique_seconds"], 3)
        self.assertEqual(row["payload_unique_seconds"], 2)
        self.assertEqual(row["payload_time_repeated_records"], 1)
        self.assertEqual(row["payload_time_backwards_records"], 1)
        self.assertEqual(row["cache_minus_payload_mean_seconds"], 3.333)
        self.assertEqual(row["detector_records"], {"1": 3})
        self.assertEqual(flow, original)
        self.assertNotIn("plate", json.dumps(result))
        self.assertNotIn("not-for-diagnostics", json.dumps(result))
        self.assertEqual(result["cache_timestamp_semantics"], "cache_insertion_after_persistence")

    def test_missing_malformed_future_and_invalid_stage_times_remain_observable(self):
        extend = [(STAMP, {"CrossId": ROAD, "curStageNo": "0"}),
                  (STAMP + 1, {"CrossId": ROAD, "curStageNo": "bad", "time": "invalid"}),
                  (STAMP + 2, {"CrossId": ROAD, "curStageNo": "1", "time": True}),
                  (STAMP + 3, {"CrossId": ROAD, "curStageNo": "1", "time": 10**400}),
                  (float("nan"), {"CrossId": ROAD, "curStageNo": "1", "time": STAMP * 1000}),
                  (STAMP + 4, {"CrossId": ROAD, "curStageNo": "0", "time": (STAMP + 10) * 1000})]
        result = self.summarize(extend=extend)
        row = result["extend"]["by_road"][ROAD]
        self.assertEqual(row["records"], 6)
        self.assertEqual(row["missing_payload_time_records"], 1)
        self.assertEqual(row["invalid_payload_time_records"], 3)
        self.assertEqual(row["invalid_cache_time_records"], 1)
        self.assertEqual(row["cache_minus_payload_min_seconds"], -6)
        json.dumps(result, allow_nan=False)

    def test_unmapped_detector_and_historical_scope_are_distinct(self):
        result = self.summarize([
            (STAMP, {"jtll_ddbh": "99", "ts": STAMP * 1000}),
            (STAMP, {"jtll_ddbh": "invalid", "ts": STAMP * 1000}),
            (STAMP, {"jtll_ddbh": "2", "ts": STAMP * 1000}),
        ])
        self.assertEqual(result["flow"]["unmapped_identifiers"], {"99": 1, "<invalid>": 1})
        self.assertEqual(result["flow"]["outside_scope_records"], 1)
        self.assertEqual(result["flow"]["by_road"], {})

    def test_unavailable_timestamps_are_not_reported_as_an_empty_observed_cache(self):
        result = self.summarize(None, [])
        self.assertFalse(result["flow"]["cache_timestamps_available"])
        self.assertTrue(result["extend"]["cache_timestamps_available"])

    def test_cache_timestamp_unit_is_not_silently_changed(self):
        result = self.summarize([(STAMP * 1000, {"jtll_ddbh": "1", "ts": STAMP * 1000})])
        row = result["flow"]["by_road"][ROAD]
        self.assertEqual(row["cache_timestamp_first"], STAMP * 1000)
        self.assertEqual(row["payload_timestamp_first"], STAMP)

    def test_legacy_and_core_share_scope_and_read_only_snapshot(self):
        from core.runtime import input_diagnostics
        from lib import intersection_strategy
        from runtime import decision_pipeline

        read = input_diagnostics.summarize_input_timebases
        self.assertIs(read, summarize_input_timebases)
        self.assertIs(read, decision_pipeline.summarize_input_timebases)
        self.assertIs(input_diagnostics.supports_online_experience_growth,
                      intersection_strategy.supports_online_experience_growth)
        temporary = "9900851"
        flow = [(STAMP, {"jtll_ddbh": 1, "ts": STAMP * 1000}),
                (STAMP + 1, {"jtll_ddbh": 1, "ts": (STAMP - 1) * 1000})]
        extend = [(STAMP, {"CrossId": temporary, "time": STAMP - 2}),
                  (STAMP + 2, {"CrossId": temporary})]
        locations = {1: (temporary, "U")}
        original = copy.deepcopy((flow, extend, locations))
        outer = intersection_strategy.get_platform_scope()
        overrides = intersection_strategy._PLAN_OVERRIDES_CACHE
        old_cache = copy.deepcopy(overrides)
        with (patch("builtins.open", side_effect=AssertionError("unexpected file access")),
              patch("io.open", side_effect=AssertionError("unexpected path access")),
              patch("threading.Thread.start", side_effect=AssertionError("unexpected worker"))):
            before = read(flow, extend, locations)
            with intersection_strategy.platform_scope([temporary]) as first:
                current = summarize_input_timebases(flow, extend, locations)
                with intersection_strategy.platform_scope(["9900852"]):
                    self.assertEqual(read(flow, extend, locations), before)
                self.assertIs(intersection_strategy.get_platform_scope(), first)
                self.assertEqual(read(flow, extend, locations), current)
            after = read(flow, extend, locations)
        self.assertIs(intersection_strategy._PLAN_OVERRIDES_CACHE, overrides)
        self.assertEqual(overrides, old_cache)
        self.assertIs(intersection_strategy.get_platform_scope(), outer)
        self.assertEqual(before, after)
        self.assertEqual(before["flow"]["outside_scope_records"], 2)
        self.assertEqual(before["extend"]["outside_scope_records"], 2)
        row = current["flow"]["by_road"][temporary]
        self.assertEqual((row["payload_time_backwards_records"], row["cache_timestamp_last"]), (1, STAMP + 1))
        self.assertEqual(row["cache_minus_payload_min_seconds"], 0)
        stage = current["extend"]["by_road"][temporary]
        self.assertEqual((stage["missing_payload_time_records"], stage["cache_minus_payload_min_seconds"]), (1, 2))
        self.assertEqual((flow, extend, locations), original)

    def test_snapshot_business_payloads_and_diagnostic_tuples_share_one_read(self):
        cache = ShortTermMemory()
        payload = {"jtll_ddbh": 1, "ts": STAMP * 1000}
        cache.add(DataKind.FLOW, payload, timestamp=STAMP)
        processor = RuntimeDataProcessor(cache, SimpleNamespace())
        with patch("time.time", return_value=STAMP + 1):
            snapshot = processor.snapshot()
        self.assertEqual(snapshot["flow_received"], [(STAMP, payload)])
        self.assertEqual(snapshot["flow"], [payload])
        self.assertIs(snapshot["flow"][0], snapshot["flow_received"][0][1])
        self.assertEqual(payload, {"jtll_ddbh": 1, "ts": STAMP * 1000})

    def test_frozen_windows_preserve_passage_and_receipt_boundaries(self):
        import Lambdas

        cache = ShortTermMemory()
        processor = RuntimeDataProcessor(cache, Lambdas)
        # 刚到的迟报按过车时刻过滤。即使计算跨过秒边界，两个窗口仍按同一截止点计算。
        for age in (0, 149999, 150000, 599999, 600000, -1):
            cache.add(DataKind.FLOW, {"jtll_ddbh": 110029, "ycsb_cdbh": 1, "ts": STAMP * 1000 - age},
                      timestamp=STAMP)
        # 乱序入队时，超龄记录可能在队列中部。短窗接收时间恰在左边界也不计入。
        for received in (STAMP - 150, STAMP - 601, STAMP + 1):
            cache.add(DataKind.FLOW, {"jtll_ddbh": 110029, "ycsb_cdbh": 1, "ts": STAMP * 1000},
                      timestamp=received)
        with patch("time.time", return_value=STAMP):
            snapshot = processor.snapshot()
        primary, secondary = {}, {}
        with patch("time.time", return_value=STAMP + 2):
            full, _ = processor.flow(snapshot=snapshot, evidence=primary)
            short, _ = processor.flow_duration(150, snapshot=snapshot, evidence=secondary)
        self.assertEqual((sum(full[ROAD]), sum(short[ROAD])), (5, 2))
        self.assertEqual((primary["cutoff_ms"], secondary["cutoff_ms"]), (STAMP * 1000,) * 2)

    def test_empty_flow_batch_keeps_the_actual_two_window_boundaries(self):
        with isolated_runtime(), acceptance_application() as (app, logger):
            pipeline = app.decision_pipeline
            pipeline.run_once()
            evidence = next(row["flow_evidence"] for row in emitted(logger)
                            if row["event"] == "aitc.decision" and row["intersection_id"] == ROAD)
            for key, width in (("primary", app.datahub.cache.windows[DataKind.FLOW]),
                               ("secondary", pipeline.flow_duration_seconds)):
                self.assertEqual(evidence[key]["cutoff_ms"], int(FIXED_TIME * 1000))
                self.assertEqual(evidence[key]["window_seconds"], width)
                self.assertEqual(evidence[key]["accepted"], 0)
                self.assertEqual(evidence[key]["ids"], [])

    def test_arrival_between_flow_windows_waits_for_next_batch(self):
        from datahub import cache_processor

        with isolated_runtime(), acceptance_application() as (app, logger):
            pipeline = app.decision_pipeline
            detector = next(k for k, v in app.datahub.lambdas.location_to_intersection_lambda.items()
                            if str(v[0]) == ROAD)
            cache = app.datahub.cache

            def receive(n):
                cache.add(DataKind.FLOW, {
                    "jtll_ddbh": detector, "ts": (FIXED_TIME - n) * 1000,
                    "ycsb_cdbh": 1, "AITC_FLOW_ID": str(n) * 32,
                }, timestamp=FIXED_TIME - 1)
                cache.add(DataKind.EXTEND, {
                    "CrossId": ROAD, "curStageNo": str(n), "time": (FIXED_TIME - 1) * 1000,
                }, timestamp=FIXED_TIME - 1)

            receive(1)
            aggregate = cache_processor.process_flow_data

            def between_windows(*args, **kwargs):
                result = aggregate(*args, **kwargs)
                if kwargs["window_seconds"] == 600:
                    receive(2)
                return result

            with patch.object(pipeline, "dqn_select", wraps=pipeline.dqn_select) as select:
                with patch.object(cache_processor, "process_flow_data", side_effect=between_windows):
                    pipeline.run_once()
                pipeline.run_once()
            requests = [c.args[0] for c in select.call_args_list if c.args[0].cross_id == ROAD]
            self.assertEqual([(sum(r.traffic_vector), sum(r.traffic_vector_duration2),
                               sum(map(len, r.extend_map.values()))) for r in requests],
                             [(1, 1, 1), (2, 2, 2)])
            traces = [row["flow_evidence"] for row in emitted(logger)
                      if row["event"] == "aitc.decision" and row["intersection_id"] == ROAD]
            self.assertEqual(len(traces), 2)
            for n, trace in enumerate(traces, 1):
                self.assertEqual(trace["primary"]["cutoff_ms"], trace["secondary"]["cutoff_ms"])
                for window in trace.values():
                    self.assertEqual(window["ids"], [str(i) * 32 for i in range(1, n + 1)])

    def test_real_pipeline_emits_one_batch_summary_without_changing_selector_or_wire(self):
        with isolated_runtime(), acceptance_application() as (app, logger):
            detector = next(detector for detector, location in app.datahub.lambdas.location_to_intersection_lambda.items()
                            if str(location[0]) == ROAD)
            app.datahub.cache.add(DataKind.FLOW, {
                "jtll_ddbh": str(detector), "ts": (FIXED_TIME - 3.5) * 1000,
                "ycsb_cdbh": "1", "ycsb_xsfx": "1B",
            }, timestamp=FIXED_TIME - 1.2)
            app.datahub.cache.add(DataKind.EXTEND, {
                "CrossId": ROAD, "curStageNo": "1", "time": (FIXED_TIME - 4) * 1000,
            }, timestamp=FIXED_TIME - 0.5)
            cache = app.datahub.cache
            with (patch.object(cache, "snapshot", wraps=cache.snapshot) as snapshot,
                  patch.object(app.decision_pipeline, "dqn_select",
                               wraps=app.decision_pipeline.dqn_select) as select):
                result = app.decision_pipeline.run_once()
            snapshot.assert_called_once_with()
            batch, = [item for item in emitted(logger) if item["event"] == "aitc.decision_batch"]
            self.assertEqual(select.call_count, 235)
            self.assertCountEqual((r["additional"]["tlLogic"]["id"] for r in result), without_platform_observations())
            self.assertNotIn("input_timebase", json.dumps(result))
            self.assertEqual(result, app.decision_pipeline.result_warehouse.snapshot())
            summary = batch["input_timebase"]
            self.assertEqual(summary["flow"]["by_road"][ROAD]["records"], 1)
            self.assertEqual(summary["flow"]["by_road"][ROAD]["cache_minus_payload_mean_seconds"], 2.3)
            self.assertEqual(summary["extend"]["by_road"][ROAD]["cache_minus_payload_mean_seconds"], 3.5)


if __name__ == "__main__":
    unittest.main()
