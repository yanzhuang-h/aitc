"""补训入口仅用mock和合成文件验证；不处理生产日志或活动经验池。"""

from contextlib import redirect_stdout
import datetime as dt
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from lib.data_ANS import experience_runtime as runtime
from lib.data_ANS.experience_release import _canonical_hash
from lib.intersection_strategy import PLATFORM_PHASE_ROAD_IDS
from lib.road_groups import TONGZHOU
from tools import backfill_experience as backfill
from tools import check_online_learning as check
from tools import run_experience_pool_now as single


class FixedDate(dt.date):
    @classmethod
    def today(cls):
        return cls(2026, 11, 17)


class ExperienceToolsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        cwd, search_path = Path.cwd(), list(sys.path)
        self.addCleanup(os.chdir, cwd)
        self.addCleanup(lambda: sys.path.__setitem__(slice(None), search_path))
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.enterContext(patch.object(runtime, "LOGS_DIR", self.root / "logs_data"))
        self.enterContext(patch.object(backfill.dt, "date", FixedDate))
        self.root.joinpath(".env").write_text("\n".join((
            "AITC_EXPERIENCE_POOL_STATE_DIR=state",
            "AITC_EXPERIENCE_POOL_ARTIFACT_DIR=daily",
            "AITC_EXPERIENCE_RUNTIME_TABLE=published.json",
            "AITC_EXPERIENCE_CROSS_INFO=cross.json",
            "AITC_EXPERIENCE_VERSIONS_DIR=versions",
            "AITC_EXPERIENCE_MANIFEST=versions/active_manifest.json",
            "AITC_FLOW_ALLOCATOR_SHADOW_LOG_DIR=shadow",
            "AITC_FLOW_ALLOCATOR_PILOT_MODE=legacy",
            "AITC_FLOW_ALLOCATOR_PILOT_ROADS=1700125",
        )))
        self.table = {"1700125": {"U": {"10": [0, 20] + [0] * 8}}}
        self.root.joinpath("published.json").write_text(json.dumps(self.table))
        versions = self.root / "versions"
        versions.mkdir()
        versions.joinpath("active_manifest.json").write_text(json.dumps({
            "active_sha256": _canonical_hash(self.table),
            "runtime_path": str(self.root / "published.json"),
        }))

    def invoke(self, module, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            code = module.main(["--root", str(self.root), *args])
        return code, output.getvalue()

    def write_pair(self, day, *, partial=False):
        start, end = runtime._source_day_bounds(dt.date.fromisoformat(day))
        for kind in ("flow", "extend"):
            folder = self.root / "logs_data" / kind
            folder.mkdir(parents=True, exist_ok=True)
            last = start + 43200 if partial and kind == "flow" else end
            (folder / f"{day}_{kind}.txt").write_text(
                "\n".join(json.dumps({"AITC_SYS_TS": t}) for t in (start, last)) + "\n")

    def _write_learning_window(self, lanes, *, windows=1):
        road, day = "1700125", "2026-11-16"
        start, end = runtime._source_day_bounds(dt.date.fromisoformat(day))
        first = end - 600 * windows + 1
        layout = {"jtll_ddbh": {"10": "U"}, "LaneNo": {"U": lanes},
                  "phase": {"1": "U", "2": "D"}, "Cycle": [[1, 2]]}
        config = self.root / "cross.json"
        config.write_text(json.dumps({road: layout}))
        self.write_pair(day)
        for kind in ("flow", "extend"):
            path = self.root / "logs_data" / kind / f"{day}_{kind}.txt"
            rows = [{"AITC_SYS_TS": start}]
            for offset in range(600 * windows):
                event = first + offset
                if kind == "extend":
                    rows.append({"CrossId": road, "curStageNo": 1 if offset % 20 < 10 else 2,
                                 "time": event * 1000, "AITC_SYS_TS": event})
                elif offset % 20 in (4, 8):
                    rows.append({"jtll_ddbh": "10", "ts": event * 1000, "AITC_SYS_TS": event,
                                 "ycsb_cdbh": 1, "ycsb_xsfx": "1B"})
            path.write_text("".join(json.dumps(r) + "\n" for r in rows))

        return road, day, config, layout

    def test_day_signature_tracks_zero_stage_without_invalidating_regular_green_updates(self):
        road, day, config, layout = self._write_learning_window({"1": "1B"})
        layout.update(phase={"1": "U", "2": "D", "3": "LR"}, Cycle=[[3, 1, 2]])
        config.write_text(json.dumps({road: layout}))
        period = {"start": "00:00", "end": "24:00", "program": "7",
                  "stage_numbers": ["3", "1", "2"], "phase_times": [15, 10, 10]}
        with patch.object(runtime, "timetable_periods", return_value=[period]):
            original = runtime._learning_inputs([road]).digests
            period["phase_times"][0] = 25
            self.assertEqual(runtime._learning_inputs([road]).digests, original)
            period["phase_times"][0] = 0
            skipped = runtime._learning_inputs([road]).digests
            self.assertNotEqual(skipped, original)
            period["phase_times"][1] += 1
            self.assertEqual(runtime._learning_inputs([road]).digests, skipped)

    def test_archive_changed_while_pool_is_serialized_never_commits(self):
        from lib.data_ANS import experience_pool

        road, day, _, _ = self._write_learning_window({"1": "1B"})
        path = self.root / "logs_data/flow" / f"{day}_flow.txt"
        build = experience_pool.ExperiencePool.build_full_pool

        def append(pool):
            result = build(pool)
            with path.open("ab") as stream:
                stream.write(b"\n")
            return result

        with patch.object(experience_pool.ExperiencePool, "build_full_pool", append):
            code, _ = self.invoke(backfill, "--roads", road, "--days", "1", "--apply")
        self.assertEqual(code, 1)
        self.assertFalse((self.root / "state/online_experience_samples.json").exists())
        self.assertFalse((self.root / "state/runs" / f"{day}.json").exists())
        self.assertTrue(runtime.run_experience_pool_day(day)["pool_committed"])

    def test_lane_change_during_release_restores_pool_and_prevents_pending_publication(self):
        from lib.data_ANS import experience_release

        road, day, config, layout = self._write_learning_window({"1": "1B"}, windows=30)
        pool = self.root / "state/online_experience_samples.json"
        pool.parent.mkdir()
        pool.write_text("{}")
        rolling = pool.with_name("online_experience_rolling.json")
        rolling.write_text("{}")
        tracked = [pool, rolling, self.root / "published.json", self.root / "versions/active_manifest.json"]
        original = [p.read_bytes() for p in tracked]
        write = experience_release._write_json_atomic
        old_config = config.read_bytes()

        def swap(path, data):
            write(path, data)
            if data.get(road, {}).get("U", {}).get("10", [0, 0])[1] == 28:
                layout["LaneNo"]["U"] = {}
                config.write_text(json.dumps({road: layout}))

        with patch.object(experience_release, "_write_json_atomic", swap):
            code, output = self.invoke(backfill, "--roads", road, "--days", "1", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("采样配置", output)
        self.assertEqual([p.read_bytes() for p in tracked], original)
        self.assertFalse((self.root / "state/runs" / f"{day}.json").exists())
        config.write_bytes(old_config)
        self.assertTrue(runtime.run_experience_pool_day(day)["table_updated"])
        self.assertEqual(json.loads(tracked[2].read_text())[road]["U"]["10"][1], 28)

    def test_incomplete_period_snapshot_identifies_target_before_scanning(self):
        with self.assertRaisesRegex(ValueError, "periods_by_road.*456"):
            runtime.normalize_raw_feedback("missing", "missing", None, {"123": {}, "456": {}},
                                           "2026-11-16", 0, 600, periods_by_road={"123": ()})

    def test_default_threshold_release_is_consumed_by_live_allocator_once(self):
        from lib.data_ANS.flow_time_allocator import allocate_from_runtime_data

        road, day, _, layout = self._write_learning_window({"1": "1B"}, windows=30)
        path = self.root / "published.json"
        self.table[road]["U"]["20"] = [0, 35] + [0] * 8
        path.write_text(json.dumps(self.table))
        (self.root / "versions/active_manifest.json").write_text(json.dumps({
            "active_sha256": _canonical_hash(self.table), "runtime_path": str(path),
        }))
        os.environ["AITC_EXPERIENCE_RUNTIME_TABLE"] = str(path)
        _, end = runtime._source_day_bounds(dt.date.fromisoformat(day))
        extend = {t: [{"CrossId": road, "time": t * 1000, "curStageNo": 1 if t % 20 < 10 else 2}]
                  for t in range(end + 1, end + 601)}
        flow = {end + 2: {"pass": {"U": [0, 17]}}}

        def demand():
            result = allocate_from_runtime_data(road, flow, extend, cross_info={road: layout},
                                                zero_demand_fallback=True)
            self.assertTrue(result["runtime_input"]["quality_passed"])
            decision = result["decisions"]["U"]
            self.assertEqual(decision["status"], "matched_capacity_threshold")
            return decision["table_green_time"], decision["capacity_at_selected_time"]

        self.assertEqual(demand(), (20, 35))
        self.assertEqual(self.invoke(backfill, "--roads", road, "--days", "1", "--apply")[0], 0)
        report = json.loads((self.root / "state/runs" / f"{day}.json").read_text())
        self.assertEqual(report["candidate_count"], 30)
        self.assertTrue(report["table_updated"])
        # 每个十分钟窗同一车道观测 60 辆。10 秒档从 20 平滑到 28，折减后仍覆盖 17 辆。
        self.assertEqual(demand(), (10, 28))
        self.assertTrue(runtime.run_experience_pool_day(day)["report_reused"])
        self.assertEqual(demand(), (10, 28))

    def _write_blocked_queue(self, day):
        queue = self.root / "logs_data/queue" / f"{day}_queue.txt"
        queue.parent.mkdir()
        _, end = runtime._source_day_bounds(dt.date.fromisoformat(day))
        queue.write_text(json.dumps({
            "jtll_ddbh": "10", "start_time": end - 1, "AITC_SYS_TS": end - 1,
            "car_nums": [{"ycsb_cdbh": 1, "queue": 8, "downstream_blocked": True}],
        }) + "\n")
        return queue

    def test_late_source_queue_rechecks_pooled_day_without_overwriting_experience(self):
        road, day, _, _ = self._write_learning_window({"1": "1B"})
        args = ["--roads", road, "--days", "1"]
        self.assertEqual(self.invoke(backfill, *args, "--apply")[0], 0)
        scheduler = runtime.ExperiencePoolScheduler()
        initial = scheduler.run_for_date(source_date=day)
        self.assertTrue(initial["report_reused"])
        self.assertEqual(initial["candidate_count"], 1)
        pool, table = self.root / "state/online_experience_samples.json", self.root / "published.json"
        before = pool.read_bytes(), table.read_bytes()
        queue = self._write_blocked_queue(day)
        self.assertNotIn("复用已有日记录", self.invoke(backfill, *args)[1])
        result = scheduler.run_for_date(source_date=day)
        self.assertEqual(result["source_day_changed"], ["queue"])
        self.assertEqual(result["candidate_count"], 0)
        self.assertEqual(result["rebuild_required_roads"], [road])
        self.assertFalse(result["pool_committed"] or result["table_updated"])
        self.assertTrue(scheduler.run_for_date(source_date=day)["report_reused"])
        # 曾用于排除样本的阻塞证据丢失，不能按“从未提供排队”重新学习。
        manifest = self.root / "state/runs" / f"{day}.json"
        saved = manifest.read_bytes()
        queue.unlink()
        for force in (False, True):
            report = runtime.run_experience_pool_day(day, recheck=force)
            self.assertEqual(report["status"], "waiting_complete_source_pair")
            self.assertEqual(report["missing"], ["queue"])
        self.assertEqual(manifest.read_bytes(), saved)
        self.assertEqual((pool.read_bytes(), table.read_bytes()), before)

    def test_truncated_queue_cannot_turn_blocked_lanes_into_samples(self):
        road, day, _, _ = self._write_learning_window({"1": "1B"})
        queue = self._write_blocked_queue(day)
        self.assertEqual(self.invoke(single, "--roads", road)[0], 0)
        manifest = self.root / "state/runs" / f"{day}.json"
        saved = manifest.read_bytes()
        self.assertEqual(json.loads(saved)["candidate_count"], 0)
        queue.write_bytes(b"")
        code, output = self.invoke(single, "--roads", road)
        self.assertEqual(code, 1)
        self.assertIn("QUEUE", output)
        self.assertEqual(manifest.read_bytes(), saved)
        self.assertFalse((self.root / "state/online_experience_samples.json").exists())

    def test_first_queue_scan_catches_bad_source_and_matching_next_day_rows(self):
        road, day, _, _ = self._write_learning_window({"1": "1B"})
        queue = self._write_blocked_queue(day)
        table = self.root / "published.json"
        before = table.read_bytes()
        queue.write_bytes(b"{bad json}\n")
        self.assertEqual(self.invoke(single, "--roads", road, "--min-samples", "1")[0], 1)
        queue.unlink()
        _, end = runtime._source_day_bounds(dt.date.fromisoformat(day))
        late = queue.with_name("2026-11-17_queue.txt")
        late.write_text(json.dumps({"jtll_ddbh": "10", "start_time": end, "AITC_SYS_TS": end + 1}) + "\n")
        result = runtime.run_experience_pool_day(day)
        self.assertEqual(result["queue_errors"], {"invalid_json_or_fields": 1})
        self.assertFalse(result["pool_committed"] or result["table_updated"])
        self.assertFalse((self.root / "state/online_experience_samples.json").exists())
        self.assertFalse((self.root / "state/runs" / f"{day}.json").exists())
        self.assertEqual(table.read_bytes(), before)
        # 次日仍在追加的半行不参与归一化。其他检测器和昨日窗外的坏记录也不拦本路口。
        late.write_text('{"start_time":')
        queue.write_text(json.dumps({"jtll_ddbh": "other", "start_time": end}) + "\n"
                         + json.dumps({"jtll_ddbh": "10", "start_time": end + 1}) + "\n")
        result = runtime.run_experience_pool_day(day)
        self.assertTrue(result["pool_committed"])
        self.assertEqual(result["candidate_count"], 1)
        self.assertGreater(result["next_day_input"]["queue"]["deferred_tail_bytes"], 0)

    def test_queue_errors_only_defer_the_affected_road(self):
        road, day, config, layout = self._write_learning_window({"1": "1B"})
        healthy = "1700344"
        config.write_text(json.dumps({road: layout, healthy: {**layout, "jtll_ddbh": {"11": "U"}}}))
        for kind in ("flow", "extend"):
            path = self.root / "logs_data" / kind / f"{day}_{kind}.txt"
            original = path.read_text()
            path.write_text(original + original.replace(road, healthy).replace('"jtll_ddbh": "10"', '"jtll_ddbh": "11"'))
        queue = self._write_blocked_queue(day)
        good = queue.read_text()
        queue.write_text(good.replace('"ycsb_cdbh": 1', '"ycsb_cdbh": 9'))
        self.invoke(single, "--roads", f"{road},{healthy}")
        result = json.loads((self.root / "state/runs" / f"{day}.json").read_text())
        self.assertEqual(result["queue_error_roads"], [road])
        self.assertEqual(result["learning_coverage"][road]["status"], "invalid_queue")
        self.assertEqual(result["pool_collection_road_ids"], [healthy])
        self.assertEqual(result["candidate_count"], 1)
        self.assertTrue(result["pool_committed"])
        queue.write_text(good)
        result = runtime.run_experience_pool_day(day)
        self.assertNotIn("queue_error_roads", result)
        self.assertEqual(result["candidate_count"], 1)
        self.assertEqual(result["pool_collection_road_ids"], sorted([healthy, road]))

    def test_corrupt_queue_replacement_cannot_admit_previously_blocked_samples(self):
        road, day, _, _ = self._write_learning_window({"1": "1B"})
        queue = self._write_blocked_queue(day)
        good = queue.read_bytes()
        self.assertEqual(self.invoke(single, "--roads", road)[0], 0)
        manifest = self.root / "state/runs" / f"{day}.json"
        table = self.root / "published.json"
        saved = manifest.read_bytes(), table.read_bytes()
        self.assertEqual(json.loads(saved[0])["candidate_count"], 0)
        unblocked = good.replace(b'true', b'false')
        for malformed, cause in (
            (good.replace(b'"ycsb_cdbh": 1', b'"ycsb_cdbh": 9'), "invalid_lane"),
            (unblocked + unblocked.replace(b'"queue": 8', b'"queue": 9'), "conflicting_lane_second"),
            (good.replace(b'"car_nums"', b'"brokenxx"'), "invalid_json_or_fields"),
            (good.replace(b'"queue"', b'"queue_broken"'), "invalid_lane_value"),
            (good.replace(b'[{', b' {').replace(b'}]', b'} '), "invalid_lane_rows"),
        ):
            with self.subTest(cause=cause):
                self.assertGreaterEqual(len(malformed), len(good))
                queue.write_bytes(malformed)
                for force in (False, True):
                    result = runtime.run_experience_pool_day(day, recheck=force)
                    self.assertEqual(result["status"], "waiting_complete_source_pair")
                    self.assertEqual(result["unreadable"], ["queue"])
                    self.assertEqual(result["queue_errors"], {cause: 1})
                    self.assertFalse(result["pool_committed"] or result["table_updated"])
                self.assertEqual((manifest.read_bytes(), table.read_bytes()), saved)
                self.assertFalse((self.root / "state/online_experience_samples.json").exists())
        queue.write_bytes(good)
        self.assertEqual(runtime.run_experience_pool_day(day)["candidate_count"], 0)
        self.assertTrue(runtime.run_experience_pool_day(day)["report_reused"])

    def test_recheck_replaced_sources_and_adopt_unfingerprinted_day_once(self):
        road, day, _, _ = self._write_learning_window({"1": "1B"})
        self.assertEqual(self.invoke(backfill, "--roads", road, "--days", "1", "--apply")[0], 0)
        manifest = self.root / "state/runs" / f"{day}.json"
        saved = json.loads(manifest.read_text())
        saved.pop("source_day_input", None)
        manifest.write_text(json.dumps(saved))
        pool = self.root / "state/online_experience_samples.json"
        original = json.loads(pool.read_text())
        self.assertNotIn("report_reused", runtime.run_experience_pool_day(day))
        self.assertTrue(runtime.run_experience_pool_day(day)["report_reused"])
        for kind in ("flow", "extend"):
            path = self.root / "logs_data" / kind / f"{day}_{kind}.txt"
            replacement = path.with_suffix(".new")
            replacement.write_bytes(path.read_bytes())
            replacement.replace(path)
            result = runtime.run_experience_pool_day(day)
            self.assertEqual(result["source_day_changed"], [kind])
            self.assertFalse(result["table_updated"])
            self.assertEqual(json.loads(pool.read_text()), original)

    def test_source_queue_arriving_during_scan_prevents_commit(self):
        road, day, _, _ = self._write_learning_window({"1": "1B"})
        queue = self.root / "logs_data/queue" / f"{day}_queue.txt"
        queue.parent.mkdir()
        normalize = runtime.normalize_raw_feedback

        def append_queue(**kwargs):
            result = normalize(**kwargs)
            queue.touch()
            return result

        with patch.object(runtime, "normalize_raw_feedback", side_effect=append_queue):
            self.assertEqual(self.invoke(backfill, "--roads", road, "--days", "1", "--apply")[0], 1)
        self.assertFalse((self.root / "state/runs" / f"{day}.json").exists())
        self.assertFalse((self.root / "state/online_experience_samples.json").exists())

    def test_daily_rechecks_corrected_mapping_then_protects_already_pooled_samples(self):
        road, day, config, layout = self._write_learning_window({})
        args = ["--roads", road, "--days", "1"]
        manifest = self.root / "state/runs" / f"{day}.json"
        original = (self.root / "published.json").read_bytes()
        code, output = self.invoke(backfill, *args, "--apply")
        self.assertEqual(code, 0)
        self.assertIn("缺映射", output)
        first_run = json.loads(manifest.read_text())
        empty = first_run["learning_coverage"][road]
        self.assertEqual(empty["status"], "missing_lane_mapping")
        self.assertEqual(empty["stable_windows"], 1)
        self.assertEqual(empty["invalid_lane"], 60)
        self.assertEqual(empty["missing_lane_directions"], ["U"])
        self.assertFalse(first_run["pool_committed"])

        layout["LaneNo"]["U"] = {"1": "1B"}
        config.write_text(json.dumps({road: layout}))
        self.assertNotIn("复用已有日记录", self.invoke(backfill, *args)[1])
        resumed = runtime.ExperiencePoolScheduler().run_for_date(source_date=day)
        self.assertEqual(resumed["learning_input_changed"], [road])
        self.assertEqual(resumed["learning_coverage"][road]["status"], "qualified")
        self.assertEqual(resumed["candidate_count"], 1)
        self.assertTrue(resumed["pool_committed"])
        self.assertFalse(resumed["table_updated"])  # 单个样本没有达到默认的30条。
        pool = self.root / "state/online_experience_samples.json"
        saved = pool.read_bytes()
        config.write_text(json.dumps({road: {**layout, "label": "忽略展示信息"}}, sort_keys=True))
        self.assertIn("复用已有日记录", self.invoke(backfill, *args)[1])
        self.assertTrue(runtime.run_experience_pool_day(day)["report_reused"])

        layout["LaneNo"]["U"] = {"1": "3A"}
        config.write_text(json.dumps({road: layout}))
        conflict = runtime.run_experience_pool_day(day)
        self.assertEqual(conflict["learning_coverage"][road]["status"], "no_eligible_lanes")
        self.assertEqual(conflict["rebuild_required_roads"], [road])
        self.assertFalse(conflict["pool_committed"])
        self.assertEqual(pool.read_bytes(), saved)
        self.assertEqual((self.root / "published.json").read_bytes(), original)

    def test_effective_chain_and_only_requested_layout_invalidate_daily_results(self):
        road, other = "1700125", "1700447"
        day = "2026-11-16"
        self.write_pair(day)
        config = self.root / "cross.json"
        roads = {r: {"jtll_ddbh": {r: "U"}, "phase": {"1": "U", "2": "D"},
                     "LaneNo": {"U": {"1": "1B"}}} for r in [road, other]}
        config.write_text(json.dumps(roads))
        args = ["--roads", road, "--days", "1"]
        period = {"start": "00:00", "end": "24:00", "stage_numbers": ["1", "2"], "phase_times": [36, 44]}
        with patch.object(runtime, "timetable_periods", return_value=[period]):
            self.assertEqual(self.invoke(backfill, *args, "--apply")[0], 0)
            manifest = self.root / "state/runs" / f"{day}.json"
            self.assertEqual(json.loads(manifest.read_text())["learning_coverage"][road]["status"],
                             "no_stable_windows")
            roads[other]["LaneNo"] = {}
            config.write_text(json.dumps(roads))
            period["phase_times"] = [37, 43]
            self.assertTrue(runtime.run_experience_pool_day(day)["report_reused"])
            period["stage_numbers"] = ["2", "1"]
            self.assertEqual(runtime.run_experience_pool_day(day)["learning_input_changed"], [road])
            saved = json.loads(manifest.read_text())
            del saved["learning_input_sha256"]
            manifest.write_text(json.dumps(saved))
            self.assertNotIn("report_reused", runtime.run_experience_pool_day(day))
            self.assertTrue(runtime.run_experience_pool_day(day)["report_reused"])
            roads[road]["phase"]["1"] = "R"
            config.write_text(json.dumps(roads))
            self.assertNotIn("复用已有日记录", self.invoke(backfill, *args)[1])
            old = manifest.read_bytes()
            (self.root / "logs_data/flow" / f"{day}_flow.txt").unlink()
            self.assertEqual(runtime.run_experience_pool_day(day)["status"], "waiting_complete_source_pair")
            self.assertEqual(manifest.read_bytes(), old)

    def test_unversioned_day_does_not_mix_new_samples_into_old_history(self):
        day, road = "2026-11-16", "1700125"
        self.write_pair(day)
        (self.root / "cross.json").write_text(json.dumps({road: {"LaneNo": {"U": {"1": "1B"}}}}))
        manifest = self.root / "state/runs" / f"{day}.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps({"status": "completed_no_qualified_samples", "target_road_ids": [road]}))
        sample = {"CrossId": road, "direction": "U", "actual_green_time": 10,
                  "source_date": day, "source_window_start": 1000, "quality_gate_passed": True,
                  "capacity_lane_indexes": [1], "candidate_observed_flow": [0, 50] + [0] * 8}
        with patch.object(runtime, "normalize_raw_feedback", return_value=([sample], {})):
            for extra in [(), ("--force",), ()]:
                code, output = self.invoke(single, "--roads", road, *extra)
                self.assertEqual(code, 1)
                self.assertIn("需核对历史配置", output)
                report = json.loads(manifest.read_text())
                self.assertEqual(report["unverified_history_roads"], [road])
                self.assertEqual(report["rebuild_required_roads"], [road])
                self.assertFalse(report["pool_committed"])
                self.assertFalse((self.root / "state/online_experience_samples.json").exists())

    def test_configuration_replaced_mid_scan_does_not_commit_or_mark_complete(self):
        road, day = "1700125", "2026-11-16"
        self.write_pair(day)
        config = self.root / "cross.json"
        config.write_text(json.dumps({road: {"jtll_ddbh": {"10": "U"}}}))

        def replace(**kwargs):
            config.write_text(json.dumps({road: {"jtll_ddbh": {"11": "L"}}}))
            return [], {}

        with patch.object(runtime, "normalize_raw_feedback", side_effect=replace):
            code, output = self.invoke(backfill, "--roads", road, "--days", "1", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("采样配置有变化", output)
        self.assertFalse((self.root / "state/runs" / f"{day}.json").exists())
        self.assertFalse((self.root / "state/online_experience_samples.json").exists())
        self.assertFalse((self.root / "daily" / day).exists())

    def test_midnight_event_day_shared_by_backfill_and_scheduler(self):
        day, tomorrow = "2026-11-16", "2026-11-17"
        start, end = runtime._source_day_bounds(dt.date.fromisoformat(day))
        first = end - 599
        self.root.joinpath("cross.json").write_text(json.dumps({
            "1700125": {"jtll_ddbh": {"10": "U"}, "LaneNo": {"U": {"1": "1B"}},
                        "phase": {"1": "U", "2": "D"}, "Cycle": [[1, 2]]},
        }))

        def write(kind, date, rows):
            folder = self.root / "logs_data" / kind
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{date}_{kind}.txt"
            path.write_text("".join(json.dumps(r) + "\n" for r in rows))
            return path

        def passage(event, recorded):
            return {"jtll_ddbh": "10", "ycsb_cdbh": 1, "ycsb_xsfx": "1B",
                    "ts": event * 1000 + 999, "AITC_SYS_TS": recorded}

        def stage(event, recorded):
            return {"CrossId": "1700125", "curStageNo": 1 if (event - first) % 20 < 10 else 2,
                    "time": event * 1000, "AITC_SYS_TS": recorded}

        passages = [passage(first + i, first + i) for i in range(8, 600, 20)]
        # 整秒值与等价毫秒值属于同一记录，同秒的 .999 过车仍要独立计数。
        same_second = {**passages[0], "ts": first + 8}
        write("flow", day, [{"AITC_SYS_TS": start}, same_second] + passages[:-1])
        write("extend", day, [{"AITC_SYS_TS": start}] +
              [stage(t, t) for t in range(first, end - 3)])
        # 先来次日正常车，再来前一日迟到和重复报文。日志时间缺失的记录不能作跨日补证。
        next_flow = write("flow", tomorrow, [
            passage(end + 1, end + 1), {**passages[-1], "AITC_SYS_TS": end + 11},
            {**passages[0], "AITC_SYS_TS": end + 12}, passage(end, end + 13),
            {**same_second, "ts": (first + 8) * 1000, "AITC_SYS_TS": end + 13},
            passage(end - 1, None), {"AITC_SYS_TS": end + 86400},
        ])
        write("extend", tomorrow, [stage(end + 1, end + 1), stage(end - 4, end + 9)] +
              [stage(t, end + 11) for t in range(end - 3, end + 1)] + [{"AITC_SYS_TS": end + 86400}])

        args = ["--roads", "1700125", "--min-samples", "1", "--apply", "--days", "1"]
        code, output = self.invoke(backfill, *args)
        self.assertEqual(code, 0)
        self.assertIn("FLOW 4 条", output)
        daily = self.root / "daily"
        audit = json.loads((daily / day / "normalization_report.json").read_text())
        late = audit["next_day_input"]
        self.assertEqual(late["flow"]["first_log_time"], end + 11)
        self.assertEqual(late["flow"]["last_log_time"], end + 13)
        self.assertEqual(late["extend"]["matched"], 6)
        self.assertEqual(late["extend"]["stage_context"], 1)
        self.assertEqual(late["queue"]["status"], "missing")
        self.assertEqual(audit["cleaning"]["totals"]["flow"]["duplicate"], 2)
        self.assertEqual(audit["cleaning"]["totals"]["extend"]["duplicate"], 1)
        self.assertEqual(audit["cleaning"]["crosses"]["1700125"]["stage_coverage"]["end"], end + 1)
        samples = json.loads((daily / day / "near_capacity_candidates.json").read_text())
        self.assertEqual(samples["roads"]["1700125"]["directions"]["U"]["10"][0]["flow"][1], 32)

        pool, table = self.root / "state/online_experience_samples.json", self.root / "published.json"
        state = json.loads(pool.read_text()), table.read_bytes()
        scheduler = runtime.ExperiencePoolScheduler()
        self.assertTrue(scheduler.run_for_date(run_date=dt.date.fromisoformat(tomorrow))["report_reused"])
        self.assertEqual(self.invoke(backfill, *args, "--force")[0], 0)
        # 次日首窗可参考先前灯态，但只计入次日过车。
        scheduler.run_for_date(source_date=tomorrow)
        second = json.loads((daily / tomorrow / "normalization_report.json").read_text())
        self.assertEqual(second["cleaning"]["totals"]["flow"]["accepted"], 1)
        self.assertEqual((json.loads(pool.read_text()), table.read_bytes()), state)

        with next_flow.open("a") as stream:
            stream.write(json.dumps(passage(end - 2, end + 14)) + "\n")
        code, output = self.invoke(backfill, *args)
        self.assertEqual(code, 1)
        self.assertIn("次日归档变化，已重新取证: flow", output)
        self.assertIn("需要顺序重建的路口: 1700125", output)
        self.assertEqual((json.loads(pool.read_text()), table.read_bytes()), state)

    def test_added_next_day_context_and_queue_recheck_completed_day(self):
        day, tomorrow = "2026-11-16", "2026-11-17"
        start, end = runtime._source_day_bounds(dt.date.fromisoformat(day))
        first = end - 599
        self.root.joinpath("cross.json").write_text(json.dumps({
            "1700125": {"jtll_ddbh": {"10": "U"}, "LaneNo": {"U": {"1": "1B"}},
                        "phase": {"1": "U", "2": "D"}, "Cycle": [[1, 2]]},
        }))

        def write(kind, date, rows):
            folder = self.root / "logs_data" / kind
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{date}_{kind}.txt"
            path.write_text("".join(json.dumps(r) + "\n" for r in rows))
            return path

        def stage(event, logged):
            return {"CrossId": "1700125", "time": event * 1000,
                    "curStageNo": 1 if (event - first - 74) % 180 < 90 else 2,
                    "AITC_SYS_TS": logged}

        def queue(event):
            return {"jtll_ddbh": "10", "start_time": event, "AITC_SYS_TS": end + 11,
                    "car_nums": [{"ycsb_cdbh": 1, "queue": 8, "downstream_blocked": True}]}

        write("flow", day, [{"AITC_SYS_TS": start}] + [
            {"jtll_ddbh": "10", "ycsb_cdbh": 1, "ycsb_xsfx": "1B",
             "ts": first + i, "AITC_SYS_TS": first + i} for i in (163, 343, 523)
        ])
        write("extend", day, [{"AITC_SYS_TS": start}] +
              [stage(t, t) for t in range(first, end + 1)])
        args = ["--roads", "1700125", "--min-samples", "1", "--apply", "--days", "1"]
        self.assertEqual(self.invoke(backfill, *args)[0], 0)
        daily = self.root / "daily" / day
        self.assertEqual(json.loads((daily / "observations.json").read_text()), [])
        # 补档后最后一个周期跨过零点，队列有阻塞，灯态完整但不能学习。
        write("extend", tomorrow, [stage(start - 151, end + 1), stage(start - 150, end + 2)] +
              [stage(t, t) for t in range(end + 1, end + 152)])
        path = write("queue", tomorrow, [queue(start - 11), queue(start - 10), queue(end - 1)])
        result = runtime.ExperiencePoolScheduler().run_for_date(source_date=day)
        self.assertEqual(result["next_day_changed"], ["extend", "queue"])
        self.assertEqual(result["next_day_input"]["queue"]["matched"], 2)
        self.assertEqual(result["next_day_input"]["extend"]["matched"], 151)
        self.assertEqual(result["next_day_input"]["extend"]["stage_context"], 150)
        observation = json.loads((daily / "observations.json").read_text())[0]
        self.assertTrue(observation["cycle_evidence"]["cycle_observation_expanded"])
        self.assertTrue(observation["downstream_blocked"])
        self.assertFalse(observation["capacity_lane_indexes"])
        self.assertEqual(result["candidate_count"], 0)
        # 末行写到一半时保留原日记录，写完后普通重试即可。
        manifest = self.root / "state" / "runs" / f"{day}.json"
        original = manifest.read_bytes()
        line = json.dumps(queue(start - 10))
        path.write_text(line[:-1])
        self.assertEqual(self.invoke(backfill, *args)[0], 1)
        self.assertEqual(manifest.read_bytes(), original)
        path.write_text(line + "\n")
        self.assertEqual(self.invoke(backfill, *args)[0], 0)
        self.assertEqual(json.loads(manifest.read_text())["candidate_count"], 1)
        self.assertTrue(runtime.ExperiencePoolScheduler().run_for_date(source_date=day)["report_reused"])
        # 活跃文件仅在末尾追加了半行，已齐的前缀仍可用，不将半行当坏数据。
        with path.open("a") as stream:
            stream.write(line[:-1])
        code, output = self.invoke(backfill, *args)
        self.assertEqual(code, 0)
        self.assertIn("末行未写完", output)
        item = json.loads(manifest.read_text())["next_day_input"]["queue"]
        self.assertEqual(item["deferred_tail_bytes"], len(line) - 1)
        self.assertEqual(item["invalid"], 0)
        with path.open("a") as stream:
            stream.write("}\n")
        result = runtime.ExperiencePoolScheduler().run_for_date(source_date=day)
        self.assertEqual(result["next_day_input"]["queue"]["matched"], 2)
        self.assertNotIn("deferred_tail_bytes", result["next_day_input"]["queue"])
        saved = manifest.read_bytes()
        path.rename(path.with_suffix(".absent"))
        code, output = self.invoke(backfill, *args)
        self.assertEqual(code, 1)
        self.assertIn("此前已读的次日文件现已缺失", output)
        self.assertEqual(manifest.read_bytes(), saved)

    def test_apply_rechecks_pair_after_lock_and_keeps_previous_run(self):
        self.write_pair("2026-11-16")
        record = self.root / "state" / "runs" / "2026-11-16.json"
        record.parent.mkdir(parents=True)
        record.write_text('{"status":"completed","target_road_ids":["1700125"]}')
        original = record.read_bytes()
        wait = {"status": "waiting_complete_source_pair", "incomplete": ["extend"]}
        with patch.object(runtime, "_source_pair_status", side_effect=[None, wait]), \
                patch.object(runtime, "normalize_raw_feedback") as normalize:
            code, output = self.invoke(single, "--roads", "1700125", "--force")
        normalize.assert_not_called()
        self.assertEqual(code, 1)
        self.assertIn("锁内复查", output)
        self.assertEqual(record.read_bytes(), original)

    def test_missing_while_waiting_for_lock_preserves_completed_day_and_normal_retry(self):
        self.write_pair("2026-11-16")
        record = self.root / "state" / "runs" / "2026-11-16.json"
        record.parent.mkdir(parents=True)
        record.write_text('{"status":"completed","target_road_ids":["1700125"]}')
        original = record.read_bytes()
        check = runtime._source_pair_status

        def remove_after_preview(paths, day):
            outcome = check(paths, day)
            paths["flow"].unlink(missing_ok=True)
            return outcome

        with patch.object(runtime, "_source_pair_status", side_effect=remove_after_preview):
            self.assertEqual(self.invoke(single, "--roads", "1700125", "--force")[0], 1)
        with patch.object(runtime, "normalize_raw_feedback") as normalize:
            code, output = self.invoke(single, "--roads", "1700125")
            self.assertEqual(code, 0)
            self.assertIn("reused_existing_report", output)
            self.assertIn("未核验当时配置", output)
            normalize.assert_not_called()
        self.assertEqual(record.read_bytes(), original)

    def test_incomplete_edges_and_replacement_during_normalization_block_commit(self):
        day = "2026-11-16"
        self.write_pair(day)
        path = self.root / "logs_data" / "flow" / f"{day}_flow.txt"
        original = path.read_bytes()
        for broken in (original.splitlines()[-1], original + b'\n{"AITC_SYS_TS":', b'}\n' + original):
            with self.subTest(broken=broken):
                path.write_bytes(broken)
                self.assertEqual(self.invoke(single, "--roads", "1700125")[0], 1)
        path.write_bytes(original)
        self.root.joinpath("cross.json").write_text(json.dumps({
            "1700125": {"LaneNo": {"U": {"1": "1B"}}},
        }))

        def normalize(**kwargs):
            staged = path.with_suffix(".copy")
            staged.write_bytes(original)
            staged.replace(path)
            return [], {}

        with patch.object(runtime, "normalize_raw_feedback", side_effect=normalize) as run:
            self.assertEqual(self.invoke(single, "--roads", "1700125")[0], 1)
            run.assert_called_once()
        self.assertFalse((self.root / "state" / "runs" / f"{day}.json").exists())
        self.assertFalse((self.root / "daily" / day).exists())

    def test_next_day_sources_share_one_snapshot_before_the_first_parser_runs(self):
        day, tomorrow = "2026-11-16", "2026-11-17"
        self.write_pair(day)
        self.write_pair(tomorrow)
        self.root.joinpath("cross.json").write_text(json.dumps({
            "1700125": {"LaneNo": {"U": {"1": "1B"}}},
        }))
        path = self.root / "logs_data" / "extend" / f"{tomorrow}_extend.txt"
        _, end = runtime._source_day_bounds(dt.date.fromisoformat(day))
        delayed = json.dumps({"time": end, "AITC_SYS_TS": end + 1})

        def normalize(**kwargs):
            list(kwargs["input_rows"]["flow"])
            with path.open("a") as stream:
                stream.write("\n" + delayed)
            self.assertEqual(len(list(kwargs["input_rows"]["extend"])), 2)
            return [], {}

        with patch.object(runtime, "normalize_raw_feedback", side_effect=normalize) as run:
            self.invoke(single, "--roads", "1700125")
            run.assert_called_once()

    def test_half_day_is_not_committed_and_retry_matches_complete_first_run(self):
        day = "2026-11-16"
        self.root.joinpath("cross.json").write_text(json.dumps({
            "1700125": {"LaneNo": {"U": {"1": "1B"}}},
        }))
        args = ["--roads", "1700125", "--min-samples", "1"]
        self.write_pair(day, partial=True)
        with patch.object(runtime, "normalize_raw_feedback") as normalize:
            code, output = self.invoke(backfill, "--days", "1", "--apply", *args)
            self.assertEqual(code, 1)
            self.assertIn("FLOW 未收齐", output)
            self.assertEqual(self.invoke(single, "--force", *args)[0], 1)
            normalize.assert_not_called()
        self.assertFalse((self.root / "state" / "runs" / f"{day}.json").exists())
        self.assertFalse((self.root / "state" / "online_experience_samples.json").exists())

        self.write_pair(day)
        sample = {"CrossId": "1700125", "direction": "U", "actual_green_time": 10,
                  "source_date": day, "source_window_start": 1000,
                  "quality_gate_passed": True, "capacity_lane_indexes": [1],
                  "candidate_observed_flow": [0, 50] + [0] * 8}
        pool = self.root / "state" / "online_experience_samples.json"
        published = self.root / "published.json"
        with patch.object(runtime, "normalize_raw_feedback", return_value=([sample], {})):
            self.assertEqual(self.invoke(single, *args)[0], 0)
            after = (json.loads(pool.read_text()), published.read_bytes())
            self.assertEqual(self.invoke(single, *args)[0], 0)
            self.assertEqual(self.invoke(single, "--force", *args)[0], 0)
            self.assertEqual((json.loads(pool.read_text()), published.read_bytes()), after)

            fresh = self.root / "fresh"
            fresh.mkdir()
            (fresh / "published.json").write_text(json.dumps(self.table))
            with patch.dict(os.environ, {
                "AITC_EXPERIENCE_POOL_STATE_DIR": str(fresh),
                "AITC_EXPERIENCE_RUNTIME_TABLE": str(fresh / "published.json"),
                "AITC_EXPERIENCE_VERSIONS_DIR": str(fresh / "versions"),
                "AITC_EXPERIENCE_MANIFEST": str(fresh / "versions" / "active_manifest.json"),
            }):
                self.assertEqual(self.invoke(single, *args)[0], 0)
            self.assertEqual((json.loads((fresh / pool.name).read_text()), (fresh / published.name).read_bytes()), after)

        # 相同来源标识下，车道流量变化也要求重建。普通重跑不得掩盖提示。
        corrected = {**sample, "candidate_observed_flow": [0, 51] + [0] * 8}
        with patch.object(runtime, "normalize_raw_feedback", return_value=([corrected], {})) as normalize:
            for flags in [("--force",), ()]:
                code, output = self.invoke(single, *flags, *args)
                self.assertEqual(code, 1)
                self.assertIn("需要顺序重建的路口: 1700125", output)
            normalize.assert_called_once()
            self.assertEqual((json.loads(pool.read_text()), published.read_bytes()), after)

        # 老版本已入池的日期不能通过 --force 补加权，应点名需要按日期重建的路口。
        late = {**sample, "source_window_start": 1600}
        with patch.object(runtime, "normalize_raw_feedback", return_value=([sample, late], {})):
            code, output = self.invoke(single, "--force", *args)
            self.assertEqual(code, 1)
            self.assertIn("需要顺序重建的路口: 1700125", output)
            self.assertEqual((json.loads(pool.read_text()), published.read_bytes()), after)

        # 同一天首次补录的其他路口仍可正常参与。
        cross = json.loads(self.root.joinpath("cross.json").read_text())
        cross["1700240"] = cross["1700125"]
        self.root.joinpath("cross.json").write_text(json.dumps(cross))
        other = {**sample, "CrossId": "1700240"}
        with patch.object(runtime, "normalize_raw_feedback", return_value=([sample, late, other], {})):
            code, output = self.invoke(single, "--roads", "1700125,1700240", "--force")
            self.assertEqual(code, 1)
            self.assertIn("需要顺序重建的路口: 1700125", output)
            roads = json.loads(pool.read_text())["roads"]
            self.assertIn("1700240", roads)
            self.assertEqual(roads["1700125"], after[0]["roads"]["1700125"])
            code, output = self.invoke(single, "--roads", "1700125,1700240")
            self.assertEqual(code, 1)
            self.assertIn("需要顺序重建的路口: 1700125", output)

    def test_default_week_preview_covers_online_roads_without_running_or_writing(self):
        before = {str(path): path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        with patch.object(runtime, "run_experience_pool_day") as run, \
                patch.object(runtime, "_run_paths", wraps=runtime._run_paths) as paths:
            code, output = self.invoke(backfill)
        run.assert_not_called()
        self.assertEqual(code, 0)
        self.assertEqual([str(call.args[0]) for call in paths.call_args_list],
                         [f"2026-11-{day:02d}" for day in range(10, 17)])
        roads = set(os.environ["AITC_EXPERIENCE_POOL_ROADS"].split(","))
        self.assertEqual(roads, set(PLATFORM_PHASE_ROAD_IDS))
        self.assertNotIn("1300068", roads)
        self.assertIn(f"范围: 共{len(roads)}个", output)
        self.assertIn(f"通州{len(set(roads) & TONGZHOU)}个", output)
        self.assertEqual(os.environ["AITC_EXPERIENCE_POOL_MIN_SAMPLES"], "30")
        self.assertIn(f"发布运行表: {self.root / 'published.json'}", output)
        self.assertIn(str(self.root / "versions" / "active_manifest.json"), output)
        after = {str(path): path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        self.assertEqual(after, before)

    def test_preview_reports_automatic_source_pair_checks(self):
        log_dir = self.root / "logs_data"
        self.write_pair("2026-11-16")
        for kind in ("flow", "extend"):
            directory = log_dir / kind
            (directory / f"2026-11-15_{kind}.txt").touch()
        (log_dir / "flow" / "2026-11-13_flow.txt").mkdir()

        with patch.object(runtime, "run_experience_pool_day") as run:
            code, output = self.invoke(backfill, "--days", "4")
        run.assert_not_called()
        self.assertEqual(code, 0)
        self.assertIn("[2026-11-13] 自动补跑预检=待收齐（EXTEND 缺文件、FLOW 无法读取）", output)
        self.assertIn("[2026-11-14] 自动补跑预检=待收齐（FLOW/EXTEND 缺文件）", output)
        self.assertIn("[2026-11-15] 自动补跑预检=待收齐（FLOW/EXTEND 未收齐）", output)
        self.assertIn("[2026-11-16] 自动补跑预检=通过首尾检查", output)

    def test_explicit_dates_and_road_scope_are_preserved(self):
        self.write_pair("2026-11-12")
        self.write_pair("2026-11-13")
        with patch.object(runtime, "run_experience_pool_day", return_value={"status": "completed"}) as run:
            code, _output = self.invoke(
                backfill, "--start", "2026-11-12", "--end", "2026-11-13",
                "--roads", "1700125,1700240", "--apply",
            )
        self.assertEqual(code, 0)
        self.assertEqual([str(call.args[0]) for call in run.call_args_list], ["2026-11-12", "2026-11-13"])
        self.assertTrue(all(call.kwargs == {"recheck": False} for call in run.call_args_list))
        self.assertEqual(os.environ["AITC_EXPERIENCE_POOL_ROADS"], "1700125,1700240")

    def test_force_requests_locked_recheck_without_deleting_day_record(self):
        self.write_pair("2026-11-16")
        record = self.root / "state" / "runs" / "2026-11-16.json"
        record.parent.mkdir(parents=True)
        record.write_text('{"status":"completed","target_road_ids":["1700125"]}')
        original = record.read_bytes()
        with patch.object(runtime, "run_experience_pool_day",
                          return_value={"status": "skipped_missing_source_data"}) as run:
            code, _output = self.invoke(backfill, "--days", "1", "--roads", "tongzhou", "--force", "--apply")
        self.assertEqual(code, 1)
        self.assertEqual(run.call_args.kwargs, {"recheck": True})
        self.assertEqual(record.read_bytes(), original)
        self.assertIn("1700125", os.environ["AITC_EXPERIENCE_POOL_ROADS"].split(","))

    def test_backfill_reports_reused_day_without_claiming_a_publication(self):
        self.write_pair("2026-11-16")
        for previous_status, expected_exit in [("completed_table_updated", 0), ("skipped_missing_source_data", 1)]:
            with self.subTest(previous_status=previous_status), patch.object(
                runtime, "run_experience_pool_day", return_value={
                    "status": previous_status,
                    "report_reused": True,
                    "table_updated": previous_status == "completed_table_updated",
                },
            ):
                code, output = self.invoke(backfill, "--days", "1", "--roads", "tongzhou", "--apply")
            self.assertEqual(code, expected_exit)
            self.assertIn("status=reused_existing_report", output)
            self.assertIn("table_updated=False", output)

    def test_existing_environment_overrides_dotenv_and_reports_different_read_table(self):
        os.environ["AITC_EXPERIENCE_RUNTIME_TABLE"] = "explicit.json"
        os.environ["AITC_FLOW_ALLOCATOR_SHADOW_TABLE"] = "comparison.json"
        _code, output = self.invoke(backfill, "--days", "1", "--roads", "tongzhou")
        self.assertIn(f"发布运行表: {self.root / 'explicit.json'}", output)
        self.assertIn(f"分配器实际读取另一份表: {self.root / 'comparison.json'}", output)
        self.assertIn("1700125", os.environ["AITC_EXPERIENCE_POOL_ROADS"].split(","))

    def test_all_keeps_legacy_registration_scope(self):
        folder = self.root / "lib"
        folder.mkdir()
        folder.joinpath("plan_id_overrides.json").write_text('{"1700240": 1}')
        _code, _output = self.invoke(backfill, "--days", "1", "--roads", "all")
        self.assertEqual(os.environ["AITC_EXPERIENCE_POOL_ROADS"], "1700240")

    def test_invalid_ranges_or_thresholds_fail_before_execution(self):
        cases = [
            ["--start", "2026-11-12"],
            ["--start", "2026-11-13", "--end", "2026-11-12"],
            ["--start", "2026-11-12", "--end", "2026-11-13", "--days", "7"],
            ["--days", "0"], ["--min-samples", "0"], ["--roads", ",,"],
        ]
        for args in cases:
            with self.subTest(args=args), patch.object(runtime, "run_experience_pool_day") as run, \
                    redirect_stdout(io.StringIO()), patch("sys.stderr", io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    self.invoke(backfill, *args)
                self.assertEqual(error.exception.code, 2)
                run.assert_not_called()

    def test_single_day_tool_delegates_to_shared_production_defaults(self):
        with patch.object(backfill, "main", return_value=0) as delegate:
            code = single.main(["--root", str(self.root)])
        self.assertEqual(code, 0)
        args = delegate.call_args.args[0]
        self.assertEqual(args[args.index("--start") + 1], "2026-11-16")
        self.assertEqual(args[args.index("--end") + 1], "2026-11-16")
        self.assertEqual(args[args.index("--min-samples") + 1], "30")
        self.assertIn("--apply", args)

    def test_streaming_helpers_keep_only_latest_road_record_and_count_bad_lines(self):
        shadow = self.root / "shadow"
        shadow.mkdir()
        latest = shadow / "flow_time_allocator_2026-11-16.jsonl"
        latest.write_text('\n'.join((
            '{"road_id":"1700125","selected_schedule_source":"legacy"}',
            '{"road_id":"1700125","selected_schedule_source":"new"}',
            '[]', '{"unfinished":',
        )))
        log = self.root / "server.log"
        log.write_text('prefix {"fallback_source": "timetable"}\nprefix {"fallback_source":"timetable"}\n')
        with patch.object(Path, "read_text", side_effect=AssertionError("large logs must stream")):
            file, summary, invalid = check._load_shadow_summary(shadow)
            fallback = check._fallback_stats(log)
        self.assertEqual(file, latest)
        self.assertEqual(summary["1700125"]["count"], 2)
        self.assertEqual(summary["1700125"]["last"]["selected_schedule_source"], "new")
        self.assertEqual(invalid, 2)
        self.assertEqual(fallback["timetable"], 2)

    def test_diagnostic_checks_release_and_task_holes_even_without_shadow_log(self):
        (self.root / "AITC.log").touch()
        (self.root / "server.log").write_text('prefix {"fallback_source":"timetable"}\n')
        record = self.root / "state" / "runs" / "2026-11-16.json"
        record.parent.mkdir(parents=True)
        record.write_text('{"status":"completed_no_qualified_samples","target_road_ids":["1700240"]}')
        with patch.object(runtime, "run_experience_pool_day") as run:
            code, output = self.invoke(check, "--cross", "1700125")
        run.assert_not_called()
        self.assertIn("fallback_source: timetable=1", output)
        self.assertEqual(code, 0)
        self.assertIn("pilot mode: legacy，目标路口数: 1", output)
        self.assertIn("最新文件: 未找到", output)
        self.assertIn("与发布表一致: True", output)
        self.assertIn("【通州组】1700125", output)
        self.assertIn("2026-11-15 无日任务记录", output)
        self.assertIn("未覆盖=1700125", output)

    def test_returned_flat_logs_use_the_copied_server_and_daily_reports(self):
        returned = self.root / "returned"
        returned.mkdir()
        (self.root / "server.log").write_text('{"fallback_source":"local"}\n')
        (returned / "server.log").write_text('{"fallback_source":"returned"}\n')
        (returned / "flow_time_allocator_2026-11-17.jsonl").write_text(
            '{"road_id":"1700125","observed_at":"2026-11-17T00:01:00+08:00"}\n'
        )
        local_runs = self.root / "state" / "runs"
        local_runs.mkdir(parents=True)
        (local_runs / "2026-11-15.json").write_text('{"status":"local_report"}')
        (returned / "2026-11-16.json").write_text(json.dumps({
            "status": "completed_table_updated", "target_road_ids": ["1700125"],
            "candidate_count": 7, "table_updated": True,
        }))
        bounds = runtime._source_day_bounds(dt.date(2026, 11, 16))
        for kind in ("flow", "extend"):
            (returned / f"2026-11-16_{kind}.txt").write_text(
                "\n".join(json.dumps({"AITC_SYS_TS": t}) for t in bounds))

        _, output = self.invoke(check, "--log-dir", str(returned), "--cross", "1700125")
        self.assertIn("最新文件: flow_time_allocator_2026-11-17.jsonl", output)
        self.assertIn("2026-11-16 completed_table_updated samples=7 published=True flow=True extend=True", output)
        self.assertIn("fallback_source: returned=1", output)
        self.assertNotIn("local_report", output)

        export = self.root / "returned-evidence.json"
        self.invoke(check, "--log-dir", str(returned), "--cross", "1700125",
                    "--start", "2026-11-17 00:00", "--end", "2026-11-17 00:03", "--export", str(export))
        report = json.loads(export.read_text(encoding="utf-8"))
        days = {entry["source_date"]: entry for entry in report["source_days"]}
        self.assertEqual(days["2026-11-15"]["status"], "no_report")
        self.assertEqual(days["2026-11-16"]["source_pair"], {"status": "complete_tail"})
        self.assertTrue(days["2026-11-16"]["table_updated"])
        self.assertEqual(report["roads"]["1700125"]["candidate_rounds"], 1)

    def test_diagnostic_compares_latest_log_to_configured_read_table(self):
        comparison = {"1700125": {"U": {"20": [0, 40] + [0] * 8}}}
        self.root.joinpath("comparison.json").write_text(json.dumps(comparison))
        os.environ["AITC_FLOW_ALLOCATOR_SHADOW_TABLE"] = "comparison.json"
        folder = self.root / "shadow"
        folder.mkdir()
        folder.joinpath("flow_time_allocator_2026-11-16.jsonl").write_text(json.dumps({
            "road_id": "1700125", "experience_road_sha256": _canonical_hash(comparison["1700125"]),
            "quality_passed": True, "flow_input": {"selected_timestamp_records": 0},
            "selection_fallback_reason": "runtime_flow_data_empty",
        }))
        _code, output = self.invoke(check, "--cross", "1700125")
        self.assertIn("发布表与分配器读取路径不同", output)
        self.assertIn("最新日志经验指纹与当前读取文件一致: True", output)
        self.assertIn("阶段反馈达标=True 窗口内FLOW时间点数=0", output)
        self.assertIn("原因=runtime_flow_data_empty", output)


class OfflineTrainingQualityTest(unittest.TestCase):
    def test_all_zero_training_for_one_road_cannot_replace_its_existing_experience(self):
        from offline_tools.offline_trainer.validator import validate_experience_table

        table = {"1700125": {"L": {"40": [1] + [0] * 9}}, "1700087": {"D": {"39": [0] * 10}}}
        self.assertTrue(validate_experience_table(table)["valid"])
        checked = validate_experience_table(table, require_positive_flow=True)
        self.assertFalse(checked["valid"])
        self.assertEqual(checked["errors"], ["1700087: 新训练经验中没有正流量记录"])

    def test_partial_retraining_keeps_previous_valid_directions(self):
        from offline_tools.offline_trainer.validator import carry_forward_untrained_directions

        old = {"35": [0, 6] + [0] * 8}
        new = {"40": [0, 9] + [0] * 8}
        zero = {"35": [0] * 10}
        cross = {"road": {"LaneNo": {key: {"1": "1B"} for key in ("D", "L", "R")}}}
        trained = {"road": {"D": new, "L": zero}}
        combined, retained = carry_forward_untrained_directions(
            {"road": {"D": old, "L": old, "R": old}}, trained, cross)
        self.assertEqual(retained, {"road": ["L", "R"]})
        self.assertEqual(combined, {"road": {"D": new, "L": old, "R": old}})
        self.assertEqual(trained["road"]["L"], zero)

    def test_zero_training_aborts_before_merge(self):
        from offline_tools.offline_trainer import pipeline
        from offline_tools.offline_trainer.validator import ExperienceValidationError

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cross = root / "cross.json"
            cross.write_text(json.dumps({"road": {"LaneNo": {"D": {"1": "1B"}}}}))
            active = root / "active.json"
            active.write_text("original")
            table = {"road": {"D": {"39": [0] * 10}}}
            with patch.object(pipeline, "check_input_data_availability", return_value=(["2026-11-27"], {})), \
                    patch.object(pipeline, "estimate_capacity_experience", return_value=(table, {})), \
                    patch.object(pipeline, "run_buqi_completion", return_value=(table, {})), \
                    self.assertRaises(ExperienceValidationError):
                pipeline.run_offline_pipeline(road_ids=["road"], dates=["2026-11-27"],
                    logs_dir=root, cross_info_path=cross, output_dir=root/"out",
                    target_table_path=active, merge_to_online=True)
            self.assertEqual(active.read_text(), "original")


if __name__ == "__main__":
    unittest.main()
