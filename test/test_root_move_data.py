"""隔离构造与 1221 写盘格式相同的合成池，不接触开发或生产实例。"""
from __future__ import annotations

from datetime import date
import fcntl
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from deployment.root_move import data


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) if not isinstance(value, str) else value, encoding="utf-8")
    return path


def digest(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def make_pool(root, seconds="38"):
    table = {"1900001": {"U": {seconds: [0, 0, 4, 0, 0, 0, 0, 0, 0, 0]}}}
    previous = {"1900001": {"U": {"35": [0] * 10}}}
    name = "experience_20261220T000000Z_" + digest(table)[:12]
    runtime = put(root / data._TABLE, table)
    version = put(root / "experience_versions" / (name + ".json"), table)
    rollback = put(version.with_name(name + "_previous.json"), previous)
    state = {"rolling_table": table, "pending_publication": False,
             "seeded_point_lane_masks": {f"1900001/U/{seconds}": [2]}}
    put(root / data._SAMPLES, {"version": 2, "roads": {}, "state": state})
    put(root / data._ROLLING, table)
    return put(root / data._MANIFEST, {
        "schema_version": 1, "release_id": name, "runtime_path": str(runtime),
        "version_path": str(version), "rollback_version_path": str(rollback),
        "active_sha256": digest(table), "previous_sha256": digest(previous),
        "source_metadata": {"note": "历史来源不改写"},
    })


class MoveDataTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.old = self.base / "untrusted" / "AITC-V3.0.1221.0"
        self.new = self.base / "trusted" / self.old.name
        self.new.mkdir(parents=True)
        self.shared = self.old.parent / "shared"
        for rel in data.REQUIRED:
            put(self.old / rel, {})
        self.schedule = put(self.old / data._SCHEDULE / "Time_schedule_1900001.json", [10])
        put(self.old / "datahub/runtime/runtime/flow.jsonl", "{}\n")
        put(self.old / "server.log.2026-12-19", "history")
        put(self.old / "Server_AITC.py", "raise RuntimeError")
        put(self.old / ".env", "not copied")
        put(self.old / ".venv/bin/python", "not copied")
        put(self.shared / data._CONTROLLER, {"roads": {}, "issues": {}})
        self.log = put(self.shared / "logs_data/flow/2026-12-19_flow.txt", "synthetic")
        self.manifest = make_pool(self.shared)
        self.meta = json.loads(self.manifest.read_bytes())
        self.stage = self.new.parent / "stage"
        self.stage.mkdir(mode=0o700)

    def copy(self):
        return data.copy_snapshot(self.old, self.new, self.stage)

    def test_online_capture_lists_both_edited_configs_and_preserves_copy(self):
        verify = data._verify

        def edit_after_copy(path, sha):
            verify(path, sha)
            if path.name == "road_info.json":
                for name in ("cross_info", "road_info"):
                    put(self.old / f"lib/{name}.json", {"new": "private-value"})

        with patch.object(data, "_verify", edit_after_copy), self.assertRaisesRegex(
                ValueError, r"修改 .*cross_info.json.*修改 .*road_info.json") as error:
            data.copy_snapshot(self.old, self.new, self.stage, online=True)
        self.assertNotIn("private-value", str(error.exception))
        self.assertEqual((self.stage / "version/lib/road_info.json").read_text(), "{}")
        self.assertIn("private-value", (self.old / "lib/road_info.json").read_text())
        self.assertFalse((self.new.parent / "shared").exists())

    def test_snapshot_is_data_only_and_relocates_without_touching_old(self):
        self.shared.chmod(0o777)
        self.log.chmod(0o777)
        put(self.shared / ".aitc-start.lock", "")
        lock = put(self.shared / (data._SAMPLES + ".lock"), "")
        before = data.inspect(self.old, self.new)
        self.assertEqual(before, self.copy())
        staged = self.stage / "shared"
        after = json.loads((staged / data._MANIFEST).read_bytes())
        for field in ("runtime_path", "version_path", "rollback_version_path"):
            self.assertEqual(after.pop(field), str(self.new.parent / "shared" /
                                                    Path(self.meta.pop(field)).relative_to(self.shared)))
        self.assertEqual(after, self.meta)
        self.assertEqual((self.stage / "original/shared" / data._MANIFEST).read_bytes(), self.manifest.read_bytes())
        self.assertTrue(lock.exists())
        self.assertEqual(set(before["source"]), set(before["files"]))
        self.assertEqual([k for k in before["files"] if before["files"][k] != before["source"][k]],
                         ["shared/" + data._MANIFEST])
        self.assertIn("version/datahub/runtime/runtime/flow.jsonl", before["files"])
        self.assertIn("version/server.log.2026-12-19", before["files"])
        self.assertIn("version/time_schedule/schedule_json/Time_schedule_1900001.json", before["files"])
        for name, sha in before["files"].items():
            entry = self.stage / name
            self.assertFalse(name.endswith((".lock", ".py", ".env", "/python")))
            self.assertEqual(hashlib.sha256(entry.read_bytes()).hexdigest(), sha)
            self.assertEqual(entry.stat().st_mode & 0o777, 0o600)
        self.assertEqual((staged / "logs_data").stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.log.stat().st_mode & 0o777, 0o777)
        with self.assertRaises(ValueError):
            self.copy()  # 不复用残留目录。

    def test_essential_history_date_and_state(self):
        since = date(2026, 12, 20)
        expected = set()
        for day in ("2026-12-19", "2026-12-20", "2027-01-03"):
            names = [f"{kind}/{day}_{kind}.txt" for kind in ("flow", "extend", "queue", "flow_pre", "queue_pre")]
            names += [f"{kind}_predictions/{kind}_predictions_{day}.json" for kind in ("flow", "queue")]
            names.append(f"experience_pool/daily/{day}/observations.json")
            for name in names:
                put(self.shared / "logs_data" / name, {})
                if day != "2026-12-19":
                    expected.add("shared/logs_data/" + name)
        before = data.inspect(self.old, self.new, online=True, since=since)
        result = data.copy_snapshot(self.old, self.new, self.stage, since=since)
        self.assertEqual(result["files"], before["files"])
        self.assertEqual({k for k in result["files"] if k.startswith("shared/logs_data/")}, expected)
        for rel in (data._CONTROLLER, data._TABLE, data._SAMPLES, data._ROLLING, data._MANIFEST,
                    Path(self.meta["rollback_version_path"]).relative_to(self.shared)):
            self.assertTrue((self.stage / "shared" / rel).is_file())
        self.assertTrue((self.stage / "version" / self.schedule.relative_to(self.old)).is_file())
        self.assertTrue(self.log.is_file())

    def test_essential_skips_output_trees_and_server_logs(self):
        # 目录里特意放入未登记的条目，精简模式不应进入这些纯输出目录。
        for name in ("EXP", "control_snapshots"):
            put(self.shared / "logs_data" / name / "unmanaged", "old")
        skipped = [put(self.old / "AITC.log", "old"), self.old / "server.log.2026-12-19",
                   put(self.shared / "server_logs/server.log", "old"),
                   put(self.shared / "logs_data/send/2026-12-19_send.txt", "old")]
        with patch.object(data, "_source_file", wraps=data._source_file) as opened:
            result = data.copy_snapshot(self.old, self.new, self.stage, since=date(2026, 12, 19))
        self.assertFalse({c.args[0] for c in opened.call_args_list}.intersection(skipped))
        self.assertTrue(all(p.exists() for p in skipped))
        self.assertIn("shared/" + str(self.log.relative_to(self.shared)), result["files"])
        self.assertFalse((self.stage / "shared/logs_data/EXP").exists())
        self.assertFalse((self.stage / "shared/logs_data/control_snapshots").exists())
        with self.assertRaises(ValueError):
            data.inspect(self.old, self.new)

    def test_essential_preserves_only_confirmed_archive(self):
        archive = self.shared / "logs_data/data-20261112.tar.gz"
        with archive.open("xb") as stream:
            stream.truncate(180027342)
        stat = archive.stat()
        with self.assertRaises(ValueError):
            data.inspect(self.old, self.new)
        with patch.object(data, "_source_file", wraps=data._source_file) as opened:
            result = data.copy_snapshot(self.old, self.new, self.stage, since=date(2026, 12, 19))
        self.assertEqual(result["retained_archives"], ["shared/logs_data/data-20261112.tar.gz"])
        self.assertNotIn(archive, [c.args[0] for c in opened.call_args_list])
        self.assertEqual(data._identity(archive.stat()), data._identity(stat))
        self.assertFalse((self.stage / "shared" / archive.relative_to(self.shared)).exists())
        alias = self.base / "alias"
        alias.hardlink_to(archive)
        with self.assertRaises(ValueError):
            data.inspect(self.old, self.new, since=date(2026, 12, 19))
        alias.unlink()
        other = archive.rename(archive.with_name("data-20261113.tar.gz"))
        with self.assertRaises(ValueError):
            data.inspect(self.old, self.new, since=date(2026, 12, 19))
        other.rename(archive)
        archive.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            data.inspect(self.old, self.new, since=date(2026, 12, 19))

    def test_essential_rejects_unsafe_entries(self):
        logs = self.shared / "logs_data"
        for name in ("EXP", "control_snapshots", "data-20261112.tar.gz", "flow/2025-01-01_flow.txt"):
            path = logs / name
            path.symlink_to(self.base)
            with self.subTest(name=name, guard="link"), self.assertRaises(ValueError):
                data.inspect(self.old, self.new, since=date(2026, 12, 19))
            path.unlink()
        put(logs / "flow/unexpected.txt", "unknown")
        with self.assertRaises(ValueError):
            data.inspect(self.old, self.new, since=date(2026, 12, 19))

    def test_final_pass_covers_add_delete_and_modify(self):
        first = data.inspect(self.old, self.new)
        added = put(self.old / "lib/code_config.json", {"a": 1})
        self.log.write_text("late")
        self.schedule.unlink()
        final = self.copy()
        self.assertNotEqual(first["source"], final["source"])
        self.assertNotIn(str(self.schedule.relative_to(self.old)), data.version_files(self.old))
        self.assertEqual((self.stage / "version/lib/code_config.json").read_bytes(), added.read_bytes())
        self.assertFalse((self.stage / "version" / self.schedule.relative_to(self.old)).exists())
        self.assertEqual((self.stage / "shared" / self.log.relative_to(self.shared)).read_text(), "late")

    def test_selected_candidate_with_unchanged_before_and_failed_previous(self):
        work = self.shared / "experience_reviews/AITC-V3.0.1221.0-good"
        put(self.shared / data._CURRENT, work.name + "\n")
        put(work / "review.json", {"mode": "prepare", "result": 0, "source": str(self.shared)})
        put(work / (work.name + ".tar.gz"), "never unpack")
        for path in (self.manifest, self.shared / data._SAMPLES, self.shared / data._TABLE,
                     Path(self.meta["version_path"]), Path(self.meta["rollback_version_path"])):
            put(work / "before" / path.relative_to(self.shared), path.read_text())
        hashes = {str(f.relative_to(work)): hashlib.sha256(f.read_bytes()).hexdigest()
                  for f in (work / "before").rglob("*") if f.is_file()}
        put(work / "review.json", {"mode": "prepare", "result": 0, "source": str(self.shared), "files": hashes})
        candidate = make_pool(work / "candidate", "40")
        put(work.parent / "older/review.json", {"mode": "prepare", "result": 1})
        make_pool(work.parent / "older/candidate", "39")
        moved = self.copy()
        self.assertEqual(moved["pool"], f"shared/experience_reviews/{work.name}/candidate")
        self.assertEqual(moved["active_sha256"], json.loads(candidate.read_bytes())["active_sha256"])
        self.assertNotEqual(moved["active_sha256"], self.meta["active_sha256"])
        new_work = self.stage / "shared/experience_reviews" / work.name
        self.assertEqual((new_work / "before" / data._MANIFEST).read_bytes(), self.manifest.read_bytes())
        self.assertFalse((new_work / (work.name + ".tar.gz")).exists())
        (self.stage / "shared").rename(self.new.parent / "shared")
        (self.stage / "version").rename(self.new)
        spare = self.base / "spare" / self.new.name
        self.assertEqual(data.inspect(self.new, spare)["source"], moved["files"])
        put(work / "review.json", {"mode": "prepare", "result": 1})
        with self.assertRaises(ValueError):
            data.inspect(self.old, self.new)

    def test_rejects_outside_and_corrupt_versions_including_same_basename(self):
        rollback = Path(self.meta["rollback_version_path"])
        for field in ("runtime_path", "version_path", "rollback_version_path", "active_sha256", "previous_sha256"):
            with self.subTest(field=field, guard="field"), self.assertRaises(ValueError):
                put(self.manifest, {**self.meta, field: str(self.base / Path(self.meta[field]).name)})
                data.inspect(self.old, self.new)
        put(self.manifest, self.meta)
        put(rollback, {"stale": {}})
        with self.assertRaises(ValueError):
            self.copy()
        rollback.unlink()
        with self.assertRaises(ValueError):
            self.copy()
        put(self.manifest, {**self.meta, "previous_sha256": None})
        self.assertEqual(self.copy()["active_sha256"], self.meta["active_sha256"])

    def test_rejects_suspicious_files_and_unknown_authority(self):
        for rel in ("logs_data/flow/payload.sh", "experience_pool/extra.json", "unknown",
                    "experience_versions/active_manifest.json.pending", ".aitc-upgrade/active.json",
                    "config/lib/cross_info.json", "experience_reviews/current"):
            with self.subTest(rel=rel, guard="rel"), self.assertRaises(ValueError):
                put(self.shared / rel, "../../other")
                data.inspect(self.old, self.new)
            (self.shared / rel).unlink()
            if rel.startswith((".aitc-upgrade/", "config/")):
                (self.shared / rel).parent.rmdir()
                if rel.startswith("config/"):
                    (self.shared / "config").rmdir()
        self.log.rename(self.base / "outside")
        self.log.symlink_to(self.base / "outside")
        with self.assertRaises((OSError, ValueError)):
            data.inspect(self.old, self.new)
        self.log.unlink()
        self.log.hardlink_to(self.base / "outside")
        with self.assertRaises(ValueError):
            data.inspect(self.old, self.new)
        self.log.unlink()
        self.log.parent.rmdir()
        self.log.parent.symlink_to(self.base, target_is_directory=True)
        with self.assertRaises((OSError, ValueError)):
            self.copy()

    def test_refuses_pending_ambiguous_masks_and_busy_pool(self):
        for state in ({"pending_publication": True}, {"seeded_point_lane_masks": {"bad": [2]}},
                      {"rolling_table": json.loads((self.shared / data._TABLE).read_bytes()),
                       "seeded_point_lane_masks": {"1900001/U/38": [10]}}):
            with self.subTest(state=state, guard="state"), self.assertRaises(ValueError):
                put(self.shared / data._SAMPLES, {"roads": {}, "state": state})
                data.inspect(self.old, self.new)
        make_pool(self.shared)
        lock = put(self.shared / (data._SAMPLES + ".lock"), "")
        with lock.open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                data.inspect(self.old, self.new)

    def test_mutation_during_copy_invalidates_snapshot(self):
        verify = data._verify

        def race(path, sha):
            verify(path, sha)
            if path.name == self.log.name:
                put(self.old / "nacos_sync_state.json", {"late": True})

        with patch.object(data, "_verify", race), self.assertRaises(ValueError):
            self.copy()
        self.assertFalse((self.new.parent / "shared").exists())

    def test_live_log_prefix_is_fixed_and_new_minute_waits_for_stopped_scan(self):
        phase = put(self.shared / "logs_data/phase_check/2026-12-19_phase_check.txt", "first\n")
        history = put(self.shared / "logs_data/history/2026-12-19_history.txt", "old\n")
        server = put(self.old / "server.log", "listening\n")
        bucket = put(self.shared / "logs_data/EXP/1900001/EXP_2026-12-19-08-00.json", "{}")
        next_minute = bucket.with_name("EXP_2026-12-19-08-01.json")
        before = {p: p.read_bytes() for p in (self.log, phase, history, server)}
        verify = data._verify

        def append(path, sha):
            verify(path, sha)
            if path.name == self.log.name:
                for item in before:
                    with item.open("ab") as log:
                        log.write(b"received\n")
                put(bucket, {"changed": True})
                put(next_minute, {"late": True})

        with patch.object(data.time, "strftime", return_value="/" + bucket.name):
            initial = data.inspect(self.old, self.new, online=True)
            with patch.object(data, "_verify", append):
                prep = data.copy_snapshot(self.old, self.new, self.stage, online=True)
        self.assertTrue(prep["online"])
        self.assertEqual((prep["appended_files"], prep["deferred_files"]), (4, 2))
        self.assertEqual(prep["files"], initial["files"])
        self.assertFalse((self.stage / "shared" / bucket.relative_to(self.shared)).exists())
        final = self.new.parent / "final"
        final.mkdir(mode=0o700)
        complete = data.copy_snapshot(self.old, self.new, final)
        self.assertEqual(complete, data.inspect(self.old, self.new))
        self.assertNotIn("online", complete)
        for item, original in before.items():
            key = ("version/" + item.name) if item == server else "shared/" + str(item.relative_to(self.shared))
            self.assertEqual((self.stage / key).read_bytes(), original)
            self.assertEqual((final / key).read_bytes(), original + b"received\n")
        for path in bucket, next_minute:
            self.assertEqual((final / "shared" / path.relative_to(self.shared)).read_bytes(), path.read_bytes())

    def test_live_log_rewrite_or_replacement_and_late_settings_are_not_an_append(self):
        verify = data._verify
        for case in ("rewrite", "replace", "shorten", "configuration", "stopped"):
            with self.subTest(case=case, guard="case"):
                put(self.log, "prefix")
                stage = self.new.parent / case
                stage.mkdir(mode=0o700)

                def race(path, sha):
                    verify(path, sha)
                    if path.name != self.log.name:
                        return
                    if case == "rewrite":
                        put(self.log, "REWRITTEN")
                    elif case == "replace":
                        put(self.base / "replacement", "prefix+tail").replace(self.log)
                    elif case == "shorten":
                        put(self.log, "pre")
                    elif case == "configuration":
                        put(self.old / "nacos_sync_state.json", {"unexpected": True})
                    else:
                        put(self.log, "prefix+tail")

                with patch.object(data, "_verify", race), self.assertRaises(ValueError):
                    data.copy_snapshot(self.old, self.new, stage, online=case != "stopped")
