import json
import os
from pathlib import Path
from tools import deployment_guard
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from app import paths, run_history as history
from lib.data_ANS.experience_release import _canonical_hash


class BootEvidence(TestCase):
    def test_alias_creation_fails_without_stranding_legacy_hardlink(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        version = root / "release"
        version.mkdir()
        prior = version / "server.log"
        prior.write_bytes(b"prior")
        self.enterContext(patch.object(paths, "PROJECT_ROOT", version))
        with patch.object(os, "replace", side_effect=OSError("interrupted")):
            handler = history._Segment(root / "new.log")
            handler.close()
        backup, = version.glob("server.log.before-*")
        self.assertEqual(backup.read_bytes(), b"prior")
        self.assertEqual(backup.stat().st_nlink, 1)
        self.assertFalse(prior.exists())
        deployment_guard.check_node(prior, directory=False, optional=True)

    def test_interrupted_midnight_rotation_preserves_history_and_allows_recheck(self):
        parent = Path(self.enterContext(TemporaryDirectory())).resolve()
        shared, version = parent / "shared", parent / "release"
        version.mkdir()
        (version / "release-info.json").write_text('{"version":"1","commit":"abc"}')
        for name, value in {"DATA_ROOT": shared, "CONFIG_ROOT": shared / "config", "PROJECT_ROOT": version}.items():
            self.enterContext(patch.object(paths, name, value))
        self.enterContext(patch.object(history, "_run", None))
        handler = history.log_handler()
        self.addCleanup(handler.close)
        alias = version / "server.log"
        boot = history._run_dir()
        handler.stream.write("before-midnight")
        handler.flush()
        self.assertTrue(alias.samefile(boot / "server.log"))

        def interrupted(source, dest):
            os.rename(source, dest)
            raise InterruptedError("after rename")

        handler.rotator = interrupted
        with self.assertRaises(InterruptedError):
            handler.doRollover()
        archived, = boot.glob("server.log.????-??-??")
        self.assertEqual(archived.read_text(), "before-midnight")
        self.assertEqual(archived.stat().st_nlink, 1)
        self.assertFalse(alias.exists())
        deployment_guard.check(version)
        self.addCleanup(history.log_handler().close)
        deployment_guard.check(version)
        self.assertTrue(alias.samefile(history._run_dir() / "server.log"))
        self.assertEqual(archived.read_text(), "before-midnight")

    def test_per_boot_log_and_experience_revisions(self):
        shared = Path(self.enterContext(TemporaryDirectory()))
        version = shared / "release"
        version.mkdir()
        (version / "release-info.json").write_text('{"version":"1","commit":"abc"}')
        (version / "server.log").write_text("prior")
        for name, value in {"DATA_ROOT": shared, "CONFIG_ROOT": shared/"config", "PROJECT_ROOT": version}.items():
            self.enterContext(patch.object(paths, name, value))
        self.enterContext(patch.object(history, "_run", None))
        self.enterContext(patch.object(history, "_experience", None))
        pool = shared / "experience_pool"
        pool.mkdir()
        table = pool / "online_experience.json"
        manifest = shared / "experience_versions/active_manifest.json"
        manifest.parent.mkdir()
        self.enterContext(patch.dict(os.environ, AITC_FLOW_ALLOCATOR_SHADOW_TABLE=str(table),
                                     AITC_EXPERIENCE_MANIFEST=str(manifest)))
        table.write_text("{}")
        manifest.write_text(json.dumps({"active_sha256": _canonical_hash({})}))
        handler = history.log_handler()
        self.addCleanup(handler.close)
        history.record()
        self.assertTrue((version / "server.log").samefile(history._run_dir() / "server.log"))
        self.assertEqual(next(version.glob("server.log.before-*")).read_text(), "prior")
        first = history.experience_id()
        self.assertTrue(first)
        table.write_text('{"1": {}}')
        manifest.write_text(json.dumps({"active_sha256": _canonical_hash({"1": {}})}))
        history.published(table, manifest)
        self.assertTrue(history.experience_id())
        self.assertNotEqual(first, history.experience_id())
        history.record(stopped=True)
        meta = json.loads((history._run_dir() / "run.json").read_bytes())
        self.assertEqual(first, meta["experience_id"])
        self.assertGreater(meta["stopped_ns"], meta["started_ns"])
        self.assertEqual(len((shared / "experience_history/events.jsonl").read_text().splitlines()), 2)
