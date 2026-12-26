"""只使用合成日包及临时副本。单个 tar.gz 可导入，不需要源实例和旁路文件。"""

from datetime import datetime, timedelta
import hashlib
import io
import json
from pathlib import Path
import shutil
import tarfile
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from datahub import daily_package
from test.test_daily_export import prepare
from tools import daily_export


class DailyPackageTests(TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.day = str(datetime.now(daily_export.ZONE).date() - timedelta(days=1))
        self.shared = prepare(self.parent, self.day)
        self.archive = self.parent / (self.day + ".tar.gz")
        self.dest = self.parent / "private"

    def package(self):
        data = daily_export.export(self.shared, self.day)
        shutil.copyfile(data["path"], self.archive)
        return data

    def load(self):
        self.package()
        root = daily_package.unpack(self.archive, self.dest)
        return root, daily_package.verify(root, self.day)

    def test_single_file_only_repeated_isolation_and_date_checks(self):
        self.package()
        self.shared.rename(self.parent / "source-offline")
        self.assertFalse(self.archive.with_name(self.archive.name + ".sha256").exists())
        root = daily_package.unpack(self.archive, self.dest)
        info = daily_package.verify(root, self.day)
        self.assertEqual(info["status"], "complete")
        self.assertEqual(info["day"], self.day)
        self.assertEqual(info["timeline"][0]["commit"], "a" * 40)
        source = (datetime.fromisoformat(self.day).date() - timedelta(days=1)).isoformat()
        self.assertIn("experience_pool/runs/" + source + ".json", info["files"])
        with self.assertRaises(ValueError):
            daily_package.verify(root, source)
        with self.assertRaises(ValueError):
            daily_package.unpack(self.archive, self.dest)
        other = daily_package.unpack(self.archive, self.parent / "another")
        self.assertEqual(info, daily_package.verify(other, self.day))
        self.assertEqual(list(self.dest.iterdir()), [root])

    def test_partial_can_have_null_references_without_host_fallback(self):
        run = self.shared / "server_logs/boot-1/run.json"
        info = json.loads(run.read_bytes())
        info["experience_id"] = None
        run.write_text(json.dumps(info))
        (self.shared / "experience_history/events.jsonl").write_text("")
        root, data = self.load()
        self.assertEqual(data["status"], "partial")
        self.assertIsNone(data["timeline"][0]["experience_id"])
        self.assertFalse((root / "experience_history").exists())

    def test_tamper_absence_and_unlisted_material(self):
        root, data = self.load()
        for name in ("SHA256SUMS", self.day + "_flow.txt",
                     "config_versions/" + data["timeline"][0]["config_id"] + "/files/lib/road_info.json"):
            item = root / name
            raw = item.read_bytes()
            try:
                item.write_bytes(raw + b"x")
                with self.assertRaises(ValueError):
                    daily_package.verify(root, self.day)
                item.unlink()
                with self.assertRaises(ValueError):
                    daily_package.verify(root, self.day)
            finally:
                item.write_bytes(raw)
        (root / ".env").write_text("test")
        with self.assertRaises(ValueError):
            daily_package.verify(root, self.day)

    def test_reference_mismatch_rejected_even_after_resealing_outer_manifest(self):
        root, data = self.load()
        for name, value in (("config_id", data["timeline"][0]["experience_id"]),
                            ("experience_id", data["timeline"][0]["config_id"]),
                            ("commit", "b" * 40), ("boot_id", "other"), ("at_ns", 0)):
            changed = dict(data, timeline=[dict(data["timeline"][0], **{name: value})])
            daily_export._write_manifest(root, changed)
            with self.assertRaises(ValueError):
                daily_package.verify(root, self.day)
        # 重新计算文件清单也不应让被替换的经验内容通过内部快照校验。
        name = "experience_history/" + data["timeline"][0]["experience_id"] + "/files/" + daily_package.TABLE
        raw = b'{"modified":{}}'
        (root / name).write_bytes(raw)
        data["files"][name].update(size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
        daily_export._write_manifest(root, data)
        with self.assertRaises(ValueError):
            daily_package.verify(root, self.day)

    def test_malicious_tar_rejected_before_extraction(self):
        for bad, kind in (("../escape.json", tarfile.REGTYPE), ("/abs.json", tarfile.REGTYPE),
                          ("C:/abs.json", tarfile.REGTYPE), ("link.json", tarfile.SYMTYPE),
                          ("hard.json", tarfile.LNKTYPE), ("pipe.json", tarfile.FIFOTYPE),
                          ("valid.json", tarfile.REGTYPE), ("hidden/.env", tarfile.REGTYPE)):
            with self.subTest(bad=bad, kind=kind):
                with tarfile.open(self.archive, "w:gz") as tar:
                    tar.addfile(tarfile.TarInfo("valid.json"), io.BytesIO())
                    member = tarfile.TarInfo(bad)
                    member.type = kind
                    if kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
                        member.linkname = "../escape.json"
                    tar.addfile(member, io.BytesIO())
                with self.assertRaises(ValueError):
                    daily_package.unpack(self.archive, self.dest)
                self.assertFalse(list(self.dest.iterdir()))
                self.assertFalse((self.parent / "escape.json").exists())

    def test_size_limit_truncation_and_symlink_target(self):
        self.package()
        with patch.object(daily_package, "MAX_BYTES", 100):
            with self.assertRaises(ValueError):
                daily_package.unpack(self.archive, self.dest)
        self.assertFalse(list(self.dest.iterdir()))
        target = self.parent / "linked"
        target.symlink_to(self.dest, target_is_directory=True)
        with self.assertRaises(ValueError):
            daily_package.unpack(self.archive, target)
        self.archive.write_bytes(self.archive.read_bytes()[:-6])
        with self.assertRaises(ValueError):
            daily_package.unpack(self.archive, self.dest)
        self.assertFalse(list(self.dest.iterdir()))
