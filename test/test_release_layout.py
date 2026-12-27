"""仅核对旧发布入口与新清单，所有检查限定在临时导出目录。"""
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

from deployment import release_layout
from tools import release


class ReleaseLayoutTests(TestCase):
    def test_public_api_and_target_root(self):
        for name in ("PROTECT_DIRS", "PROTECT_ROOT_MODULES", "ENTRY_WRAPPERS", "WRAPPER_TEMPLATE",
                     "RUNTIME_MARKDOWN", "CRITICAL_IMPORTS", "ReleaseError", "collect_modules",
                     "sanitize_module_name", "_check_compile_plan", "_check_extensions"):
            self.assertIs(getattr(release, name), getattr(release_layout, name))
        with TemporaryDirectory() as tmp:
            target = Path(tmp).resolve()
            (target / "runtime").mkdir()
            (target / "runtime/replay.py").touch()
            self.assertEqual(release.collect_modules(target), ([("runtime._replay", "runtime/replay.py")], []))
            self.assertNotEqual(release.REPO, target)

    def test_isolated_export_from_foreign_cwd(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "candidate"
            for rel in ("tools/release.py", "deployment/__init__.py", "deployment/release_layout.py"):
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(release.REPO / rel, root / rel)
            release.prune(root)
            entry = root / "tools/release.py"

            def run(*args):
                return subprocess.run([sys.executable, "-B", *args], cwd=tmp, timeout=10,
                                      env=dict(PATH=os.defpath, PYTHONPATH=str(release.REPO)),
                                      text=True, capture_output=True)

            # 独立导入无反向依赖。直接文件入口只解析帮助参数，不执行发布预检。
            check = run("-I", "-c", """
import sys
from pathlib import Path
root = Path(sys.argv[1])
sys.path.insert(0, str(root))
from deployment import release_layout
assert not {'tools.release','agents','agent','runtime','core','control','datahub'} & sys.modules.keys()
from tools import release
assert release.REPO == root and release.collect_modules is release_layout.collect_modules
""", str(root))
            self.assertEqual(check.returncode, 0, check.stderr)
            help_result = run("-I", entry, "--help")
            self.assertEqual(help_result.returncode, 0, help_result.stderr)
            self.assertIn("--wheels-dir", help_result.stdout)
            # 人为只剩单文件入口，即便 PYTHONPATH 指向有清单的原仓也必须失败。
            (root / "deployment/__init__.py").unlink()
            missing = run(entry, "--help")
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn("缺少本版本 deployment", missing.stderr)
            self.assertFalse((root.parent / "releases").exists())
