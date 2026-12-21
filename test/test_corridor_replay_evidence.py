"""隔离归档核对。测试只使用虚构批次和车辆标记。"""

from datetime import date, time
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from tools.replay_tongzhou_corridors import CORRIDORS, _interval, historical_report


class CorridorEvidenceTests(TestCase):
    day, start, end = date(2026, 12, 15), time(10), time(12)
    key = "chunming-west-northbound"
    roads = CORRIDORS[key][0]

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.first, self.last = _interval(self.day, self.start, self.end)
        self.cross = {road: {"jtll_ddbh": {f"det{road}": direction}}
                      for roads, direction in CORRIDORS.values() for road in roads}

    def write(self, kind, rows):
        name = f"flow_time_allocator_{self.day}.jsonl" if kind == "shadow" else f"{self.day}_{kind}.txt"
        (self.root / name).write_text("\n".join(r if isinstance(r, str) else json.dumps(r) for r in rows))

    def frames(self):
        return [dict(AITC_DECISION_BATCH_ID="B1", AITC_SYS_TS=self.first // 1000 + 30,
                     additional={"tlLogic": {"id": road, "phase": [{"duration": 0}, {"duration": 80}]}})
                for road in self.roads]

    def replay(self):
        report = historical_report(self.root, self.day, self.start, self.end, self.cross)
        return report, report["corridors"][self.key]

    def test_socket_completion_precedes_log_clock_and_keeps_milliseconds(self):
        frames = self.frames()
        for frame in frames:
            frame.update(AITC_SOCKET_SENT_AT_MS=self.last - 400, AITC_SYS_TS=self.last // 1000)
        self.write("send", frames + [dict(f, AITC_DECISION_BATCH_ID="B2",
                                          AITC_SOCKET_SENT_AT_MS=self.last) for f in frames])
        self.write("extend", [dict(CrossId=r, time=self.last - 450, stagePlanNo="3", curStageNo=1)
                              for r in self.roads])
        report, result = self.replay()
        self.assertEqual(report["send_clocks"], {"socket_completed": 3})
        self.assertEqual(result["matched_send_batches"], 1)
        self.assertEqual(result["sent_green_sums"], [{"seconds": (80, 80, 80), "batches": 1}])
        for reasons in result["evidence_gaps_by_road"].values():
            self.assertEqual(reasons, {"candidate_snapshot_unavailable": 1})

    def test_missing_invalid_and_empty_files_are_distinct(self):
        for state, rows, count in (("file_missing", None, None), ("parse_failed", ["{"], None),
                                   ("parse_failed", [dict(self.frames()[0], additional={
                                       "tlLogic": {"id": self.roads[0], "phase": [None]}})], None),
                                   ("read_ok", [], 0)):
            with self.subTest(state=state):
                if rows is not None:
                    self.write("send", rows)
                report, result = self.replay()
                self.assertEqual(report["files_checked"]["send"]["state"], state)
                self.assertEqual(result["matched_send_batches"], count)
                self.assertEqual(result["reason"] == "no_matching_send_batches", count == 0)
                self.assertIsNone(result["matched_travel"])
                self.assertIsNone(result["cycle_diagnostics"])

    def test_conflicts_and_incomplete_stage_evidence_are_visible(self):
        frames = self.frames()
        self.write("send", frames + [dict(frames[0], additional={
            "tlLogic": {"id": self.roads[0], "phase": [{"duration": 62}]}})])
        self.write("extend", ["{"] + [
            dict(CrossId=road, time=self.first + offset, curStageNo=stage, stagePlanNo=program)
            for road, stage, program, offset in zip(self.roads, (-1, 1, 1), ("3", "  ", "3"), (20, 20, 0))
        ])
        report, result = self.replay()
        self.assertEqual(report["files_checked"]["extend"]["state"], "parse_failed")
        self.assertEqual(result["sent_green_sums"], [])
        a, b, c = [result["evidence_gaps_by_road"][road] for road in self.roads]
        self.assertEqual(a["conflicting_sent_plan"], 1)
        self.assertEqual(a["feedback_stage_unknown"], 1)
        self.assertEqual(b["feedback_program_missing"], 1)
        self.assertEqual(c["feedback_stale"], 1)

    def test_shadow_clock_and_distinct_batch_counts(self):
        self.write("send", self.frames())
        base = dict(observed_at="2026-12-15T10:00:00", road_id=self.roads[0], cycle_status="extend_data_empty")
        self.write("shadow", [dict(base, batch_id=batch) for batch in ("B1", "B1", "B2", None)])
        report, result = self.replay()
        self.assertEqual(report["send_clocks"], {"log_recorded": 3})
        self.assertEqual(result["cycle_diagnostics"][self.roads[0]], {"extend_data_empty": 4})
        self.assertEqual(list(result["matched_cycle_batches"].values()), [1, 0, 0])
        self.assertIsNone(result["bandwidth_seconds"])

    def test_flow_direction_and_missing_detector_not_zero_traffic(self):
        self.cross[self.roads[0]]["jtll_ddbh"]["opposite"] = "U"
        def passage(detector, plate, seconds):
            return dict(jtll_ddbh=detector, ts=self.first + seconds * 1000,
                        ycsb_cthphm=plate, ycsb_cpzxd=1)
        first, second = [f"det{r}" for r in self.roads[:2]]
        self.write("flow", [passage(first, "SYNTHETIC_A", 0), passage(second, "SYNTHETIC_A", 11),
                            passage("opposite", "SYNTHETIC_B", 0), passage(second, "SYNTHETIC_B", 16),
                            passage(first, "UNKNOWN", 0), passage(second, "UNKNOWN", 18)])
        report, result = self.replay()
        self.assertEqual(result["matched_travel"][0]["samples"], 1)
        self.assertNotIn("SYNTHETIC", json.dumps(report))
        del self.cross[self.roads[1]]
        report, result = self.replay()
        self.assertEqual(report["files_checked"]["flow"]["missing_approaches"], [self.roads[1]])
        self.assertIsNone(result["matched_travel"])
