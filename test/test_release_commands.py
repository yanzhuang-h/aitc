"""运行随包 Bash 入口，临时解释器只记参数，不接触业务进程。"""

import fcntl
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase


class ReleaseCommandTests(TestCase):
    commands = {"deploy": "preflight", "backfill": "backfill", "start": "start", "export_experience": "export"}

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = self.root / "version"
        self.root.mkdir()
        self.tools = self.root / "tools"
        self.tools.mkdir()
        for name in (*self.commands, "update_env"):
            shutil.copyfile(Path(__file__).resolve().parents[1] / "tools" / f"{name}.sh", self.tools / f"{name}.sh")
        shutil.copyfile(Path(__file__).resolve().parents[1] / "tools/deployment_guard.py",
                        self.tools / "deployment_guard.py")
        self.python = self.root / "python"
        self.python.write_text('#!/bin/bash\necho "$*" >> calls\n')
        self.python.chmod(0o700)

    def install_stub(self):
        (self.root / ".venv/bin").mkdir(parents=True)
        shutil.copy(self.python, self.root / ".venv/bin/python")
        (self.root / ".venv/.aitc-release").write_text(str(self.root))

    def invoke(self, name, *args, code=0):
        result = subprocess.run(
            ["bash", self.tools / f"{name}.sh", *args], cwd=self.root.parent,
            env={"PATH": os.defpath, "AITC_PYTHON": str(self.python)},
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        calls = self.root / "calls"
        if code:
            self.assertFalse(calls.exists())
        else:
            self.assertEqual(len(calls.read_text().splitlines()), 1)
            self.assertEqual(calls.read_text().split()[-2:], ["tools/experience_review.py", self.commands[name]])
            calls.unlink()
        return result.stderr

    def test_separate_entrypoints_and_no_extra_arguments(self):
        self.install_stub()
        for name in self.commands:
            with self.subTest(name=name):
                self.invoke(name, "extra", code=2)
                self.invoke(name)

    def test_backfill_can_prepare_its_own_environment_before_deployment(self):
        (self.tools / "update_env.sh").write_text(
            '[[ $* == --ensure ]] || exit 2\nmkdir -p .venv/bin\n'
            'cp "$AITC_PYTHON" .venv/bin/python\npwd -P > .venv/.aitc-release\n'
        )
        self.invoke("backfill")
        self.invoke("deploy")

    def test_export_does_not_need_deployment_and_start_requires_it(self):
        self.invoke("export_experience")
        self.invoke("start", code=1)
        self.assertFalse((self.root / ".venv").exists())

    def test_maintenance_lock_blocks_deployment_backfill_and_start_only(self):
        self.install_stub()
        with (self.root / ".aitc-maintenance.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for name in ("deploy", "backfill", "start"):
                self.invoke(name, code=1)
            self.invoke("export_experience")

    def test_unsafe_shared_stops_before_lock_and_environment(self):
        shared = self.root.parent / "shared"
        shared.mkdir()
        shared.chmod(0o770)
        for cmd in ("deploy", "start"):
            error = self.invoke(cmd, code=1)
            self.assertIn("shared", error)
            self.assertIn("请勿停旧", error)
            self.assertFalse((self.root / ".aitc-maintenance.lock").exists())
            self.assertFalse((self.root / ".venv").exists())
            self.assertEqual(list(shared.iterdir()), [])

    def test_lock_paths_do_not_follow_links_or_truncate_contents(self):
        marker = self.root / "marker"
        marker.write_bytes(b"preserve")
        lock = self.root / ".aitc-maintenance.lock"
        lock.symlink_to(marker)
        self.invoke("deploy", code=1)
        self.assertEqual(marker.read_bytes(), b"preserve")
        lock.unlink()
        lock.write_bytes(b"prior")
        self.install_stub()
        self.invoke("deploy")
        self.assertEqual(lock.read_bytes(), b"prior")
        shared = self.root.parent / "shared"
        shared.mkdir()
        (shared / ".aitc-start.lock").hardlink_to(marker)
        self.invoke("start", code=1)
        self.assertEqual(marker.read_bytes(), b"preserve")

    def test_permission_change_under_version_lock_aborts(self):
        (self.tools / "update_env.sh").write_text("mkdir ../shared && chmod 770 ../shared\n")
        self.assertIn("shared", self.invoke("deploy", code=1))
        self.assertFalse((self.root.parent / "shared/.aitc-start.lock").exists())
