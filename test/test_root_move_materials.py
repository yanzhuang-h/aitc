"""验证一次性移交的清洁材料与目标，不执行夹具里的脚本。"""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch

from deployment.root_move import materials as m


class MaterialTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.site = m.Site(root / "legacy", root / "target", root / "kit", root / "python", 8088, 65432)
        self.site.python.touch(mode=0o700)
        self.kit = self.site.material
        self.files = {}
        for name, commit in m.COMMITS.items():
            tree = self.kit / name
            for item in ("Server_AITC.py", "tools/deploy.sh", "tools/start.sh", "tools/update_env.sh",
                         "tools/experience_review.py", "tools/deployment_guard.py", "tools/config_upgrade.py",
                         "tools/export_daily.sh", ".env", "offline_wheels/requirements.txt", "offline_wheels/test.whl"):
                (tree / item).parent.mkdir(parents=True, exist_ok=True)
                (tree / item).touch()
            (tree / "release-info.json").write_text(json.dumps({
                "commit": commit, "version": name.removeprefix("AITC-V"),
            }))
            self.files[name] = m.inventory(tree)
        self.manifest = self.kit / "manifest.json"
        self.manifest.write_text(json.dumps(self.files))

    def test_preflight_is_read_only_and_rejects_unverified_input(self):
        self.assertEqual(m.verify(self.site), self.files)
        entry = self.kit / m.OLD / "tools/start.sh"
        entry.write_text("replaced")
        with self.assertRaisesRegex(ValueError, "清单"):
            m.verify(self.site)
        entry.write_bytes(b"")
        entry.chmod(0o777)
        with self.assertRaisesRegex(ValueError, "权限"):
            m.verify(self.site)
        self.assertFalse(self.site.target.exists())

    def test_unsafe_parent_even_when_inner_directory_is_private(self):
        self.kit.chmod(0o777)
        with self.assertRaisesRegex(ValueError, "权限"):
            m.verify(self.site)
        self.kit.chmod(0o700)
        entry = self.kit / m.NEXT / ".env"
        entry.unlink()
        entry.symlink_to(self.kit / m.OLD / ".env")
        with self.assertRaises(ValueError):
            m.verify(self.site)
        with self.assertRaises(ValueError):
            replace(self.site, target=self.kit / "inner")
        with self.assertRaises(ValueError):
            replace(self.site, http=self.site.tcp)
        self.assertFalse(self.site.target.exists())

    def test_space_mount_and_acl_rejections(self):
        with patch.object(m.os, "listxattr", return_value=["system.posix_acl_default"]):
            with self.assertRaisesRegex(ValueError, "ACL"):
                m.capacity(self.site, 1)
        with patch.object(m.os, "statvfs") as fs:
            fs.return_value.f_flag = m.os.ST_NOEXEC
            with self.assertRaisesRegex(ValueError, "挂载"):
                m.capacity(self.site, 1)
        with patch.object(m.shutil, "disk_usage") as usage:
            usage.return_value.free = 9
            with self.assertRaisesRegex(ValueError, "空间"):
                m.capacity(self.site, 10)
        self.assertFalse(self.site.target.exists())

    def test_mismatched_commit_or_environment_binding_blocks(self):
        tree = self.kit / m.OLD
        (tree / "release-info.json").write_text(json.dumps({"version": "3.0.1221.0", "commit": "0"*40}))
        self.files[m.OLD] = m.inventory(tree)
        self.manifest.write_text(json.dumps(self.files))
        with self.assertRaisesRegex(ValueError, "版本"):
            m.verify(self.site)
        marker = tree / ".venv/.aitc-release"
        marker.parent.mkdir()
        marker.write_text(str(self.site.source))
        with self.assertRaisesRegex(ValueError, "绑定"):
            m.binding(tree, self.site.python)
