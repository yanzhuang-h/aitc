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

    def test_tongzhou_overview_preserves_history_and_whole_warehouse(self):
        from lib.road_groups import TONGZHOU

        make_day(self.base)
        _, plain = self.replay("plain")
        _, report = self.replay("area", "--tongzhou")
        self.assertEqual(report["history"], plain["history"])
        for name in ("history.jsonl", "0001/replay/results.jsonl"):
            self.assertEqual((self.work / "area" / name).read_bytes(), (self.work / "plain" / name).read_bytes())
        self.assertFalse((self.work / "plain/tongzhou_roads.json").exists())
        summary = json.loads((self.work / "area" / report["tongzhou"]).read_bytes())
        self.assertEqual(set(summary["roads"]), TONGZHOU)
        self.assertEqual(summary["replayed_batches"], 2)
        self.assertFalse(summary["historical_registration_verified"])
        row = summary["roads"][ROAD]
        self.assertEqual(row["replay"]["registered_batches"], 2)
        self.assertEqual(row["replay"]["fine_turn_enabled"], {"yes": 2})
        self.assertEqual(row["replay"]["coordinator_source"], {"fine_turn": 2})
        self.assertEqual(row["replay"]["warehouse"], {"published": 2})
        # 历史夹具每批只有带路口和批号的 flow_control 标记，缺少历史开关和时长来源。
        self.assertIsNone(row["historical"]["fine_turn_enabled"])
        self.assertEqual(row["historical"]["coordinator_source"], {"unknown": 2})
        self.assertEqual(row["historical"]["send_allowed"], {"unknown": 2})
        self.assertEqual(row["historical"]["send"], {"socket_sent": 2})
        self.assertIsNone(row["historical"]["platform_receipt"])
        self.assertIsNone(row["historical"]["controller_execution"])

    def test_tongzhou_missing_registration_conflicts_and_repeated_send(self):
        from tools.day_batches import compare_history
        from tools.replay_tongzhou import TongzhouEvidence

        other = "1700452"
        folder = self.work / "0001/replay"
        folder.mkdir(parents=True)
        group = dict(boot_id="boot", batch_ids=["b1"], decision_times=[1], server_files=["server.log"])
        trace = dict(status="withheld", send_allowed=False, fine_turn_enabled=True,
                     coordinator_source="withheld", approved_lookup={"status": "matched"})
        batch = dict(historical_batch_id="b1", decision_time=1, roads={ROAD: trace})
        (folder / "batch_evidence.jsonl").write_text(json.dumps(batch) + "\n")
        decision = dict(event="aitc.decision", batch_id="b1", intersection_id=ROAD, status="published")
        candidate = dict(batch_id="b1", cross_id=other, timing_source="fine_turn", success=True, raw="SECRET")
        (self.work / "server.log").write_text(
            json.dumps(decision) + "\n" + json.dumps(dict(decision, status="withheld")) + "\n" +
            "INFO flow_control {invalid\nINFO flow_control " + json.dumps(candidate) + "\n" +
            "INFO flow_control " + json.dumps(dict(candidate, cross_id=ROAD, batch_id="b2")) + "\n")
        send = dict(AITC_DECISION_BATCH_ID="b1", AITC_SYS_TS=1798070400, additional={"tlLogic": {"id": other}})
        (self.work / "send").write_text((json.dumps(send) + "\n") * 2)
        evidence = TongzhouEvidence()
        stats = compare_history(self.work, [group], self.work, "send", tongzhou=evidence)
        self.assertEqual((stats["rows"], stats["send_records"]), (1, 0))
        area = evidence.summary(dict(day="2026-12-24", status="partial", gaps=["SECRET"],
                                     start=1, end=2, segments=[dict(rounds=1)]))
        self.assertEqual((area["package_status"], area["gap_count"]), ("partial", 1))
        self.assertEqual((stats["invalid_lines"], area["invalid_candidate_lines"]), (0, 1))
        self.assertNotIn("SECRET", json.dumps(area))
        row = area["roads"][ROAD]
        self.assertEqual(row["replay"]["approved_lookup"], {"matched": 1})
        self.assertEqual(row["replay"]["coordinator_source"], {"withheld": 1})
        self.assertEqual(row["replay"]["send_allowed"], {"no": 1})
        self.assertEqual(row["historical"]["warehouse"], {"conflict": 1})
        self.assertEqual(row["historical"]["coordinator_source"], {"unknown": 1})
        self.assertEqual(row["historical"]["send"], {"unknown": 1})
        extra = area["roads"][other]
        self.assertEqual(extra["replay"]["registered_batches"], 0)
        self.assertEqual(extra["historical"]["coordinator_source"], {"fine_turn": 1})
        self.assertEqual(extra["historical"]["send"], {"log_only": 1})
        self.assertEqual(extra["historical"]["warehouse"], {"unknown": 1})

        empty = TongzhouEvidence().summary(dict(day="2026-12-24", status="legacy", gaps=["缺版本"],
                                                start=1, end=2, segments=[]))
        self.assertEqual(empty["replayed_batches"], 0)
        self.assertIsNone(empty["roads"][ROAD]["replay"]["registered_batches"])

    def test_tongzhou_only_published_frames_and_unambiguous_history(self):
        from tools.day_batches import compare_history
        from tools.replay_tongzhou import TongzhouEvidence

        # 底数先命中再被阶段服务调整，需要保留两个步骤。
        from tools.replay_tongzhou import _candidate
        adjusted = dict(success=True, timing_source="phase_service", base_timing_source="fine_turn")
        self.assertEqual(_candidate(adjusted), "fine_turn_then_phase_service")
        self.assertEqual(_candidate(dict(adjusted, success=False)), "unknown")
        self.assertEqual(_candidate(dict(adjusted, base_timing_source=None)), "other")

        # b1 五口含残帧及明确矛盾的发布目标。后两口有真实历史证据，复算未登记。
        roads = [ROAD, "1700035", "1700452", "1700344", "1700233", "1700345", "1700457"]
        groups = []
        for index, batch in enumerate(("b1", "b2"), 1):
            folder = self.work / f"{index:04d}/replay"
            folder.mkdir(parents=True)
            registered = roads[:5] if index == 1 else [ROAD]
            replay = dict(historical_batch_id=batch, decision_time=index, roads=dict.fromkeys(registered, {}))
            (folder / "batch_evidence.jsonl").write_text(json.dumps(replay) + "\n")
            groups.append(dict(boot_id=f"boot{index}", batch_ids=[batch], decision_times=[index], server_files=[batch]))

        def decision(road, status, **extra):
            return json.dumps(dict(event="aitc.decision", batch_id="b1", intersection_id=road,
                                   status=status, formatted_plan={"id": road}, **extra))

        def send(road, batch="b1"):
            return json.dumps(dict(AITC_DECISION_BATCH_ID=batch, AITC_SYS_TS=1798070400,
                                   additional={"tlLogic": {"id": road}}))

        source = dict(cross_id=roads[6], batch_id="b1", success=True, timing_source="fine_turn")
        (self.work / "b1").write_text("\n".join([
            decision(ROAD, "withheld"), decision(roads[1], "batch_failed", send_allowed=True),
            decision(roads[2], "published", publication_target="wrong"),
            decision(roads[3], "published", publication_target="result_warehouse", send_allowed=True),
            decision(roads[4], "published", send_allowed="true"),
            decision(roads[5], "published"), decision(roads[5], "withheld"),
            "INFO flow_control " + json.dumps(source),
            "INFO flow_control " + json.dumps(dict(source, timing_source="controller_period")),
            # 同一文件里的 b2 属于另外的启动段。首键 b1 不能让后一个键覆盖 b2。
            decision(ROAD, "published")[:-1] + ', "batch_id":"b2"}',
            decision(ROAD, "published").replace('"b1"', '"b2"'),
            'INFO flow_control {"batch_id":"b1","batch_id":"b2","cross_id":"' + ROAD + '"}',
        ]) + "\n")
        (self.work / "b2").write_text("")
        (self.work / "send").write_text("\n".join([
            *(send(r) for r in roads[:4]), send(roads[4]).replace('"id":', '"programID":1, "id":'),
            send(ROAD, "b2").replace('"id":', '"id":"wrong", "id":'),
        ]) + "\n")

        evidence = TongzhouEvidence()
        stats = compare_history(self.work, groups, self.work, "send", tongzhou=evidence)
        history = [json.loads(line) for line in (self.work / "history.jsonl").read_text().splitlines()]
        self.assertEqual((stats["rows"], stats["invalid_lines"], stats["conflicting_decisions"]), (6, 3, 0))
        self.assertTrue(history[0]["historical_plan_matches_send"])  # 原口径只比帧摘要
        self.assertIsNone(history[-1]["historical"])
        self.assertIsNone(history[-1]["actual_send"])
        self.assertEqual(evidence.invalid_candidates, 1)
        self.assertEqual(len(evidence.gaps()), 2)
        self.assertEqual(evidence.conflicts, 3)
        a, b, c, d, e, f, g = (evidence.roads[r]["historical"] for r in roads)
        self.assertEqual(a["published_matches_send"], {"unknown": 2})
        self.assertEqual(b["published_matches_send"], {"unknown": 2})
        self.assertEqual(b["send_allowed"], {"unknown": 2})
        self.assertEqual(c["published_matches_send"], {"conflict": 1, "unknown": 1})
        self.assertEqual(d["published_matches_send"], {"yes": 1, "unknown": 1})
        self.assertEqual(d["send_allowed"], {"yes": 1, "unknown": 1})
        self.assertEqual(e["published_matches_send"], {"no": 1, "unknown": 1})
        self.assertEqual(e["send_allowed"], {"unknown": 2})
        self.assertEqual(f["warehouse"], {"conflict": 1, "unknown": 1})
        self.assertEqual(g["coordinator_source"], {"conflict": 1, "unknown": 1})
