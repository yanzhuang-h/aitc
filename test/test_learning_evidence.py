"""只使用临时目录，按运行脚本实际写入的层级构造证据。"""

from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from datahub.archive_index import build_evidence_index
from datahub.learning_evidence import learning_evidence
from lib.data_ANS.experience_release import _canonical_hash


DAY, ROAD, OTHER = "2026-12-12", "1700125", "1700240"
RUN = f"experience_pool/runs/{DAY}.json"
TABLE = "experience_pool/online_experience.json"
MANIFEST = "experience_versions/active_manifest.json"
SHADOW = f"logs_data/shadow/flow_time_allocator_{DAY}.jsonl"
NOW = DAY + "T14:00:00+08:00"


def write(file, value):
    file.parent.mkdir(exist_ok=True, parents=True)
    file.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
    return file


class LearningEvidenceTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.run = {
            "source_date": DAY, "status": "completed_already_applied", "table_updated": False, "pool_committed": True,
            "candidate_count": 23, "learning_coverage": {
                ROAD: {"status": "qualified", "candidate_count": 2, "stable_windows": 3}},
            "rebuild_required_roads": [OTHER], "artifacts": {"full_pool": "/private/raw"},
        }
        self.table = {ROAD: {"L": {"30": [4]}}}
        self.manifest = {
            "release_id": "experience_old", "active_sha256": _canonical_hash(self.table),
            "source_metadata": {"source_date": "2026-12-11"}, "created_at_utc": "2026-12-12T03:00:00Z",
            "runtime_path": "/private/runtime", "version_path": "../../private/version",
        }
        self.candidate = {
            "road_id": ROAD, "batch_id": "test", "observed_at": NOW, "quality_passed": True, "status": "ok",
            "experience_road_sha256": _canonical_hash(self.table[ROAD]), "selected_schedule_source": "new",
            "decisions": {
                "L": {"status": "matched_capacity_threshold", "requested_flow": 1, "table_green_time": 30},
                "U": {"status": "over_capacity_at_max_time", "requested_flow": 1, "table_green_time": 60},
            },
        }
        self.decision = {
            "event": "aitc.decision", "intersection_id": ROAD, "batch_id": "test", "input_timestamp": NOW,
            "status": "published", "flow_dispatch": {"mode": "reference", "period": {"phase_times": [40]}},
            "formatted_plan": {"phase": [{"duration": 40}]}, "input_request": {"raw": "/private/request"},
        }

    def pool(self, base):
        write(base / RUN, self.run)
        write(base / TABLE, self.table)
        write(base / MANIFEST, self.manifest)

    def query(self, road=ROAD, root=None, **kwargs):
        result = learning_evidence(root or self.root, road=road, day=DAY, **kwargs)
        self.assertNotIn("private", json.dumps(result))
        self.assertTrue(all(not Path(s).is_absolute() and ".." not in Path(s).parts for s in result["sources"]))
        return result

    def test_dated_archive_is_not_combined_with_unrelated_root_decisions(self):
        self.pool(self.root)
        write(self.root / "server.log", json.dumps(self.decision))
        write(self.root / "12.12" / Path(SHADOW).name, json.dumps(self.candidate))
        evidence = self.query(batch_id="test")
        self.assertTrue(evidence["batch"]["selected_new"])
        self.assertIsNone(evidence["batch"]["published"])
        self.assertIn("决策日志", evidence["missing"])
        self.assertNotIn("server.log", evidence["sources"])

    def test_already_applied_can_coexist_with_rebuild_and_older_active_release(self):
        self.pool(self.root)
        result = self.query()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["qualified_samples"], 2)
        self.assertIn("未重复积累", result["reason"])
        self.assertFalse(result["requires_chronological_rebuild"])
        self.assertEqual(result["other_rebuild_count"], 1)
        self.assertNotIn(OTHER, json.dumps(result))
        self.assertFalse(result["table_updated"])
        self.assertIsNone(result["release_id"])
        self.assertEqual(result["active_release_id"], "experience_old")
        self.assertNotIn("batch", result)
        self.assertTrue(self.query(OTHER)["requires_chronological_rebuild"])
        self.assertIn("顺序重建", self.query(OTHER)["reason"])
        self.assertEqual(self.query(None)["rebuild_required_roads"], [OTHER])
        self.assertEqual(self.query(None)["qualified_samples"], 23)

    def test_skipped_run_only_attributes_reasons_to_listed_roads(self):
        for status, field, reason in (
            ("skipped_chronological_rebuild", "rebuild_required_roads", "顺序重建"),
            ("skipped_missing_cross_configuration", "missing_crosses", "缺配置"),
        ):
            with self.subTest(status=status):
                # 日任务在采样前退出时只有受影响路口名单，没有单口采样覆盖表。
                self.run = {"source_date": DAY, "status": status, "pool_committed": False,
                            "table_updated": False, field: [OTHER]}
                self.pool(self.root)
                result = self.query()
                self.assertEqual(result["status"], "partial")
                self.assertEqual(result["run_status"], status)
                self.assertIn("单口学习记录", result["missing"])
                self.assertIn("无法确定", result["reason"])
                self.assertIsNone(result["requires_chronological_rebuild"])
                self.assertNotIn(OTHER, json.dumps(result))
                listed = self.query(OTHER)
                self.assertEqual(listed["status"], "ok")
                self.assertIn(reason, listed["reason"])
                total = self.query(None)
                self.assertEqual(total["status"], "ok")
                if field == "rebuild_required_roads":
                    self.assertTrue(listed["requires_chronological_rebuild"])
                    self.assertEqual(result["other_rebuild_count"], 1)
                    self.assertEqual(total["rebuild_required_roads"], [OTHER])

    def test_lane_threshold_requires_same_road_and_same_day_evidence(self):
        self.run.update(status="completed_pool_updated_no_table_change", minimum_sample_count=30)
        cells = {OTHER + "/L/30/0": {"decision": "insufficient_cumulative_samples", "sample_count": 1}}
        pool = {"status": "pool_updated_threshold_not_met", "compression": {"lane_cells": cells}}
        self.run["pool_summary"] = {"days": {DAY: pool}}
        self.pool(self.root)
        self.assertNotIn("门槛", self.query()["reason"])
        self.assertEqual(self.query()["status"], "partial")
        cells[ROAD + "/L/30/0"] = {"decision": "insufficient_cumulative_samples", "sample_count": 8}
        write(self.root / RUN, self.run)
        self.assertIn("至少 30", self.query()["reason"])
        self.assertEqual(self.query()["insufficient_lane_cells"], 1)
        cells[ROAD + "/L/30/1"] = {"decision": "eligible_cumulative_densest_cluster"}
        write(self.root / RUN, self.run)
        self.assertIn("无法确认", self.query()["reason"])
        pool["blend"] = {"missing_old_or_p80_points": 1, "lane_values_preserved": 1}
        write(self.root / RUN, self.run)
        for road in (ROAD, None):
            self.assertIn("未融合", self.query(road)["reason"])
        pool["blend"] = {"lane_values_blended": 1, "lane_values_unchanged_after_rounding": 1}
        write(self.root / RUN, self.run)
        self.assertIn("融合后表值未变化", self.query()["reason"])
        cells[OTHER + "/L/30/0"] = {"decision": "eligible_cumulative_p80"}
        pool["blend"]["lane_values_preserved"] = 1
        write(self.root / RUN, self.run)
        self.assertIn("无法确认", self.query()["reason"])
        self.run["table_update_road_ids"] = []
        write(self.root / RUN, self.run)
        self.assertIn("不在本轮更新范围", self.query()["reason"])

    def test_legacy_record_and_uncovered_road_never_inherit_aggregate_count(self):
        self.run.pop("learning_coverage")
        self.pool(self.root)
        legacy = self.query()
        self.assertEqual(legacy["status"], "partial")
        self.assertIsNone(legacy["requires_chronological_rebuild"])
        self.run["target_road_ids"] = [ROAD]
        self.pool(self.root)
        self.assertIsNone(self.query()["qualified_samples"])
        self.assertIn("未覆盖", self.query("7777777")["reason"])
        self.run.update(source_date="2026-12-11")
        write(self.root / RUN, self.run)
        self.assertEqual(self.query()["status"], "error")

    def test_review_candidates_are_not_live_and_current_controls_default(self):
        parent = self.root / "experience_reviews"
        for name in ("AITC-V3.0-a", "AITC-V3.0-b"):
            work = parent / name
            write(work / "review.json", {"mode": "prepare", "result": 1, "table_changed": True, "source": "/private"})
            self.pool(work / "candidate")
        result = self.query()
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual(len(result["review_ids"]), 2)
        result = self.query(review_id=name)
        self.assertEqual(result["scope"], "candidate")
        self.assertIn("补训未通过", result["summary"])
        self.assertIsNone(result["active_release_id"])
        self.assertEqual(result["candidate_release_id"], "experience_old")
        self.assertEqual(self.query(root=work)["scope"], "candidate")
        write(work / "review.json", {"mode": "prepare", "result": 0})
        write(parent / "current", name)
        write(self.root / RUN, "invalid")
        result = self.query()
        self.assertEqual(result["scope"], "current")
        self.assertEqual(result["review_id"], name)
        self.assertEqual(result["active_release_id"], "experience_old")

    def fingerprints(self, *folders):
        return {f"{folder}/{item}": sha256((self.root / folder / item).read_bytes()).hexdigest()
                for folder in folders for item in (TABLE, MANIFEST, RUN)}

    def test_unchanged_historical_run_is_not_this_review_result(self):
        self.run.update(status="completed_table_updated", table_updated=True)
        for folder in ("before", "candidate"):
            self.pool(self.root / folder)
        review = dict(mode="prepare", result=0, table_changed=False, lane_masks_changed=True,
                      files=self.fingerprints("before", "candidate"))
        write(self.root / "review.json", review)
        result = self.query()
        self.assertTrue(result["table_updated"])
        self.assertFalse(result["review_table_changed"])
        self.assertIn("车道覆盖记录有更新", result["summary"])
        self.assertTrue(result["day_record_matches_before"])
        self.assertIn("与补训前一致", result["summary"])
        self.assertIn("此次补训前后全池表未变化", result["summary"])
        self.assertNotIn("本轮已更新表", result["summary"])
        write(self.root / "candidate" / RUN, dict(self.run, candidate_count=1))
        review.update(files=self.fingerprints("before", "candidate"))
        write(self.root / "review.json", review)
        self.assertFalse(self.query()["day_record_matches_before"])

    def test_review_does_not_adopt_residual_files_from_other_exports(self):
        for mode, folder in (("collect", "before"), ("prepare", "candidate")):
            self.pool(self.root / folder)
            for item in (RUN, MANIFEST, TABLE):
                with self.subTest(mode=mode, item=item):
                    files = self.fingerprints(folder)
                    del files[f"{folder}/{item}"]
                    write(self.root / "review.json", dict(mode=mode, files=files))
                    result = self.query()
                    self.assertEqual(result["status"], "error")
                    self.assertNotIn("run_status", result)
            write(self.root / "review.json", dict(mode=mode))
            self.assertEqual(self.query()["status"], "partial")

    def test_missing_road_is_distinct_from_missing_table(self):
        self.pool(self.root)
        result = self.query(OTHER)
        self.assertFalse(result["road_present_in_table"])
        self.assertIn("未找到该路口的非空经验行", result["summary"])
        self.assertNotIn("该路口的非空经验行", self.query(None)["summary"])
        (self.root / TABLE).unlink()
        result = self.query(OTHER)
        self.assertIsNone(result["road_present_in_table"])
        self.assertIn("缺少归档运行表", result["summary"])

    def test_collect_export_and_cached_file_fingerprint(self):
        self.pool(self.root / "before")
        path = self.root / "before" / RUN
        files = self.fingerprints("before")
        write(self.root / "review.json", {"mode": "collect", "files": files})
        result = self.query()
        self.assertEqual(result["scope"], "before")
        self.assertTrue(result["manifest_matches_table"])
        write(path, dict(self.run, candidate_count=33))
        self.assertEqual(self.query()["status"], "error")

    def test_reference_final_is_distinct_from_selected_hit_with_or_without_index(self):
        self.pool(self.root)
        shadow = write(self.root / SHADOW, self.candidate)
        trace = write(self.root / "server.log", "INFO " + json.dumps(self.decision))
        result = self.query(batch_id="test")
        batch = result["batch"]
        self.assertTrue(batch["selected_new"])
        self.assertTrue(batch["row_matches_active"])
        self.assertEqual(batch["matched_seconds"], {"L": 30})
        self.assertTrue(batch["matched_candidate_selected"])
        self.assertFalse(batch["final_green_changed"])
        index = self.root / "index"
        for path, kind in ((trace, "trace"), (shadow, "shadow")):
            build_evidence_index(path, index, kind)
        with patch.dict("os.environ", AITC_ARCHIVE_INDEX_DIR=str(index)):
            self.assertEqual(self.query(batch_id="test"), result)

    def test_unknown_effect_if_only_hit_or_unverified_version(self):
        self.pool(self.root)
        self.decision["flow_dispatch"] = {"mode": "observed_flow"}
        write(self.root / "server.log", self.decision)
        write(self.root / SHADOW, self.candidate)
        batch = self.query(batch_id="test")["batch"]
        self.assertIsNone(batch["final_green_changed"])
        write(self.root / MANIFEST, dict(self.manifest, created_at_utc=DAY + "T15:00:00+08:00"))
        self.assertIsNone(self.query(batch_id="test")["batch"]["row_matches_active"])
        write(self.root / MANIFEST, dict(self.manifest, active_sha256="0" * 64))
        result = self.query(batch_id="test")
        self.assertFalse(result["manifest_matches_table"])
        self.assertIsNone(result["batch"]["row_matches_active"])
        self.assertEqual(result["status"], "partial")

    def test_batch_is_exact_by_road_day_and_identifier_without_duplicate_guess(self):
        write(self.root / "server.log", dict(self.decision, batch_id="another"))
        rows = [dict(self.candidate, road_id=OTHER), dict(self.candidate, observed_at="2026-12-13T00:00:00+08:00")]
        write(self.root / SHADOW, "\n".join(map(json.dumps, rows)))
        self.assertEqual(self.query(batch_id="test")["status"], "no_match")
        write(self.root / SHADOW, "\n".join(map(json.dumps, [self.candidate] * 2)))
        self.assertEqual(self.query(batch_id="test")["status"], "ambiguous")
        write(self.root / SHADOW, dict(self.candidate, selected_schedule_source="legacy"))
        result = self.query(root=self.root / "logs_data", batch_id="test")
        self.assertFalse(result["batch"]["matched_candidate_selected"])
        self.assertIsNone(result["batch"]["published"])
        self.assertEqual(result["status"], "partial")

    def test_bad_inputs_and_links_are_not_followed(self):
        self.assertEqual(self.query(review_id="../escape")["status"], "error")
        self.assertEqual(self.query(None, batch_id="test")["status"], "error")
        self.assertEqual(learning_evidence(self.root, road=ROAD, day="../other")["status"], "error")
        self.assertEqual(self.query()["status"], "missing")
        outside = Path(self.enterContext(TemporaryDirectory()))
        self.pool(outside)
        (self.root / "experience_pool").symlink_to(outside / "experience_pool")
        with patch.object(Path, "read_bytes", side_effect=AssertionError("读了外部文件")):
            self.assertEqual(self.query()["status"], "error")

    def test_lane_gaps_come_only_from_this_batch(self):
        self.pool(self.root)
        self.candidate["decisions"]["D"] = {
            "status": "fallback_missing_experience_points", "requested_flow": 15,
            "experience_profile": {"unverified_lane_points": 3},
        }
        write(self.root / SHADOW, self.candidate)
        write(self.root / "server.log", "INFO " + json.dumps(self.decision))
        result = self.query(batch_id="test")
        self.assertEqual(result["batch"]["unverified_lane_points"], {"D": 3})
        self.assertIn("车道覆盖未证实，已排除D方向3档", result["summary"])

    def test_only_same_revision_and_same_targets_preserved_at_publication_count(self):
        self.pool(self.root)
        self.decision.update(trace_id="decision-1",
                             flow_dispatch={"mode": "observed_flow", "phases": ["L"], "program": "5"},
                             formatted_plan={"programID": 5, "phase": [{"duration": 30}]})
        fine = dict(observed_at=NOW, experience_revision=self.candidate["experience_road_sha256"],
                    phase_reference=[40], phase_candidate=[30], stage_reasons=["方向经验"], matched_targets={"L": 30})
        flow = dict(success=True, cross_id=ROAD, batch_id="test", state="5", fine_turn=fine, phase_names=["L"])
        write(self.root / SHADOW, self.candidate)

        def check(**changes):
            log = "INFO flow_control " + json.dumps(dict(flow, fine_turn=dict(fine, **changes)))
            write(self.root / "server.log", log + "\nINFO " + json.dumps(self.decision))
            return self.query(batch_id="test")

        issue = "insufficient_stable_stage_feedback"
        self.assertIsNone(check(input_issue=issue)["batch"]["final_green_changed"])
        mismatch = check(experience_lane_masks_sha256="0"*64)
        self.assertIsNone(mismatch["batch"]["final_green_changed"])
        self.assertIn("与候选一致的车道覆盖版本", mismatch["missing"])
        self.assertTrue(check(cold_start_issue=issue)["batch"]["final_green_changed"])
        result = check()
        self.assertEqual(result["decision_trace_id"], "decision-1")
        self.assertEqual(result["decision_batch_id"], "test")
        self.assertTrue(result["batch"]["final_green_changed"])
        self.assertEqual(result["batch"]["retained_adjustments"][0]["reference"], 40)
        index = self.root / "index"
        build_evidence_index(self.root / "server.log", index, "trace")
        with patch.dict("os.environ", AITC_ARCHIVE_INDEX_DIR=str(index)):
            self.assertEqual(self.query(batch_id="test"), result)
        build_evidence_index(self.root / SHADOW, index, "shadow")
        modes = {}
        with (patch.dict("os.environ", AITC_ARCHIVE_INDEX_DIR=str(index)),
              patch("datahub.learning_evidence._full_scan", side_effect=AssertionError("重扫了服务日志")),
              patch("datahub.archive._full_scan", side_effect=AssertionError("重扫了候选日志"))):
            self.assertEqual(self.query(batch_id="test", lookup_modes=modes), result)
            self.assertEqual(modes, {"shadow": "index", "trace": "index"})
        for state in ("2", None):
            flow["state"] = state
            self.assertIsNone(check()["batch"]["final_green_changed"])
        flow["flow_dispatch"] = {"program": "5"}
        self.assertTrue(check()["batch"]["final_green_changed"])
        flow["state"] = "5"
        flow["flow_dispatch"]["program"] = "2"
        self.assertIsNone(check()["batch"]["final_green_changed"])
        del flow["flow_dispatch"]
        text = "INFO flow_control " + json.dumps(flow)
        log = write(self.root / "server.log", "\n".join((text, text[:-2], "INFO " + json.dumps(self.decision))))
        bad = self.query(batch_id="test")
        self.assertEqual(bad["status"], "partial")
        self.assertIsNone(bad["batch"]["final_green_changed"])
        self.assertIn("完整可读的同批阶段调整依据", bad["missing"])
        build_evidence_index(log, index, "trace")
        with patch.dict("os.environ", AITC_ARCHIVE_INDEX_DIR=str(index)):
            self.assertEqual(self.query(batch_id="test"), bad)
        nested = "INFO flow_control " + json.dumps(dict(flow, batch_id="other", link={"batch_id": "test"}))
        truncated = 'INFO flow_control {"cross_id":"' + ROAD + '",'
        for rows, reason in (((nested, text, text), "唯一的同批阶段调整依据"),
                             ((text, truncated), "完整可读的同批阶段调整依据")):
            write(log, "\n".join((*rows, "INFO " + json.dumps(self.decision))))
            bad = self.query(batch_id="test")
            self.assertIn(reason, bad["missing"])
            self.assertIsNone(bad["batch"]["final_green_changed"])
            build_evidence_index(log, index, "trace")
            with patch.dict("os.environ", AITC_ARCHIVE_INDEX_DIR=str(index)):
                self.assertEqual(self.query(batch_id="test"), bad)
        for changes in (dict(observed_at="2026-12-11T23:59:59+08:00"), dict(experience_revision="0" * 64),
                        dict(stage_reasons=["缺测守底数"]), dict(matched_targets={"L": 31}),
                        dict(phase_candidate=[31]), dict(phase_reference=[30])):
            with self.subTest(changes=changes):
                self.assertIsNone(check(**changes)["batch"]["final_green_changed"])
        self.decision["fallback_reason"] = ["safety:invalid"]
        self.assertIsNone(check()["batch"]["final_green_changed"])
        self.decision["fallback_reason"] = []
        self.decision["formatted_plan"]["phase"][0]["duration"] = 60
        self.decision["flow_dispatch"]["phases"] = flow["phase_names"] = ["U"]
        self.candidate["decisions"]["U"]["capacity_at_selected_time"] = 10
        self.candidate["decisions"].pop("L")
        write(self.root / SHADOW, self.candidate)
        batch = check(phase_candidate=[60], matched_targets={}, over_capacity_targets={"U": 60},
                      stage_reasons=["超出经验容量，只加不减"])["batch"]
        self.assertTrue(batch["final_green_changed"])
        self.assertEqual(batch["matched_seconds"], {})
        write(self.root / "server.log", "\n".join([json.dumps(self.decision)] * 2))
        result = self.query(batch_id="test")
        self.assertEqual(result["status"], "ambiguous")
        self.assertNotIn("decision_trace_id", result)
