import argparse
import datetime as dt
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lib.data_ANS.experience_release import _canonical_hash
from tools.check_online_learning import _export_evidence, _changed_experience_targets


class OnlineEvidenceExportTest(unittest.TestCase):
    def test_positive_table_seconds_do_not_prove_an_experience_hit(self):
        point = {"requested_flow": 3, "table_green_time": 30, "status": "matched_capacity_threshold"}
        def verify(**changes):
            candidate = {"status": "ok", "quality_passed": True, "selected_schedule_source": "new",
                         "decisions": {"L": point}, **changes}
            return _changed_experience_targets(candidate, {"L": {"30": [4]}}, {})
        self.assertEqual(verify(), {"L": 30})
        for attr in ({"quality_passed": False}, {"status": None}, {"selected_schedule_source": "legacy"}):
            self.assertFalse(verify(**attr))
        for status in ("fallback_missing_experience_points", "over_capacity_at_max_time", None):
            self.assertFalse(verify(decisions={"L": dict(point, status=status)}))

    def test_links_updated_row_to_adoption_and_keeps_send_frame_counts_separate(self):
        road = "1700124"
        start = dt.datetime.fromisoformat("2026-11-19T16:05:00+08:00")
        end = start + dt.timedelta(minutes=20)
        table = {road: {"U": {"30": [3], "31": [4]}}}
        previous = {road: {"U": {"30": [2], "31": [4]}}}
        sample = {road: {"directions": {"U": {"30": [{}, {}]}}}}
        plan = {"id": road, "programID": 1, "phase": [{"duration": 30}]}

        with TemporaryDirectory() as folder:
            root = Path(folder)

            def write(file, value):
                path = root / file
                path.write_text(json.dumps(value), encoding="utf8")
                return path

            table_path = write("table.json", table)
            previous_path = write("previous.json", previous)
            manifest = write("manifest.json", {
                "release_id": "active", "runtime_path": str(table_path), "active_sha256": _canonical_hash(table),
                "previous_sha256": _canonical_hash(previous), "rollback_version_path": str(previous_path),
                "created_at_utc": (start + dt.timedelta(minutes=1)).isoformat(),
                "source_metadata": {"source_date": "2026-11-18"},
            })
            daily = write("daily.json", {"status": "completed_table_updated",
                "pool_collection_road_ids": [road], "table_updated": True, "release": {"release_id": "active"}})
            samples = write("samples.json", {"roads": sample})

            candidate = {"road_id": road, "batch_id": "batch", "runtime_mode": "new",
                         "selected_schedule_source": "new", "experience_road_sha256": _canonical_hash(table[road]),
                         "quality_passed": True, "status": "ok",
                         "decisions": {"U": {"requested_flow": 8, "table_green_time": 30, "status": "matched_capacity_threshold"}}}
            (root / "flow_time_allocator_2026-11-19.jsonl").write_text(
                "\n".join(json.dumps({**candidate, "batch_id": batch, "observed_at": t.isoformat()}) for batch, t in (
                    ("before-release", start), ("batch", start + dt.timedelta(minutes=2)), ("outside", end),
                )) + "\n",
                encoding="utf8",
            )
            unchanged = {**candidate, "batch_id": "unchanged", "observed_at": (start + dt.timedelta(minutes=3)).isoformat(),
                         "decisions": {"U": {"requested_flow": 10, "table_green_time": 31, "status": "matched_capacity_threshold"}}}
            with (root / "flow_time_allocator_2026-11-19.jsonl").open("a", encoding="utf8") as log:
                log.write(json.dumps(unchanged) + "\n")
            decision = root / "server.log"
            decision.write_text("INFO " + json.dumps({"event": "aitc.decision", "intersection_id": road,
                "batch_id": "batch", "status": "published", "plan_sha256": _canonical_hash(plan),
                "flow_dispatch": {"mode": "reference"},
                "safety_report": {"safety_status": "valid"}}), encoding="utf8")
            send = {"additional": {"tlLogic": plan}}
            batched = {**send, "AITC_DECISION_BATCH_ID": "batch", "AITC_EXPERIENCE_PROVENANCE": {"release_id": "active"}}
            (root / "2026-11-19_send.txt").write_text(
                "\n".join(json.dumps({**frame, "AITC_SYS_TS": (start + dt.timedelta(seconds=seconds)).timestamp()})
                          for seconds, frame in ((120, send), (121, batched), (122, batched))) + "\n", encoding="utf8",
            )

            runtime = SimpleNamespace(DEFAULT_CATCHUP_DAYS=1,
                _run_paths=lambda *args, **kw: {"run_manifest": daily, "candidates": samples},
                _source_pair_status=lambda *args: None)
            shadow = SimpleNamespace(_target_road_ids=lambda: {road}, _pilot_mode=lambda _: "new")
            with patch("lib.data_ANS.experience_reader.runtime_experience_path", return_value=table_path):
                result = _export_evidence(argparse.Namespace(start=start, end=end, cross=[road]),
                    root, root, decision, runtime, shadow, SimpleNamespace(active_manifest_path=manifest),
                    lambda _: "19")

        self.assertTrue(result["active_manifest_matches_read_table"])
        self.assertEqual(result["source_days"][0]["roads"][road]["qualified_samples"], 2)
        report = result["roads"][road]
        self.assertEqual(report["candidate_rounds"], 3)
        self.assertEqual(report["current_release_row_seen_rounds"], 2)
        self.assertEqual(report["used_changed_experience_rounds"], 1)
        self.assertEqual(report["send_records"], 3)
        self.assertEqual(report["socket_observations"]["unclassified_records"], 3)
        self.assertIsNone(report["socket_observations"]["same_connection_rebroadcasts"])
        self.assertEqual(report["distinct_sent_plans_matching_final"], 1)
        self.assertEqual(report["sent_program_counts"], {"1": 3})
        self.assertEqual(report["sent_release_counts"], {"unknown": 1, "active": 2})
        self.assertEqual(report["latest_send"]["decision"]["candidate_source"], "new")
        batches = report["sent_batch_evidence"]
        self.assertEqual(batches["send_batches"], 1)
        self.assertEqual(batches["matched_final_batches"], 1)
        self.assertEqual(batches["candidate_sources"], {"new": 1})
        self.assertEqual(batches["safety_statuses"], {"valid": 1})
        self.assertEqual(batches["changed_experience_candidate_batches"], 1)
        self.assertEqual(batches["dispatch_modes_after_changed_hit"], {"reference": 1})
        self.assertEqual(report["latest_send"]["decision"]["changed_experience_targets"], {"U": 30})

    def test_joins_latest_send_by_batch_when_different_decisions_share_the_same_plan(self):
        road = "1700311"
        start = dt.datetime.fromisoformat("2026-11-19T16:05:00+08:00")
        end = start + dt.timedelta(minutes=2)
        plan = {"id": road, "programID": 1, "phase": [{"duration": 38}, {"duration": 37}]}
        fingerprint = _canonical_hash(plan)

        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "flow_time_allocator_2026-11-19.jsonl").write_text(
                "\n".join(json.dumps({
                    "road_id": road, "batch_id": batch, "observed_at": stamp.isoformat(),
                    "selected_schedule_source": source, "selection_fallback_reason": rejection,
                }) for batch, stamp, source, rejection in (
                    ("selected-new", start, "new", None),
                    ("sent-fallback", start - dt.timedelta(seconds=1), "legacy", "empty_flow"),
                )),
                encoding="utf-8",
            )
            decision = root / "server.log"
            decision_text = "\n".join("INFO " + json.dumps({
                "event": "aitc.decision", "intersection_id": road, "batch_id": batch,
                "status": "published", "plan_sha256": fingerprint, "safety_report": safety,
            }) for batch, safety in (
                ("selected-new", {"safety_status": "valid"}),
                ("sent-fallback", {"safety_status": "valid", "fallback_source": "timetable",
                                   "fallback_reason": ["invalid_signal_plan_contract"]}),
            ))
            decision.write_text(decision_text + "\nINFO flow_control " + json.dumps({
                "cross_id": road, "batch_id": "sent-fallback", "fallback": "time_schedule",
            }), encoding="utf-8")
            send_path = root / "2026-11-19_send.txt"
            send_path.write_text("\n".join(json.dumps({
                "AITC_SYS_TS": (start + dt.timedelta(seconds=seconds)).timestamp(),
                "AITC_DECISION_BATCH_ID": batch, "additional": {"tlLogic": outbound},
            }) for seconds, batch, outbound in (
                (1, "sender-only", {**plan, "programID": 0, "phase": []}),
                (2, "sent-fallback", {**plan, "programID": 0}),
                (3, "sent-fallback", plan),
            )), encoding="utf-8")
            runtime = SimpleNamespace(DEFAULT_CATCHUP_DAYS=0)
            shadow = SimpleNamespace(_target_road_ids=lambda: {road}, _pilot_mode=lambda _: "new")
            with patch("lib.data_ANS.experience_reader.runtime_experience_path", return_value=root / "absent"):
                result = _export_evidence(argparse.Namespace(start=start, end=end, cross=[road]),
                    root, root, decision, runtime, shadow, SimpleNamespace(active_manifest_path=root / "absent"),
                    lambda _: "49")
        report = result["roads"][road]
        self.assertEqual(report["sent_program_counts"], {"0": 1, "1": 1})
        self.assertEqual(report["empty_phase_send_records"], 1)
        self.assertEqual(report["new_selected_rounds"], 1)
        self.assertEqual(report["distinct_sent_plans_matching_final"], 0)
        latest = report["latest_send"]
        self.assertEqual(latest["batch_id"], "sent-fallback")
        self.assertEqual(latest["program_id"], 1)
        self.assertEqual(latest["green_seconds"], [38, 37])
        self.assertEqual(latest["decision"]["candidate_source"], "legacy")
        self.assertEqual(latest["decision"]["candidate_rejection_reason"], "empty_flow")
        self.assertEqual(latest["decision"]["safety_fallback_source"], "timetable")
        self.assertEqual(latest["decision"]["coordinator_fallback"], "time_schedule")
        batches = report["sent_batch_evidence"]
        self.assertEqual(batches["send_batches"], 2)
        self.assertEqual(batches["matched_final_batches"], 1)
        self.assertEqual(batches["candidate_sources"], {"legacy": 1})
        self.assertEqual(batches["coordinator_fallbacks"], {"time_schedule": 1})
        self.assertEqual(batches["safety_fallbacks"], {"timetable": 1})
        self.assertIsNone(batches["changed_experience_candidate_batches"])


class ConnectionEvidenceTest(unittest.TestCase):
    def test_midnight_log_delay_keeps_socket_day_and_separate_log_clock(self):
        from datahub.output_store import FileRuntimeOutputStore
        from infra.send_evidence import sent_timestamp

        at = dt.datetime.fromisoformat("2026-12-09T23:59:59.500+08:00").timestamp()
        with TemporaryDirectory() as folder, patch("datahub.output_store.time.time", return_value=at + 2):
            path = FileRuntimeOutputStore(folder).write("send", {"AITC_SOCKET_SENT_AT_MS": int(at * 1000)})
            row = json.loads(path.read_text())
        self.assertEqual(path.name, "2026-12-09_send.txt")
        self.assertEqual(row["AITC_SYS_TS"], int(at + 2))
        self.assertEqual(sent_timestamp(row), at)
        self.assertEqual(sent_timestamp({"AITC_SYS_TS": 10}), 10)

    def test_same_second_multiple_connections_or_repeated_log_is_not_rebroadcast(self):
        from infra.send_evidence import SendEvidence

        evidence = SendEvidence()
        def record(connection, broadcast, batch="b1", frame="p1"):
            evidence.observe({"AITC_CONNECTION_ID": connection, "AITC_BROADCAST_ID": broadcast,
                              "AITC_DECISION_BATCH_ID": batch}, frame)
        record("c1", "round1")
        record("c2", "round1")
        record("c1", "round1")
        record("c1", "round2", frame="p2")
        record("c1", "round3", batch="b2")
        self.assertEqual(evidence.summary()["same_connection_rebroadcasts"], 0)
        record("c1", "round4")
        record(None, "round5")
        self.assertEqual(evidence.summary(), {
            "identified_connections": 2, "unclassified_records": 1,
            "multi_connection_broadcasts": 1, "same_connection_rebroadcasts": 1,
        })
