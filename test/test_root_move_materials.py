"""验证一次性移交的清洁材料与目标，不执行夹具里的脚本。"""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch

from deployment.root_move import materials as m, runtime_audit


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

    def test_independent_runtime_pin_distinguishes_caches_from_modified_original(self):
        root = self.site.target
        stdlib = root / "runtime/python/lib/python3.11"
        stdlib.mkdir(parents=True)
        (root / "helper").mkdir()
        source = stdlib / "abc.py"
        source.write_bytes(b"verified-source")
        entries = sorted([str(p.relative_to(root)), p.stat().st_mode, "-" if p.is_dir() else m.digest(p)]
                         for p in root.rglob("*"))
        pin = hashlib.sha256(json.dumps(entries).encode()).hexdigest()
        self.assertEqual(runtime_audit.audit(root, pin)["state"], "clean")
        cache = stdlib / "__pycache__/abc.cpython-311.pyc"
        cache.parent.mkdir(mode=0o700)
        cache.touch(mode=0o600)
        cache.write_bytes(b"never load me")
        self.assertEqual(runtime_audit.audit(root, pin),
                         dict(state="cache_only", cache_entries=2, may_stop=False))
        with self.assertRaisesRegex(ValueError, "混有"):
            m.inventory(root)
        source.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "原件变化"):
            runtime_audit.audit(root, pin)
        self.assertEqual(cache.read_bytes(), b"never load me")
        cache.chmod(0o664)
        with self.assertRaisesRegex(ValueError, "权限"):
            runtime_audit.audit(root, pin)

    def test_rehearsal_requires_explicit_candidate_and_exact_pair(self):
        helper = self.kit.parent / "helper"
        helper.mkdir()
        args = vars(self.site).copy()
        args.pop("upgrade")
        path = helper / "instance.json"
        path.write_text(json.dumps(args, default=str))
        historical = m.Site.load(helper)
        old, new = m.COMMITS[m.OLD], m.COMMITS[m.NEXT]
        record = historical.rehearsal_identity(old, m.NEXT, new, "-")
        self.assertEqual(record, dict(profile="historical_control", source="git_archive",
                                      legacy_commit=old, target=m.NEXT, business_commit=new, build_sha256=None))
        sha = "a" * 64
        with self.assertRaisesRegex(ValueError, "配对"):
            historical.rehearsal_identity(old, m.FIX, m.FIX_COMMIT, sha)
        with self.assertRaisesRegex(ValueError, "历史对照"):
            historical.rehearsal_identity(old, m.NEXT, new, sha)
        path.write_text(json.dumps(dict(args, upgrade=m.FIX), default=str))
        candidate = m.Site.load(helper)
        self.assertEqual(candidate.rehearsal_identity(old, m.FIX, m.FIX_COMMIT, sha),
                         dict(profile="compiled_candidate", source="build.tar", legacy_commit=old,
                              target=m.FIX, business_commit=m.FIX_COMMIT, build_sha256=sha))
        with self.assertRaisesRegex(ValueError, "摘要"):
            candidate.rehearsal_identity(old, m.FIX, m.FIX_COMMIT, "-")
        with self.assertRaisesRegex(ValueError, "配对"):
            candidate.rehearsal_identity(old, m.FIX, new, sha)
        with self.assertRaisesRegex(ValueError, "配对"):
            candidate.rehearsal_identity(new, m.FIX, m.FIX_COMMIT, sha)
        with self.assertRaisesRegex(ValueError, "清单"):
            m.verify(candidate)
        path.write_text(json.dumps(dict(args, upgrade="future"), default=str))
        with self.assertRaisesRegex(ValueError, "未核准"):
            m.Site.load(helper)
        self.assertFalse(self.site.target.exists())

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
