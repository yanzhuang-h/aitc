"""仿两版 release.make_zip 封装合成数据，不接触真实发布文件、不安装依赖。"""
from dataclasses import asdict
from io import BytesIO
import json
import os
from pathlib import Path
import stat
import tempfile
from unittest import TestCase
from unittest.mock import patch
import warnings
import zipfile

from deployment.root_move import import_kit as kit, materials as m


_PINS = """mcp==2.3.0
APScheduler>=3.10,<4
chinesecalendar>=1.9
numpy>=1.26,<3
pydantic>=2.10,<3
pydantic-settings>=2.10,<3
langgraph==1.0.5
langgraph-prebuilt==1.0.5
langchain==1.2.0
langfuse==3.10.7
jsonschema>=4.18,<5
"""


def _wheel(name, version, extra=""):
    source = BytesIO()
    with zipfile.ZipFile(source, "w") as wheel:
        wheel.writestr(f"{name}-{version}.dist-info/METADATA",
                       f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n{extra}\n")
    return source.getvalue()


def _files(name):
    scripts = ("deploy.sh", "backfill.sh", "export_experience.sh", "start.sh", "update_env.sh",
               "backfill_experience.py", "experience_review.py")
    if name == m.NEXT:
        scripts += ("config_upgrade.py", "deployment_guard.py", "export_daily.sh", "daily_export.py",
                    "daily_sources.py", "daily_logs.py")
    items = {f"tools/{tool}": b"exit 75\n" for tool in scripts}
    items.update({"Server_AITC.py": b"raise SystemExit(76)\n", ".env": b"# synthetic\n",
                  "offline_wheels/requirements.txt": _PINS.encode(),
                  "release-info.json": json.dumps({"version": name.removeprefix("AITC-V"),
                                                    "commit": m.COMMITS[name]}).encode()})
    for spec in _PINS.splitlines():
        dep, version = spec.replace(">=", "==").split("==")
        dep = dep.replace("-", "_")
        version = version.split(",")[0]
        items[f"offline_wheels/{dep}-{version}-py3-none-any.whl"] = _wheel(dep, version)
    return items


class KitImport(TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.site = m.Site(base / "source", base / "target", base / "kit", base / "python", 8088, 65432)
        self.site.python.touch(mode=0o700)
        self.helper = base / "helper"
        self.helper.mkdir(mode=0o700)
        (self.helper / "instance.json").write_text(json.dumps(asdict(self.site), default=str))
        self.approval = self.helper / "approval.json"
        self.inbox = base / "upload"
        self.inbox.mkdir()
        self.inbox.chmod(0o777)
        self.rows = {}
        for name in m.COMMITS:
            self.publish(name)

    def publish(self, name, files=None, extra=None):
        src = self.inbox / (name + ".zip")
        with zipfile.ZipFile(src, "w") as z:
            for relative, data in (files or _files(name)).items():
                info = zipfile.ZipInfo(name + "/" + relative)
                info.external_attr = (0o755 if relative.endswith(".sh") else 0o644) << 16
                z.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED)
            if extra is not None:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", UserWarning)
                    z.writestr(extra, b"extra", compress_type=zipfile.ZIP_DEFLATED)
        src.chmod(0o600)
        self.rows[name] = {"path": str(src), "sha256": m.digest(src)}
        self.approval.write_text(json.dumps(self.rows))

    def refused(self):
        with self.assertRaises((ValueError, OSError, zipfile.BadZipFile)):
            kit.prepare(self.helper)
        self.assertFalse(self.site.material.exists())
        self.assertFalse(self.site.target.exists())
        self.assertFalse(list(self.site.material.parent.glob(".import-*")))

    def test_approved_host_is_checked_before_import(self):
        path = self.helper / "instance.json"
        args = json.loads(path.read_bytes())
        path.write_text(json.dumps(dict(args, expected_host=os.uname().nodename + ".other")))
        with self.assertRaisesRegex(ValueError, "核准主机"):
            kit.prepare(self.helper)
        self.assertFalse(self.site.material.exists())
        path.write_text(json.dumps(dict(args, expected_host=os.uname().nodename)))
        self.assertEqual(m.Site.load(self.helper), self.site)
        path.write_text('{"expected_host":"other",' + path.read_text()[1:])
        with self.assertRaisesRegex(ValueError, "重复字段"):
            m.Site.load(self.helper)

    def test_group_writable_upload_names_file_and_preserves_original(self):
        src = Path(self.rows[m.OLD]["path"])
        src.chmod(0o664)
        initial = src.read_bytes()
        with self.assertRaisesRegex(ValueError, m.OLD + r"[.]zip.*0664.*chmod 0600"):
            kit.prepare(self.helper)
        self.assertEqual(src.stat().st_mode & 0o777, 0o664)
        self.assertEqual(src.read_bytes(), initial)
        self.assertFalse(self.site.material.exists())
        src.chmod(0o600)
        self.assertEqual(kit.prepare(self.helper), self.site.material)

    def test_staged_only_no_execution_no_overwrite(self):
        with patch.object(m.subprocess, "run", side_effect=AssertionError("禁止执行上传内容")):
            root = kit.prepare(self.helper)
        self.assertSetEqual({p.name for p in root.iterdir()}, {*m.COMMITS, "manifest.json"})
        self.assertEqual(root.stat().st_mode & 0o777, 0o700)
        expected = m.verify(self.site)
        for name, row in self.rows.items():
            self.assertEqual(set(expected[name]), set(_files(name)))
            self.assertEqual(m.digest(Path(row["path"])), row["sha256"])
            self.assertEqual((root / name / ".env").stat().st_mode & 0o077, 0)
        with self.assertRaisesRegex(ValueError, "禁止覆盖"):
            kit.prepare(self.helper)
        self.assertEqual(expected, m.verify(self.site))
        self.assertFalse(self.site.target.exists())

    def test_check_both_copies_before_parsing_either(self):
        src = Path(self.rows[m.NEXT]["path"])
        src.write_bytes(b"substitution")
        src.with_suffix(".zip.sha256").write_text(m.digest(src))
        with patch.object(kit, "_extract", side_effect=AssertionError("摘要核验前禁止解包")):
            self.refused()
        self.assertEqual(src.read_bytes(), b"substitution")

    def test_reject_replaced_approval_and_relative_inbox(self):
        self.approval.chmod(0o666)
        self.refused()
        self.approval.chmod(0o600)
        self.rows[m.OLD]["path"] = "../upload/package.zip"
        self.approval.write_text(json.dumps(self.rows))
        self.refused()

    def test_reject_linked_upload_and_fifo(self):
        src = Path(self.rows[m.OLD]["path"])
        ref = self.inbox / "ref"
        src.rename(ref)
        src.symlink_to(ref)
        self.refused()
        src.unlink()
        os.link(ref, src)
        self.refused()
        src.unlink()
        os.mkfifo(src)
        self.refused()
        src.unlink()
        ref.rename(src)
        original = self.inbox.with_name("moved")
        self.inbox.rename(original)
        self.inbox.symlink_to(original, target_is_directory=True)
        self.refused()

    def test_reject_unsafe_zip_even_with_matching_digest(self):
        for relative in (m.OLD + "/../payload", m.OLD + "//ambiguous", "/escape",
                         m.OLD + "/tools/start.sh", "other/top", m.OLD + "/..\\evil"):
            info = zipfile.ZipInfo(relative)
            info.external_attr = 0o644 << 16
            self.publish(m.OLD, extra=info)
            self.refused()
        for bits in (stat.S_IFLNK, stat.S_IFIFO, stat.S_IFDIR, stat.S_IFCHR):
            info = zipfile.ZipInfo(m.OLD + "/special")
            info.external_attr = (bits | 0o644) << 16
            self.publish(m.OLD, extra=info)
            self.refused()

    def test_reject_wrong_version_and_missing_tools_or_offline_dependencies(self):
        files = _files(m.NEXT)
        files["release-info.json"] = _files(m.OLD)["release-info.json"]
        self.publish(m.NEXT, files)
        self.refused()
        for key in ("tools/daily_export.py", "offline_wheels/mcp-2.3.0-py3-none-any.whl"):
            files = _files(m.NEXT)
            del files[key]
            self.publish(m.NEXT, files)
            self.refused()
        files = _files(m.NEXT)
        files["offline_wheels/requirements.txt"] += b"--index-url file:///tmp\n"
        self.publish(m.NEXT, files)
        self.refused()
        files = _files(m.NEXT)
        files["offline_wheels/mcp-2.3.0-py3-none-any.whl"] = _wheel("mcp", "2.3.0", "Requires-Dist: bad @ file:///tmp")
        self.publish(m.NEXT, files)
        self.refused()

    def use_repaired_profile(self, target=m.FIX):
        # 只模拟构件字节，不执行上传脚本或导入这些占位扩展。真实编译另由映射 root 专项核验。
        from dataclasses import replace
        self.site = replace(self.site, upgrade=target)
        (self.helper / "instance.json").write_text(json.dumps(asdict(self.site), default=str))
        files = _files(m.NEXT)
        files["release-info.json"] = json.dumps(
            {"version": target.removeprefix("AITC-V"), "commit": m.FIX_COMMIT}).encode()
        files["app/run_history.cpython-311-x86_64-linux-gnu.so"] = b"isolated-binary-placeholder"
        import hashlib
        self.enterContext(patch.object(m, "_FIX_FILES",
                                       {k: hashlib.sha256(files[k]).hexdigest() for k in m._FIX_FILES}))
        self.rows.pop(m.NEXT)
        return files

    def test_fix_only_uses_the_two_approved_inputs(self):
        files = self.use_repaired_profile()
        self.refused()  # 历史清单不能授权修复目标
        self.publish(m.FIX, files)
        root = kit.prepare(self.helper)
        self.assertEqual(set(m.verify(self.site)), {m.OLD, m.FIX})
        self.assertFalse((root / m.NEXT).exists())
        (root / m.FIX / "tools/deploy.sh").write_bytes(b"changed")
        with self.assertRaises(ValueError):
            m.verify(self.site)

    def test_relabelled_release_or_missing_fix_is_rejected(self):
        from dataclasses import replace
        files = self.use_repaired_profile()
        with self.assertRaises(ValueError):
            replace(self.site, upgrade=m.FIX + ".other")
        broken = dict(files)
        broken.pop("app/run_history.cpython-311-x86_64-linux-gnu.so")
        self.publish(m.FIX, broken)
        self.refused()
        self.publish(m.FIX, dict(files, **{"app/run_history.py": b"pass\n"}))
        self.refused()
        self.publish(m.FIX, dict(files, **{"tools/experience_review.py": b"pass\n"}))
        self.refused()
        self.publish(m.FIX, dict(files, **{"release-info.json": _files(m.NEXT)["release-info.json"]}))
        self.refused()
        self.publish(m.FIX, dict(files, **{"release-info.json": json.dumps(
            {"version": m.FIX.removeprefix("AITC-V"), "commit": m.COMMITS[m.NEXT]}).encode()}))
        self.refused()
        self.publish(m.FIX, files)
        self.rows[m.FIX]["sha256"] = "0" * 64
        self.approval.write_text(json.dumps(self.rows))
        self.refused()

    def test_fix_process_requires_exact_configuration_root(self):
        from deployment.root_move import check
        proc = self.helper / "proc"
        proc.mkdir()
        version = self.site.target / m.FIX
        env = {"AITC_DATA_ROOT": "../shared", "AITC_EXPERIENCE_VERSIONS_DIR": "../shared/experience_versions"}
        observed = proc / "environ"
        observed.write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "运行配置根"):
            check._runtime(proc, version, env, (8088, 65432))
        observed.write_bytes(b"AITC_CONFIG_ROOT=../someone/config\0")
        with self.assertRaisesRegex(ValueError, "运行配置根"):
            check._runtime(proc, version, env, (8088, 65432))
        observed.write_bytes(b"AITC_CONFIG_ROOT=../shared/config\0")
        self.assertEqual(check._runtime(proc, version, env, (8088, 65432)), str(self.site.target / "shared"))

    def test_real_release_pair_requires_both_pins(self):
        files = self.use_repaired_profile(m.RELEASE)
        self.publish(m.RELEASE, files)
        self.refused()  # 名称、来源与旁附摘要自洽，仍非独立核准的双原件。
        pins = {key: row["sha256"] for key, row in self.rows.items()}
        self.assertEqual(set(m.RELEASE_SHA256), set(pins))
        for key in pins:
            with patch.object(m, "RELEASE_SHA256", {**pins, key: "0" * 64}):
                self.refused()
        with patch.object(m, "RELEASE_SHA256", pins):
            kit.prepare(self.helper)
            self.assertEqual(set(m.verify(self.site)), {m.OLD, m.RELEASE})

    def test_original_pair_never_falls_back_to_synthetic(self):
        self.use_repaired_profile(m.RELEASE)
        args = m.COMMITS[m.OLD], m.RELEASE, m.FIX_COMMIT
        identity = self.site.rehearsal_identity(*args, m.RELEASE_SHA256[m.RELEASE])
        self.assertEqual(identity["profile"], "release_pair")
        self.assertEqual(identity["zip_sha256"], m.RELEASE_SHA256)
        self.assertIsNone(identity["build_sha256"])
        for digest in ("-", "f" * 64):
            with self.assertRaises(ValueError):
                self.site.rehearsal_identity(*args, digest)
        with self.assertRaises(ValueError):
            self.site.rehearsal_identity(m.COMMITS[m.OLD], m.FIX, m.FIX_COMMIT, m.RELEASE_SHA256[m.RELEASE])
