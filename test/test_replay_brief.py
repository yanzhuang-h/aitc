"""简报只改展示。临时合成日包和结果副本均独立于运行目录。"""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

from test.day_fixture import make_day, ROAD
from tools import replay_day
from tools.replay_brief import _formatted, _version_diff


class ReplayBriefTests(TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.base = self.work / "archive"

    def replay(self, name, *args, expected=0):
        dest = self.work / name
        cmd = [sys.executable, "-I", "-B", str(replay_day.ROOT / "tools/replay_day.py"),
               "2026-12-24", "--base", str(self.base), "--output", str(dest),
               "--start", "08:00", "--end", "08:01", *args]
        # GitHub CI 未指定运行数据目录。只读报告不应装配宿主运行配置。
        env = dict(os.environ, AITC_CONFIG_ROOT="/missing", AITC_LLM_REQUIRED="1")
        env.pop("AITC_DATA_ROOT", None)
        run = subprocess.run(cmd, capture_output=True, text=True, cwd=self.work, timeout=120,
                             env=env)
        self.assertEqual(run.returncode, expected, run.stderr[-1000:])
        return run.stdout, json.loads((dest / "report.json").read_bytes())

    def test_summary_preserves_whole_warehouse_order_and_detects_other_road(self):
        make_day(self.base)
        raw, whole = self.replay("all")
        self.assertEqual(set(json.loads(raw)), {"report", "inputs", "segments", "status", "gaps"})
        args = ("--brief", "--road", ROAD)
        text, focus = self.replay("one", *args)
        self.assertEqual(whole["segments"], focus["segments"])
        self.assertEqual(focus["history"]["rows"], 2)
        self.assertGreater(whole["history"]["rows"], 2)
        path = "0001/replay/results.jsonl"
        original = self.work / "one" / path
        self.assertEqual(original.read_bytes(), (self.work / "all" / path).read_bytes())
        sample = json.loads((original.parent / "batch_evidence.jsonl").read_text().splitlines()[0])
        for field in ("historical_batch_id", "replay_batch_id"):
            self.assertIn(sample[field], text)
        for field in ("experience_id", "config_id"):
            self.assertIn(focus["segments"][0][field], text)
        self.assertIn("复算候选槽", text)
        self.assertIn("当时点复算许可", text)
        self.assertIn("历史 SEND socket 完成 首次 2026-12-24 08:00:00.100 方案2 [45 / 25 / 50]秒", text)
        self.assertIn("设备执行未知", text)

        # 仅改基线结果副本的一处非目标帧，不改日包、输入、条件或冻结预期。
        rounds = [json.loads(line) for line in original.read_bytes().splitlines()]
        other = next(frame for frame in rounds[1] if str(frame["additional"]["tlLogic"]["id"]) != ROAD)
        other["test_change"] = True
        original.write_text("".join(json.dumps(row) + "\n" for row in rounds))
        text, result = self.replay("diff", *args, "--compare", str(self.work / "one"), expected=1)
        self.assertEqual(result["comparisons"][0]["status"], "differences")
        self.assertIn("全仓首处差异 段 1 第 2 轮", text)
        self.assertIn("目标口帧内容无变化", text)

    def test_legacy_does_not_assign_total_to_single_road_or_expose_raw_input(self):
        directory = self.base / "2026-12-24"
        directory.mkdir(parents=True)
        raw = json.dumps(dict(AITC_SYS_TS=1798070400, note="SECRET_SAMPLE"))
        (directory / "2026-12-24_flow.txt").write_text(raw)
        text, report = self.replay("old", "--road", "1700452", "--brief", expected=2)
        self.assertFalse(report["segments"])
        self.assertIn("仅回读输入", text)
        self.assertIn("时段全口输入 1 条", text)
        self.assertIn("同批 SEND 均未知", text)
        self.assertNotIn("SECRET_SAMPLE", text)

    def test_zero_phase_order_and_unmatched_conditions(self):
        plan = dict(id=ROAD, programID="3", phase=[dict(duration=0), dict(duration=34)])
        self.assertEqual(_formatted(plan, ROAD), "方案3 [0 / 34]秒")
        self.assertEqual(_formatted(plan, "1700452"), "未知")
        order = dict(recorded_conditions_match=True, order_changes=[{"round": 2}], changes=[])
        segments = [{"index": 1}]
        self.assertIn("顺序变化", _version_diff(segments, [order], ROAD))
        bad = dict(recorded_conditions_match=False, condition_mismatches=["day_inputs"])
        self.assertIn("不可比", _version_diff(segments * 2, [order, bad], ROAD))
