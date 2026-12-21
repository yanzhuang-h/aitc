"""自动补训只使用临时日志、配置、经验表和样本池。"""

from contextlib import redirect_stderr, redirect_stdout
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
from tools import backfill_experience as backfill


class FixedDate(dt.date):
    @classmethod
    def today(cls):
        return cls(2026, 11, 17)


class AutoBackfillTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.logs = self.root / "archive"
        self.addCleanup(os.chdir, Path.cwd())
        self.addCleanup(sys.path.__setitem__, slice(None), list(sys.path))
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.enterContext(patch.object(backfill.dt, "date", FixedDate))
        self.enterContext(patch.object(runtime, "LOGS_DIR", self.root / "logs_data"))
        self.enterContext(patch.object(runtime, "timetable_periods", return_value=[]))
        (self.root / ".env").write_text(
            "AITC_RUNTIME_OUTPUT_DIR=archive\n"
            "AITC_EXPERIENCE_POOL_STATE_DIR=state\n"
            "AITC_EXPERIENCE_POOL_ARTIFACT_DIR=daily\n"
            "AITC_EXPERIENCE_RUNTIME_TABLE=table.json\n"
            "AITC_EXPERIENCE_CROSS_INFO=cross.json\n"
            "AITC_EXPERIENCE_VERSIONS_DIR=versions\n"
            "AITC_EXPERIENCE_MANIFEST=versions/active_manifest.json\n"
        )
        (self.root / "cross.json").write_text(json.dumps({
            "1700125": {"jtll_ddbh": {"10": "U"}, "LaneNo": {"U": {"1": "1B"}},
                        "phase": {"1": "U", "2": "D"}, "Cycle": [[1, 2]]},
        }))

    def invoke(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            code = backfill.main(["--root", str(self.root), "--auto", "--roads", "1700125", *args])
        return code, output.getvalue()

    def write_day(self, day, *kinds, partial=False, learning=False):
        start, end = runtime._source_day_bounds(dt.date.fromisoformat(day))
        for kind in kinds or ("flow", "extend"):
            path = self.logs / kind / f"{day}_{kind}.txt"
            path.parent.mkdir(parents=True, exist_ok=True)
            rows = [{"AITC_SYS_TS": start}]
            if learning:
                # 日末十分钟中，每二十秒一个周期，绿灯内有两辆车通过。
                for offset in range(600):
                    t = end - 599 + offset
                    if kind == "extend":
                        rows.append({"CrossId": "1700125", "curStageNo": 1 if offset % 20 < 10 else 2,
                                     "time": t * 1000, "AITC_SYS_TS": t})
                    elif offset % 20 in (4, 8):
                        rows.append({"jtll_ddbh": "10", "ts": t * 1000, "AITC_SYS_TS": t,
                                     "ycsb_cdbh": 1, "ycsb_xsfx": "1B"})
            else:
                rows.append({"AITC_SYS_TS": start + 43200 if partial and kind == "flow" else end})
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def test_auto_conflicts_with_all_explicit_time_options(self):
        for args in (["--days", "1"], ["--start", "2026-11-01"], ["--end", "2026-11-15"],
                     ["--start", "2026-11-01", "--end", "2026-11-15"]):
            with self.subTest(args=args), redirect_stderr(io.StringIO()) as error:
                with self.assertRaises(SystemExit) as caught:
                    self.invoke(*args)
                self.assertEqual(2, caught.exception.code)
                self.assertIn("--auto 不能与", error.getvalue())

    def test_excludes_noncanonical_dates_directories_today_and_future(self):
        self.write_day("2026-11-17")
        self.write_day("2026-11-18")
        for kind in ("flow", "extend"):
            directory = self.logs / kind
            for stem in ("2026-02-29", "2026-11-3", "20261101", "2026-W45-1", "2026-11-12_copy"):
                (directory / f"{stem}_{kind}.txt").touch()
            (directory / f"2026-11-12_{kind}.txt.bak").touch()
            (directory / f"2026-11-13_{kind}.txt").mkdir()
        with patch.object(runtime, "run_experience_pool_day") as run:
            code, output = self.invoke("--apply")
            run.assert_not_called()
        self.assertEqual(1, code)
        self.assertIn("未找到今天以前", output)
        self.assertFalse((self.root / "state").exists())

    def test_previews_all_history_from_runtime_log_dir_without_writing(self):
        self.write_day("2026-10-31")
        self.write_day("2026-11-01")
        with patch.object(runtime, "run_experience_pool_day") as run:
            code, output = self.invoke()
            run.assert_not_called()
        self.assertEqual(0, code)
        self.assertIn("最早 2026-10-31，最晚 2026-11-01", output)
        self.assertIn("[1/2] [2026-10-31]", output)
        self.assertIn("最晚来源日为 2026-11-01，未覆盖昨天 2026-11-16", output)
        self.assertIn("合计耗时", output)
        self.assertFalse((self.root / "state").exists())

    def test_gap_is_reported_without_fabricating_runs_or_stopping_later_dates(self):
        self.write_day("2026-11-16")
        self.write_day("2026-11-01")
        with patch.object(runtime, "run_experience_pool_day", return_value={"status": "completed"}) as run:
            code, output = self.invoke("--apply", "--force")
        self.assertEqual(1, code)
        self.assertIn("历史断档: 2026-11-02 ~ 2026-11-15", output)
        self.assertIn("本日耗时", output)
        self.assertEqual(["2026-11-01", "2026-11-16"], [str(c.args[0]) for c in run.call_args_list])
        self.assertTrue(all(c.kwargs == {"recheck": True} for c in run.call_args_list))
        self.assertEqual("1700125", os.environ["AITC_EXPERIENCE_POOL_ROADS"])
        self.assertEqual("30", os.environ["AITC_EXPERIENCE_POOL_MIN_SAMPLES"])

    def test_unpaired_or_incomplete_days_do_not_hide_later_complete_dates(self):
        self.write_day("2026-11-13", "flow")
        self.write_day("2026-11-14", "extend")
        self.write_day("2026-11-15", partial=True)
        for flags in [(), ("--apply",)]:
            with self.subTest(flags=flags), patch.object(runtime, "run_experience_pool_day") as run:
                code, output = self.invoke(*flags)
                run.assert_not_called()
                self.assertEqual(1, code)
                for message in ("FLOW 缺文件", "EXTEND 缺文件", "FLOW 未收齐", "无可用的完整来源日"):
                    self.assertIn(message, output)
        self.write_day("2026-11-16")
        code, output = self.invoke("--apply")
        self.assertEqual(1, code)
        self.assertIn("无达标样本", output)
        self.assertEqual(["2026-11-16.json"], [p.name for p in (self.root / "state/runs").iterdir()])

    def test_legacy_report_does_not_hide_missing_source_in_auto_mode(self):
        self.write_day("2026-11-16", "flow")
        manifest = self.root / "state/runs/2026-11-16.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps({"status": "completed", "target_road_ids": ["1700125"]}))
        with patch.object(runtime, "run_experience_pool_day") as run:
            code, output = self.invoke("--apply")
            run.assert_not_called()
        self.assertEqual(1, code)
        self.assertIn("EXTEND 缺文件", output)

    def test_incomplete_yesterday_is_not_the_last_usable_date(self):
        self.write_day("2026-11-15")
        self.write_day("2026-11-16", partial=True)
        code, output = self.invoke("--apply")
        self.assertEqual(1, code)
        self.assertIn("最晚来源日为 2026-11-15，未覆盖昨天 2026-11-16", output)
        self.assertIn("FLOW 未收齐", output)

    def test_unverified_history_cannot_count_as_success_after_precheck(self):
        self.write_day("2026-11-16")
        for flags, warning in [
            ({"historical_config_unverified": True}, "无法核实历史采样配置"),
            ({"unverified_history_roads": ["1700125"]}, "需核对历史配置"),
            ({"rebuild_required_roads": ["1700125"]}, "需要顺序重建的路口: 1700125"),
        ]:
            report = {"status": "completed_no_qualified_samples", "report_reused": True, **flags}
            with self.subTest(flags=flags), patch.object(runtime, "run_experience_pool_day", return_value=report):
                code, output = self.invoke("--apply")
                self.assertEqual(1, code)
                self.assertIn(warning, output)

    def test_zero_candidates_do_not_mean_missing_source(self):
        self.write_day("2026-11-16")
        code, output = self.invoke("--apply")
        self.assertEqual(0, code)
        self.assertIn("无达标样本", output)
        self.assertIn("table_updated=False", output)
        self.assertNotIn("未覆盖昨天", output)

    def test_month_reaches_existing_sample_threshold_and_keeps_learning(self):
        for n in range(31, 0, -1):
            self.write_day(str(dt.date.today() - dt.timedelta(days=n)), learning=True)
        code, output = self.invoke("--apply")
        self.assertEqual(0, code, output[-900:])
        runs = self.root / "state/runs"
        self.assertEqual(len(list(runs.glob("*.json"))), 31)
        status = [json.loads(path.read_text())["status"] for path in sorted(runs.glob("*.json"))]
        self.assertNotIn("completed_table_updated", status[:29])
        self.assertEqual(status[29:], ["completed_table_updated", "completed_pool_updated_no_table_change"])
        self.assertEqual(json.loads((self.root / "table.json").read_text())["1700125"]["U"]["10"][1], 60)

    def test_auto_reuses_multiple_days_and_requires_rebuild_for_late_history(self):
        self.write_day("2026-11-15", learning=True)
        self.write_day("2026-11-16", learning=True)
        pool = self.root / "state/online_experience_samples.json"
        with patch.object(runtime, "normalize_raw_feedback", wraps=runtime.normalize_raw_feedback) as scan:
            self.assertEqual(0, self.invoke("--apply")[0])
            before = json.loads(pool.read_text())
            code, output = self.invoke("--apply")
            self.assertEqual(0, code)
            self.assertEqual(2, output.count("status=reused_existing_report"))
            self.assertEqual(2, scan.call_count)
            self.assertEqual(0, self.invoke("--force", "--apply")[0])
            self.assertEqual(4, scan.call_count)
            self.assertEqual(before, json.loads(pool.read_text()))
            self.write_day("2026-11-14", learning=True)
            for flags in [("--apply",), (), ("--force",), ("--force", "--apply")]:
                with self.subTest(flags=flags):
                    code, output = self.invoke(*flags)
                    self.assertEqual(1, code)
                    self.assertIn("需要顺序重建的路口: 1700125", output)
                    self.assertIn("[3/3] [2026-11-16]", output)
                    self.assertEqual(before, json.loads(pool.read_text()))


if __name__ == "__main__":
    unittest.main()
