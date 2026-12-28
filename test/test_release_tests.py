"""在一次性小仓库中检验编译门禁。不依赖可选的发布工具 pytest。"""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from deployment import release_tests
from tools import release


class ReleaseCopyTests(TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.source = tmp / "source"
        self.target = tmp / "delivery"
        self.target.mkdir()
        (self.target / ".env").write_text("EXAMPLE=isolated")
        (self.target / "module.so").write_bytes(b"synthetic")
        for rel in (*release_tests.AUDIT_FILES, "tools/phase5_probe.py"):
            path = self.source / rel
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text("SENTINEL=123")
        (self.source / "test").mkdir()
        (self.source / "test/test_gate.py").write_text("""
import os
from pathlib import Path
from tools.phase5_probe import SENTINEL

def test_snapshot():
    assert SENTINEL == 123 and not Path('.env').exists()
    assert not Path('Lambdas.py').exists()
    assert Path('module.so').read_bytes() == b'synthetic'
    assert (Path(os.environ['AITC_RELEASE_AUDIT_ROOT'])/'Lambdas.py').read_text() == 'SENTINEL=123'
    Path('scratch.log').touch()
""")
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.email=probe@example.invalid", "-c", "user.name=probe", "commit", "-qm", "fixture")
        self.sha = self.git("rev-parse", "HEAD")
        (self.target / "release-info.json").write_text(json.dumps(dict(commit=self.sha)))

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.source, text=True,
                                       env=dict(PATH=os.defpath, HOME=str(self.source.parent),
                                                GIT_CONFIG_NOSYSTEM="1")).strip()

    def test_committed_material_only_and_compiled_payload_unchanged(self):
        before = {p.name: p.read_bytes() for p in self.target.iterdir()}
        (self.source / "tools/phase5_probe.py").write_text("raise ImportError")
        (self.source / "test/test_gate.py").unlink()
        with release_tests.isolated_copy(self.target, self.source, ("test",)) as (copy, audit, info):
            env = release._test_environment(copy)
            env.update(AITC_RELEASE_AUDIT_ROOT=str(audit), AITC_RELEASE_TEST_SHA=info["commit"])
            cmd = "import runpy; runpy.run_path('test/test_gate.py')['test_snapshot']()"
            subprocess.run([sys.executable, "-B", "-s", "-c", cmd], cwd=copy, env=env, check=True, timeout=10)
            self.assertEqual(info["commit"], self.sha)
            self.assertEqual(info["verified_files"], 2)
            self.assertTrue((copy / "scratch.log").is_file())
        self.assertFalse(copy.exists())
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.target.iterdir()})

    def test_untrusted_audit_or_delivery_mix_is_rejected(self):
        with release_tests.isolated_copy(self.target, self.source, ("test",)) as (copy, audit, info):
            with patch.dict(os.environ, AITC_RELEASE_AUDIT_ROOT=str(audit), AITC_RELEASE_TEST_SHA=info["commit"]):
                self.assertEqual(release_tests.verified_audit_root(copy), audit)
                with patch.object(sys, "path", [*sys.path, str(audit)]):
                    with self.assertRaisesRegex(release.ReleaseError, "不可信"):
                        release_tests.verified_audit_root(copy)
                with patch.dict(os.environ, AITC_RELEASE_TEST_SHA="0"*40):
                    with self.assertRaisesRegex(release.ReleaseError, "不可信"):
                        release_tests.verified_audit_root(copy)
                file = audit / "Lambdas.py"
                file.chmod(0o600)
                file.write_text("changed")
                with self.assertRaisesRegex(release.ReleaseError, "不符"):
                    release_tests.verified_audit_root(copy)
        self.assertFalse(copy.exists())
        (self.target / "test").mkdir()
        with self.assertRaisesRegex(release.ReleaseError, "混入"):
            with release_tests.isolated_copy(self.target, self.source, ("test",)):
                self.fail("已有测试材料的成品不能进入回归")
        self.assertTrue((self.target / "test").is_dir())

    def test_failure_stops_delivery_and_preserves_original(self):
        failure = subprocess.CompletedProcess([], 1, "fixture failure")
        with patch.object(release, "_run_pytest", return_value=failure) as run:
            with self.assertRaisesRegex(release.ReleaseError, "未通过"):
                release.run_test_gate(self.target, repository=self.source)
            self.assertFalse(run.call_args.args[0].exists())
        self.assertEqual((self.target / "module.so").read_bytes(), b"synthetic")
        self.assertFalse((self.target / "test").exists())
        with self.assertRaisesRegex(release.ReleaseError, "副本已变化"):
            with release_tests.isolated_copy(self.target, self.source, ("test",)) as (copy, _, _):
                (copy / "module.so").write_bytes(b"bad")
        self.assertFalse(copy.exists())
        with self.assertRaisesRegex(release.ReleaseError, "交付树发生变化"):
            with release_tests.isolated_copy(self.target, self.source, ("test",)):
                (self.target / "new-file").touch()
        self.assertTrue((self.target / "new-file").exists())

    def test_audit_is_outside_pytest_package_parent_and_cannot_be_imported(self):
        (self.target / "__init__.py").touch()
        with release_tests.isolated_copy(self.target, self.source, ("test",)) as (copy, audit, info):
            with patch.dict(os.environ, AITC_RELEASE_AUDIT_ROOT=str(audit), AITC_RELEASE_TEST_SHA=info["commit"]):
                # 模拟 pytest 收集包后增加的导入根。源码必须在其外，不能放宽旧保护。
                with patch.object(sys, "path", [str(copy.parent), str(copy), *sys.path]):
                    self.assertFalse(audit.is_relative_to(copy.parent))
                    self.assertEqual(release_tests.verified_audit_root(copy), audit)
                with patch.object(sys, "path", [str(audit.parent), *sys.path]):
                    with self.assertRaisesRegex(release.ReleaseError, "不可信"):
                        release_tests.verified_audit_root(copy)
                wrong = copy.parent / "audit"
                audit.rename(wrong)
                with patch.dict(os.environ, AITC_RELEASE_AUDIT_ROOT=str(wrong)):
                    with self.assertRaisesRegex(release.ReleaseError, "不可信"):
                        release_tests.verified_audit_root(copy)
