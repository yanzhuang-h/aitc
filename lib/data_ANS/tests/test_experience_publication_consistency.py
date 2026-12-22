from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

from lib.data_ANS import experience_release as release
from lib.data_ANS import experience_runtime as runtime
from lib.data_ANS.experience_pool import pool_update_lock


class ExperiencePublicationConsistencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.active = self.root / "active.json"
        self.cross = self.root / "cross.json"
        self.versions = self.root / "versions"
        self.manifest = self.versions / "active_manifest.json"
        self.cross.write_text(json.dumps({
            "1700240": {"LaneNo": {"U": {"1": "1B"}}},
        }))
        self.first = {"1700240": {"U": {"60": [0, 50] + [0] * 8}}}
        self.second = {"1700240": {"U": {"60": [0, 80] + [0] * 8}}}
        self.activate(self.first)

    def activate(self, table, masks=None):
        return release.activate_validated_experience_table(
            table, str(self.active), str(self.cross), str(self.versions),
            str(self.manifest), require_manifest=True, seeded_point_lane_masks=masks,
        )

    def interrupt_manifest_write(self, operation):
        original_write = release._write_json_atomic
        def fail_manifest(path, data):
            if str(path) == str(self.manifest):
                raise OSError("interrupted manifest")
            return original_write(path, data)
        with mock.patch.object(release, "_write_json_atomic", side_effect=fail_manifest):
            with self.assertRaisesRegex(OSError, "interrupted"):
                operation()

    def test_manifest_interruption_is_recovered_with_original_rollback_snapshot(self):
        self.interrupt_manifest_write(lambda: self.activate(self.second))
        self.assertEqual(json.loads(self.active.read_text()), self.second)
        self.assertNotEqual(json.loads(self.manifest.read_text())["active_sha256"],
                            release._canonical_hash(self.second))
        self.assertTrue(Path(str(self.manifest) + ".pending").exists())
        result = self.activate(self.second)
        self.assertTrue(result["unchanged"])
        manifest = json.loads(self.manifest.read_text())
        self.assertEqual(manifest["active_sha256"], release._canonical_hash(self.second))
        self.assertEqual(json.loads(Path(manifest["rollback_version_path"]).read_text()), self.first)
        self.assertFalse(Path(str(self.manifest) + ".pending").exists())
        release.rollback_experience_table(str(self.active), str(self.manifest), str(self.cross))
        self.assertEqual(json.loads(self.active.read_text()), self.first)

    def rollback(self):
        return release.rollback_experience_table(
            str(self.active), str(self.manifest), str(self.cross),
        )

    def test_new_measured_zero_publishes_and_rolls_back_masks_with_same_table(self):
        self.cross.write_text(json.dumps({"1700240": {"LaneNo": {"U": {"1": "1B", "2": "1B"}}}}))
        partial = {"1700240/U/60": [1]}
        full = {"1700240/U/60": [1, 2]}
        before = self.activate(self.first, partial)["manifest"]
        self.interrupt_manifest_write(lambda: self.activate(self.first, full))
        resumed = self.activate(self.first, full)
        self.assertTrue(resumed["unchanged"])
        after = resumed["manifest"]
        self.assertEqual(before["active_sha256"], after["active_sha256"])
        self.assertNotEqual(before["release_id"], after["release_id"])
        self.assertEqual(after["seeded_point_lane_masks"], full)
        self.assertEqual(after["rollback_seeded_point_lane_masks"], partial)
        self.rollback()
        restored = json.loads(self.manifest.read_text())
        self.assertEqual(restored["seeded_point_lane_masks"], partial)
        self.assertEqual(restored["release_id"], before["release_id"])
        self.assertEqual(json.loads(self.active.read_text()), self.first)

    def test_rejects_masks_for_unknown_point_or_invalid_lane_before_publication(self):
        before = self.active.read_bytes(), self.manifest.read_bytes()
        for masks in ({"1700240/U/91": [1]}, {"1700240/U/60": [10]}, {"1700240/U/60": [True]}):
            with self.subTest(masks=masks), self.assertRaisesRegex(release.ExperienceReleaseError, "mask"):
                self.activate(self.second, masks)
            self.assertEqual((self.active.read_bytes(), self.manifest.read_bytes()), before)

    def test_manual_merge_keeps_only_unmodified_direction_masks(self):
        self.cross.write_text(json.dumps({"1700240": {"LaneNo": {"U": {"1": "1B"}, "D": {"1": "1B"}}}}))
        table = {"1700240": {**self.first["1700240"], "D": {"30": [0, 10] + [0] * 8}}}
        masks = {"1700240/U/60": [1], "1700240/D/30": [1]}
        self.activate(table, masks)
        merged = self._manual_release(activate=True)
        self.assertEqual(merged["manifest"]["seeded_point_lane_masks"], {"1700240/D/30": [1]})
        self.rollback()
        self.assertEqual(json.loads(self.manifest.read_text())["seeded_point_lane_masks"], masks)

    def test_rollback_removes_new_road_from_online_cache_and_restores_provenance(self):
        from lib.data_ANS.experience_reader import load_experience_table

        first_manifest = json.loads(self.manifest.read_text())
        cross = json.loads(self.cross.read_text())
        cross["1700087"] = cross["1700240"]
        self.cross.write_text(json.dumps(cross))
        second = {**self.second, "1700087": self.second["1700240"]}
        release.activate_validated_experience_table(
            second, str(self.active), str(self.cross), str(self.versions),
            required_road_ids=sorted(second), release_kind="daily_experience_pool",
            allow_legacy_records=True,
        )
        before = json.loads(self.manifest.read_text())
        # 线上旧清单只有前表的指纹，没有独立保存前表的校验选项。
        before.pop("rollback_validation_options", None)
        self.manifest.write_text(json.dumps(before))
        self.assertIn("1700087", load_experience_table(online_path=self.active))

        result = self.rollback()

        self.assertEqual(result["removed_online_road_ids"], ["1700087"])
        self.assertEqual(load_experience_table(online_path=self.active), self.first)
        self.assertEqual(load_experience_table(online_path=self.active, road_id="1700087"), {})
        restored = json.loads(self.manifest.read_text())
        self.assertEqual(restored["release_id"], first_manifest["release_id"])
        self.assertEqual(restored["active_sha256"], first_manifest["active_sha256"])
        self.assertEqual(json.loads(Path(restored["version_path"]).read_text()), self.first)
        self.assertEqual(restored["previous_release_id"], before["release_id"])
        self.assertEqual(restored["previous_sha256"], before["active_sha256"])
        self.assertEqual(json.loads(Path(restored["rollback_version_path"]).read_text()), second)
        self.assertEqual(restored["validation_options"]["required_road_ids"], ["1700240"])
        self.assertTrue(self.rollback()["unchanged"])
        self.assertEqual(json.loads(self.manifest.read_text()), restored)

    def test_rollback_rejects_bad_digest_stale_manifest_or_missing_config_before_writing(self):
        self.activate(self.second)
        original = json.loads(self.manifest.read_text())
        backup = Path(original["rollback_version_path"])
        original_cross = self.cross.read_bytes()
        for fault in ("swapped", "stale", "unverified", "missing_cross", "bad_structure", "bad_json"):
            with self.subTest(fault=fault):
                manifest = original.copy()
                self.cross.write_bytes(original_cross)
                self.active.write_text(json.dumps(self.second))
                backup.write_text(json.dumps(self.first))
                if fault == "swapped":
                    backup.write_text(json.dumps(self.second))
                elif fault == "stale":
                    self.active.write_text(json.dumps(self.first))
                elif fault == "unverified":
                    manifest.pop("previous_sha256")
                elif fault == "missing_cross":
                    self.cross.unlink()
                elif fault == "bad_json":
                    backup.write_text("{")
                else:
                    broken = {"1700240": {"U": {"60": [0, 3]}}}
                    backup.write_text(json.dumps(broken))
                    manifest["previous_sha256"] = release._canonical_hash(broken)
                self.manifest.write_text(json.dumps(manifest))
                before = self.active.read_bytes(), self.manifest.read_bytes()
                with self.assertRaises(release.ExperienceReleaseError):
                    self.rollback()
                self.assertEqual((self.active.read_bytes(), self.manifest.read_bytes()), before)

    def test_rollback_keeps_previous_strict_lane_validation(self):
        release.activate_validated_experience_table(
            self.second, str(self.active), str(self.cross), str(self.versions),
            allow_legacy_records=True,
        )
        self.cross.write_text(json.dumps({"1700240": {"LaneNo": {"U": {"2": "1B"}}}}))
        with self.assertRaisesRegex(release.ExperienceReleaseError, "configured lanes"):
            self.rollback()
        self.assertEqual(json.loads(self.active.read_text()), self.second)

    def test_old_rollback_repairs_identity_exactly_once(self):
        previous = json.loads(self.manifest.read_text())
        self.activate(self.second)
        stale = json.loads(self.manifest.read_text())
        stale.pop("rollback_validation_options")
        stale.update(active_sha256=previous["active_sha256"], rollback_applied=True,
                     rolled_back_at_utc="2026-12-08T08:00:00+00:00")
        self.manifest.write_text(json.dumps(stale))
        self.active.write_text(json.dumps(self.first))

        self.assertFalse(self.rollback()["unchanged"])
        restored = json.loads(self.manifest.read_text())
        self.assertEqual(restored["release_id"], previous["release_id"])
        self.assertEqual(restored["previous_sha256"], release._canonical_hash(self.second))
        self.assertEqual(restored["rolled_back_at_utc"], stale["rolled_back_at_utc"])
        self.assertTrue(self.rollback()["unchanged"])
        self.assertEqual(json.loads(self.active.read_text()), self.first)

    def test_non_object_runtime_is_not_an_empty_initial_release(self):
        before = self.manifest.read_bytes()
        for raw in ("null", "[]"):
            with self.subTest(raw=raw):
                self.active.write_text(raw)
                with self.assertRaisesRegex(release.ExperienceReleaseError, "JSON object"):
                    self.activate(self.second)
                self.assertEqual(self.active.read_text(), raw)
                self.assertEqual(self.manifest.read_bytes(), before)

    def test_missing_rollback_policy_never_inherits_active_legacy_setting(self):
        release.activate_validated_experience_table(
            self.second, str(self.active), str(self.cross), str(self.versions),
            allow_legacy_records=True,
        )
        stale = json.loads(self.manifest.read_text())
        stale.pop("rollback_validation_options")
        self.manifest.write_text(json.dumps(stale))
        self.cross.write_text(json.dumps({"1700240": {"LaneNo": {"U": {"2": "1B"}}}}))
        with self.assertRaisesRegex(release.ExperienceReleaseError, "strict_no_prior_policy"):
            self.rollback()
        self.assertEqual(json.loads(self.active.read_text()), self.second)

    def test_verified_old_daily_only_carries_identical_legacy_points(self):
        legacy = {"1700240": {"U": {"60": [0, 0, 9] + [0] * 7}}}
        for value in (4, 9):
            with self.subTest(value=value):
                for table in (legacy, {"1700240": {"U": {"60": [0, 0, value] + [0] * 7,
                                                           "70": [0, 12] + [0] * 8}}}):
                    release.activate_validated_experience_table(
                        table, str(self.active), str(self.cross), str(self.versions),
                        release_kind="daily_experience_pool", allow_legacy_records=True,
                    )
                before = json.loads(self.manifest.read_text())
                before.pop("rollback_validation_options")
                self.manifest.write_text(json.dumps(before))
                if value == 4:
                    with self.assertRaisesRegex(release.ExperienceReleaseError, "changed legacy rows"):
                        self.rollback()
                    self.assertEqual(json.loads(self.active.read_text()), table)
                else:
                    self.assertEqual(self.rollback()["validation_policy_source"], "legacy_daily_unchanged_only")
                    self.assertEqual(json.loads(self.active.read_text()), legacy)

    def test_interrupted_rollback_recovers_once_without_reactivating_withdrawn_table(self):
        self.activate(self.second)
        self.interrupt_manifest_write(self.rollback)
        self.assertTrue(self.rollback()["unchanged"])
        self.assertEqual(json.loads(self.active.read_text()), self.first)
        self.assertEqual(json.loads(self.manifest.read_text())["active_sha256"],
                         release._canonical_hash(self.first))
        self.assertFalse(Path(str(self.manifest) + ".pending").exists())

    def _manual_release(self, *, activate):
        candidate, selection, completion = [self.root / name for name in
                                            ["candidate.json", "selection.json", "completion.json"]]
        candidate.write_text(json.dumps(self.second))
        selected = str(self.root / "selected.json")
        selection.write_text(json.dumps({
            "selection": "audit_gated_nearest_rank_percentile_per_lane",
            "policy": {"min_sample_count": 5, "min_date_support": 2},
            "summary": {"accepted_points": 1}, "output_path": selected,
        }))
        completion.write_text(json.dumps({
            "completion_mode": "preserve_trusted_points_interpolation",
            "summary": {"source_points": 1, "completed_points": 1,
                        "changed_source_points": 0, "removed_source_points": 0},
            "input_path": selected, "output_path": str(candidate),
        }))
        return release.release_experience_table(
            str(candidate), str(selection), str(completion), str(self.active),
            str(self.cross), str(self.versions), str(self.manifest), activate=activate,
        )

    def test_merge_preserves_proven_policy_for_legacy_rows_across_releases(self):
        legacy = {"1700240": {"D": {"30": [0, 10] + [0] * 8}}}
        release.activate_validated_experience_table(
            legacy, str(self.active), str(self.cross), str(self.versions), allow_legacy_records=True,
        )
        prior = json.loads(self.manifest.read_text())
        prior.pop("validation_options")  # 老版本仍有整表校验记录
        self.manifest.write_text(json.dumps(prior))
        merged = self._manual_release(activate=True)
        self.assertTrue(merged["manifest"]["validation_options"]["allow_legacy_records"])
        self.assertTrue(merged["manifest"]["rollback_validation_options"]["allow_legacy_records"])
        self.activate(self.first)
        self.rollback()
        self.assertEqual(json.loads(self.active.read_text()), merged["merged_table"])

    def test_release_preview_does_not_repair_or_modify_pending_metadata(self):
        self.interrupt_manifest_write(lambda: self.activate(self.second))
        pending = Path(str(self.manifest) + ".pending")
        before = (self.active.read_bytes(), self.manifest.read_bytes(), pending.read_bytes())
        result = self._manual_release(activate=False)
        self.assertFalse(result["activated"])
        self.assertEqual((self.active.read_bytes(), self.manifest.read_bytes(), pending.read_bytes()), before)

    def test_unproven_legacy_interruption_is_not_acknowledged_as_complete(self):
        self.active.write_text(json.dumps(self.second))
        with self.assertRaisesRegex(release.ExperienceReleaseError, "manifest"):
            self.activate(self.second)
        self.assertEqual(json.loads(self.active.read_text()), self.second)
        self.assertEqual(json.loads(self.manifest.read_text())["active_sha256"],
                         release._canonical_hash(self.first))

    def test_all_public_writers_and_daily_job_share_runtime_table_lock(self):
        for kind in ["activate", "release", "rollback", "daily"]:
            with self.subTest(kind=kind), ThreadPoolExecutor(max_workers=1) as executor:
                started = threading.Event()
                entered = threading.Event()
                def stop_on_entry(*args, **kwargs):
                    entered.set()
                    raise RuntimeError("entered protected body")
                def work():
                    started.set()
                    if kind == "activate":
                        return self.activate(self.second)
                    if kind == "release":
                        return release.release_experience_table(
                            "candidate", "selection", "completion", str(self.active),
                            str(self.cross), str(self.versions),
                        )
                    if kind == "rollback":
                        return release.rollback_experience_table(
                            str(self.active), str(self.manifest), str(self.cross),
                        )
                    return runtime.run_experience_pool_day(dt.date(2026, 11, 12))
                target_module = runtime if kind == "daily" else release
                target_name = "_run_experience_pool_day_unlocked" if kind == "daily" else "_load_json"
                env = {"AITC_EXPERIENCE_POOL_STATE_DIR": str(self.root / "state"),
                       "AITC_EXPERIENCE_RUNTIME_TABLE": str(self.active)}
                with mock.patch.dict(os.environ, env), \
                        mock.patch.object(target_module, target_name, side_effect=stop_on_entry):
                    with pool_update_lock(self.active):
                        future = executor.submit(work)
                        self.assertTrue(started.wait(1))
                        self.assertFalse(entered.wait(0.05))
                    with self.assertRaisesRegex(RuntimeError, "protected body"):
                        future.result(timeout=2)
                self.assertTrue(entered.is_set())

    def test_runtime_file_alias_keeps_shared_target_during_publish_and_rollback(self):
        alias = self.root / "runtime_alias.json"
        alias.symlink_to(self.active)
        release.activate_validated_experience_table(
            self.second, str(alias), str(self.cross), str(self.versions),
            str(self.manifest), require_manifest=True,
        )
        self.assertTrue(alias.is_symlink())
        self.assertEqual(json.loads(self.active.read_text()), self.second)
        release.rollback_experience_table(str(alias), str(self.manifest), str(self.cross))
        self.assertTrue(alias.is_symlink())
        self.assertEqual(json.loads(self.active.read_text()), self.first)

    def test_symlink_alias_is_reentrant_for_same_thread(self):
        real = self.root / "real"
        real.mkdir()
        alias = self.root / "alias"
        alias.symlink_to(real, target_is_directory=True)
        code = (
            "from lib.data_ANS.experience_pool import pool_update_lock; "
            "from contextlib import ExitStack; "
            "stack=ExitStack(); "
            f"stack.enter_context(pool_update_lock({str(real / 'table.json')!r})); "
            f"stack.enter_context(pool_update_lock({str(alias / 'table.json')!r})); "
            "stack.close()"
        )
        result = subprocess.run([sys.executable, "-c", code], capture_output=True,
                                text=True, timeout=3)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
