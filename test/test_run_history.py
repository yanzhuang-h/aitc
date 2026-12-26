import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from app import paths, run_history as history
from lib.data_ANS.experience_release import _canonical_hash


class BootEvidence(TestCase):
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
