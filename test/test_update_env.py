"""用临时版本目录和最小 wheel 跑真实的 venv、pip 安装及导入检查。"""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from zipfile import ZipFile


SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "update_env.sh"


class UpdateEnvTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="aitc env ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "tools").mkdir()
        self.script = shutil.copy(SCRIPT, self.root / "tools")
        self.venv = self.root / ".venv"
        self.wheels = self.root / "offline_wheels"
        self.wheels.mkdir()
        self.requirements = self.wheels / "requirements.txt"
        self.requirements.write_text("fixture==1\n", encoding="utf-8")
        self.write_wheel()

    def write_wheel(self, extra_metadata=""):
        with ZipFile(self.wheels / "fixture-1-py3-none-any.whl", "w") as wheel:
            for name in ["apscheduler", "chinese_calendar", "numpy", "pydantic"]:
                wheel.writestr(name + ".py", "")
            wheel.writestr("mcp/server/mcpserver.py", "class MCPServer: pass\n")
            wheel.writestr("fixture-1.dist-info/METADATA",
                           "Metadata-Version: 2.1\nName: fixture\nVersion: 1\n" + extra_metadata)
            wheel.writestr("fixture-1.dist-info/WHEEL", "Wheel-Version: 1.0\nTag: py3-none-any\n")
            wheel.writestr("fixture-1.dist-info/RECORD", "")

    def run_script(self, *args, ok=True, **env):
        result = subprocess.run(
            ["bash", self.script, *args], cwd=self.root.parent, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60,
            env={**os.environ, "AITC_PYTHON": sys.executable, **env},
        )
        self.assertEqual(result.returncode == 0, ok, result.stdout)
        self.assertNotIn("pkill", result.stdout)
        self.assertNotIn("nohup", result.stdout)
        if not ok:
            self.assertNotIn("已验证", result.stdout)
        return result.stdout

    def test_isolated_install_retry_and_failures(self):
        outside = self.root / "outside"
        config = self.root / "pip.conf"
        config.write_text(f"[install]\ntarget={outside}\n", encoding="utf-8")
        self.run_script("--isolated", PIP_TARGET=str(outside), PIP_USER="yes",
                        PIP_CONFIG_FILE=str(config), PYTHONHOME=str(outside))
        self.assertFalse(outside.exists())
        marker = self.venv / ".aitc-release"
        self.assertEqual(marker.read_text().strip(), str(self.root.resolve()))
        site = self.venv / "lib/python3.11/site-packages"
        self.assertTrue((site / "numpy.py").is_file())
        self.run_script("--isolated")

        self.requirements.write_text("missing-fixture-package==1\n")
        self.assertIn("missing-fixture-package", self.run_script("--isolated", ok=False))
        self.assertFalse(marker.exists())
        self.requirements.write_text("fixture==1\n")
        self.run_script("--isolated")
        self.assertTrue(marker.is_file())

        broken = site / "broken-1.dist-info"
        broken.mkdir()
        (broken / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: broken\nVersion: 1\nRequires-Dist: missing-fixture-package\n"
        )
        self.assertIn("broken 1", self.run_script("--isolated", ok=False))
        shutil.rmtree(broken)
        (site / "numpy.py").unlink()
        self.assertIn("ModuleNotFoundError", self.run_script("--isolated", ok=False))
        self.assertFalse(marker.exists())

    def test_rejects_direct_references_before_creating_venv(self):
        self.requirements.write_text("fixture @ https://example.invalid/fixture.whl\n")
        self.assertIn("第 1 行", self.run_script("--isolated", ok=False))
        self.requirements.write_text("fixture==1\n")
        self.write_wheel("Requires-Dist: other @ https://example.invalid/other.whl\n")
        self.assertIn("直接引用", self.run_script("--isolated", ok=False))
        self.assertFalse(self.venv.exists())

    def test_rejects_unknown_mode_and_foreign_environment(self):
        self.run_script("--unknown", ok=False)
        self.run_script("--isolated", ok=False, AITC_PYTHON="/bin/false")
        self.assertFalse(self.venv.exists())
        old = self.root / "old"
        old.mkdir()
        self.venv.symlink_to(old, target_is_directory=True)
        self.assertIn("保留原环境", self.run_script("--isolated", ok=False))
        self.assertEqual(list(old.iterdir()), [])
        self.venv.unlink()
        self.venv.mkdir()
        self.assertIn("保留原环境", self.run_script("--isolated", ok=False))
        self.assertEqual(list(self.venv.iterdir()), [])

    def test_legacy_entry_uses_selected_interpreter(self):
        python = self.root / "python"
        python.write_text('#!/bin/sh\necho "$@"\n')
        python.chmod(0o755)
        output = self.run_script(AITC_PYTHON=str(python))
        self.assertIn("-m pip install --no-index", output)
        self.assertIn("-m pip check", output)
        self.assertIn("按原流程", output)
        self.assertFalse(self.venv.exists())
