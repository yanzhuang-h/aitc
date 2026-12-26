from datetime import datetime, timedelta
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tools import config_upgrade, daily_export
from test.test_daily_sources import seed_sources
from test.test_daily_logs import seed_logs


def prepare(parent, day):
    shared = parent / "shared"
    seed_sources(shared, day)
    seed_logs(shared, day)
    release = parent / "demo"
    (release / "tools").mkdir(parents=True)
    for name in ("export_daily.sh", "daily_export.py", "daily_sources.py", "daily_logs.py"):
        shutil.copyfile(daily_export.ROOT / "tools" / name, release / "tools" / name)
    (release / "app").mkdir()
    (release / "infra").mkdir()
    shutil.copyfile(daily_export.ROOT / "infra/send_evidence.py", release / "infra/send_evidence.py")
    for name in ("__init__.py", "config_store.py"):
        shutil.copyfile(daily_export.ROOT / "app" / name, release / "app" / name)
    (release / ".venv/bin").mkdir(parents=True)
    (release / ".venv/bin/python").symlink_to(sys.executable)
    (shared / ".aitc-upgrade").mkdir()
    (shared / ".aitc-upgrade/active.json").write_text('{"directory":"demo"}')
    (shared / "export_daily.sh").write_bytes(config_upgrade._LAUNCHER)
    return shared


class DailyExport(TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(TemporaryDirectory()))
        self.day = str(datetime.now(daily_export.ZONE).date() - timedelta(days=1))
        self.shared = prepare(self.parent, self.day)

    def run_export(self, *args, code=0):
        proc = subprocess.run(["bash", str(self.shared / "export_daily.sh"), *args],
                              cwd=self.parent, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
        return json.loads(proc.stdout.splitlines()[0])

    def test_one_command_retry_and_pending(self):
        self.assertFalse(self.run_export("--check")["deliverable"])
        self.assertFalse((self.shared/"daily_exports").exists())
        day = self.run_export()
        self.assertTrue(day["deliverable"])
        self.assertEqual(day["day"], self.day)
        with tarfile.open(day["path"]) as archive:
            self.assertIn("manifest.json", archive.getnames())
            self.assertIn("SHA256SUMS", archive.getnames())
        again = self.run_export("--date", self.day)
        self.assertTrue(again["reused"])
        self.assertEqual(day["sha256"], again["sha256"])
        source = str(datetime.fromisoformat(self.day).date() - timedelta(days=1))
        (self.shared / "experience_pool/runs" / (source + ".json")).unlink()
        partial = self.run_export("--date", self.day, "--check", code=2)
        self.assertFalse(partial["deliverable"])
        with self.assertRaisesRegex(ValueError, "完整包已保留"):
            daily_export.export(self.shared, self.day)
        self.assertEqual(daily_export._hash(Path(day["path"])), day["sha256"])

    def test_full_disk_and_interruption_do_not_replace(self):
        original = daily_export.export(self.shared)
        directory = self.shared / "daily_exports"
        with patch.object(daily_export, "_write_manifest", side_effect=OSError(28, "disk full")):
            with self.assertRaises(OSError):
                daily_export.export(self.shared)
        with patch.object(daily_export, "_publish", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                daily_export.export(self.shared)
        self.assertEqual(list(directory.glob(".partial-*")), [])
        self.assertEqual(daily_export._hash(Path(original["path"])), original["sha256"])

    def test_no_raw_credentials_in_delivery_or_exception(self):
        item = self.shared / "experience_pool/online_experience_samples.json"
        item.write_text('{"password":"hidden-example"}')
        with self.assertRaises(ValueError) as raised:
            daily_export.export(self.shared)
        self.assertNotIn("hidden-example", str(raised.exception))
        self.assertFalse(list(self.shared.rglob("*.tar.gz")))
