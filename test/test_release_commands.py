"""运行随包 Bash 入口，临时解释器只记参数，不接触业务进程。"""

import fcntl
import os
from pathlib import Path
import shutil
import subprocess
import time
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tools import deployment_guard as guard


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
            self.assertIn("停旧", error)
            self.assertIn("组或其他用户可写", error)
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

    def test_runtime_output_paths_are_checked_without_overwriting(self):
        self.install_stub()
        logs = self.root.parent / "shared/logs_data"
        for name in ("phase_check", "history", "EXP/1900001", "flow_predictions", "queue_predictions"):
            with self.subTest(name=name, guard="name"):
                folder = logs / name
                folder.mkdir(parents=True)
                folder.chmod(0o777)
                self.assertIn(folder.name, self.invoke("start", code=1))
                self.assertFalse((self.root / ".aitc-maintenance.lock").exists())
                folder.chmod(0o700)
        day = guard._log_day()
        prediction = logs / "flow_predictions" / f"flow_predictions_{day}.json"
        prediction.write_bytes(b"{}")
        self.invoke("start")
        self.assertEqual(prediction.read_bytes(), b"{}")
        prediction.chmod(0o666)
        with patch.object(guard, "_log_day", return_value=day), self.assertRaisesRegex(ValueError, "可写"):
            guard.check(self.root)
        self.assertEqual(prediction.read_bytes(), b"{}")

    def test_nested_runtime_permissions_block_deploy_before_first_write(self):
        shared = self.root.parent / "shared"
        for relative in ("config/runtime", "config/time_schedule", "config/time_schedule/schedule_json",
                         "config/lib/road_info.json", "datahub/runtime/controller_timetable.json",
                         "datahub/runtime/control_scope.json", "logs_data/experience_pool",
                         "logs_data/experience_pool/daily", "logs_data/experience_pool/daily/2026-12-24"):
            with self.subTest(relative=relative, guard="relative"):
                path = shared / relative
                if path.suffix:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"{}")
                    path.chmod(0o666)
                else:
                    path.mkdir(parents=True, exist_ok=True)
                    path.chmod(0o777)
                error = self.invoke("deploy", code=1)
                self.assertIn(path.name, error)
                self.assertIn("停旧", error)
                self.assertFalse((self.root / ".aitc-maintenance.lock").exists())
                self.assertFalse((self.root / ".aitc-deploy-attempt").exists())
                path.chmod(0o600 if path.suffix else 0o700)

    def test_side_commands_check_identity_before_lock_or_interpreter(self):
        self.install_stub()
        shared = self.root.parent / "shared"
        state = shared / ".aitc-upgrade"
        state.mkdir(parents=True)
        record = state / "active.json"
        lock = self.root / ".aitc-maintenance.lock"
        for name in ("backfill", "export_experience"):
            with self.subTest(guard=name):
                shared.chmod(0o775)
                self.invoke(name, code=1)
                self.assertFalse(lock.exists())
                shared.chmod(0o755)
                record.write_text('{"directory":"version","service_uid":-1}')
                self.invoke(name, code=1)
                self.assertFalse(lock.exists())
                record.unlink()
        self.assertFalse((shared / ".aitc-start.lock").exists())
        self.assertFalse((shared / "experience_reviews").exists())

    def test_backfill_preserves_lock_and_rechecks_after_environment(self):
        self.install_stub()
        lock = self.root / ".aitc-maintenance.lock"
        marker = self.root / "other"
        marker.write_bytes(b"preserve")
        lock.symlink_to(marker)
        self.invoke("backfill", code=1)
        self.assertEqual(marker.read_bytes(), b"preserve")
        lock.unlink()
        lock.write_bytes(b"prior")
        ticket = self.root / guard.ATTEMPT
        ticket.write_bytes(b"ticket")
        (self.tools / "update_env.sh").write_text("mkdir ../shared && chmod 770 ../shared\n")
        self.assertIn("shared", self.invoke("backfill", code=1))
        self.assertEqual(lock.read_bytes(), b"prior")
        self.assertEqual(ticket.read_bytes(), b"ticket")
        self.assertFalse((self.root.parent / "shared/.aitc-start.lock").exists())

    def test_permission_change_under_version_lock_aborts(self):
        (self.tools / "update_env.sh").write_text("mkdir ../shared && chmod 770 ../shared\n")
        self.assertIn("shared", self.invoke("deploy", code=1))
        self.assertFalse((self.root.parent / "shared/.aitc-start.lock").exists())

    def test_unknown_live_account_and_restricted_proc_are_not_fresh_install(self):
        with patch.object(guard, "process_table_visible", return_value=False):
            with self.assertRaisesRegex(ValueError, "/proc"):
                guard.check(self.root)
        with patch.object(guard, "inspect_writer", return_value=(91, self.root, os.geteuid() + 1)):
            with self.assertRaisesRegex(ValueError, "UID"):
                guard.check(self.root)
        self.assertFalse((self.root / ".aitc-maintenance.lock").exists())

    def test_private_shared_rejects_untrusted_nested_runtime_paths(self):
        shared = self.root.parent / "shared"
        shared.mkdir()
        for name in ("daily_exports", "logs_data", "experience_pool", "server_logs", "config", ".aitc-upgrade"):
            path = shared / name
            path.mkdir()
            path.chmod(0o770)
            self.assertIn(name, self.invoke("deploy", code=1))
            self.assertFalse((self.root / ".aitc-maintenance.lock").exists())
            path.rmdir()

    def test_registered_writer_uid_and_version_links_are_rechecked(self):
        state = self.root.parent / "shared/.aitc-upgrade"
        state.mkdir(parents=True)
        record = state / "active.json"
        record.write_text('{"service_uid": -1, "directory": "version"}')
        self.assertIn("身份", self.invoke("deploy", code=1))
        record.write_text('{"directory": "version"}')
        (self.root / ".venv").symlink_to(self.tools, target_is_directory=True)
        self.assertIn("链接", self.invoke("deploy", code=1))
        self.assertFalse((self.root / ".aitc-maintenance.lock").exists())

    def test_same_account_group_or_other_write_does_not_bypass_guard(self):
        shared = self.root.parent / "shared"
        shared.mkdir()
        for mode in (0o775, 0o777):
            shared.chmod(mode)
            for action in ("deploy", "start"):
                error = self.invoke(action, code=1)
                self.assertIn("组或其他用户可写", error)
                self.assertIn("停旧", error)
                self.assertEqual(shared.stat().st_mode & 0o777, mode)
                self.assertEqual(list(shared.iterdir()), [])
        self.assertFalse((self.root / ".aitc-maintenance.lock").exists())
        shared.chmod(0o755)
        self.install_stub()
        self.invoke("deploy")

    def test_stopped_old_release_is_not_new_install(self):
        from tools import config_upgrade
        shared = self.root.parent / "shared"
        shared.mkdir()
        old = self.root.parent / "AITC-V3.0.1221.0"
        old.mkdir()
        (old / "release-info.json").write_text("{}")
        with patch.object(config_upgrade, "running", return_value=None):
            with self.assertRaisesRegex(ValueError, "恢复可信旧实例"):
                config_upgrade._source(self.root, shared)
        self.assertFalse((self.root / config_upgrade.PLAN).exists())
        self.assertEqual(list(shared.iterdir()), [])

    def test_only_entry_arguments_identify_an_aitc_writer(self):
        name = b"Server_AITC.py"
        for argv in ([b"-p", b"BindReadOnlyPaths=/tmp/source:/tmp/old/Server_AITC.py"],
                     [b"-c", name], [b"another.py", name]):
            self.assertIsNone(guard._server_script(argv))
        self.assertEqual(guard._server_script([b"-I", b"-X", b"utf8", name]), Path("Server_AITC.py"))
        self.assertEqual(guard._server_script([b"/tmp/old/Server_AITC.py"]), Path("/tmp/old/Server_AITC.py"))

    def test_only_same_instance_run_log_may_have_a_second_name(self):
        segment = self.root.parent / "shared/server_logs" / ("a" * 32)
        segment.mkdir(parents=True)
        log = segment / "server.log"
        log.write_bytes(b"historical")
        alias = self.root / "server.log"
        os.link(log, alias)
        guard.check(self.root)
        other = self.root / "unrelated"
        os.link(log, other)
        with self.assertRaisesRegex(ValueError, "链接"):
            guard.check(self.root)
        log.unlink()
        with self.assertRaisesRegex(ValueError, "链接"):
            guard.check(self.root)
        self.assertEqual(alias.read_bytes(), b"historical")

    def test_concurrent_entry_cannot_invalidate_the_running_attempt(self):
        self.install_stub()
        (self.tools / "update_env.sh").write_text('touch ready\nread -r -t 10 answer\n')
        env = {"PATH": os.defpath, "AITC_PYTHON": str(self.python)}
        with subprocess.Popen(["bash", "tools/deploy.sh"], cwd=self.root, env=env, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
            try:
                until = time.monotonic() + 6
                while not (self.root / "ready").exists() and proc.poll() is None and time.monotonic() < until:
                    time.sleep(0.025)
                self.assertTrue((self.root / "ready").exists())
                ticket = self.root / guard.ATTEMPT
                previous = ticket.read_bytes()
                for name in ("deploy", "start"):
                    self.assertIn("停旧", self.invoke(name, code=1))
                    self.assertEqual(ticket.read_bytes(), previous)
            finally:
                out, error = proc.communicate("ok\n", timeout=10)
            self.assertEqual(proc.returncode, 0, out + error)
        self.assertEqual(len((self.root / "calls").read_text().splitlines()), 1)

    def test_writer_and_active_uid_must_agree_even_while_running(self):
        state = self.root.parent / "shared/.aitc-upgrade"
        state.mkdir(parents=True)
        entry = self.root / "Server_AITC.py"
        entry.write_bytes(b"")
        record = state / "active.json"
        with patch.object(guard, "inspect_writer", return_value=(10, self.root, os.geteuid())):
            for invalid in ("-1", "true", "null"):
                record.write_text('{"directory":"version","service_uid":' + invalid + '}')
                with self.assertRaisesRegex(ValueError, "身份"):
                    guard.check(self.root)
            record.write_text('{"directory":"version"}')
            guard.check(self.root)

    def test_readonly_diagnosis_lists_conflicts_without_following_links_or_claiming_locks(self):
        shared = self.root.parent / "shared"
        (shared / "config_versions").mkdir(parents=True)
        (shared / "logs_data").mkdir()
        lock = shared / "config_versions/.lock"
        lock.write_bytes(b"marker")
        (shared / "logs_data/flow").symlink_to(self.root, target_is_directory=True)
        (shared / "daily_exports").mkdir()
        (shared / "daily_exports").chmod(0o775)
        args = ["/usr/bin/python3", "-I", "-B", "-S", self.tools / "deployment_guard.py", "inspect"]
        before = {p: p.lstat().st_ctime_ns for p in self.root.parent.rglob("*")}
        with lock.open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            found = subprocess.run(args, cwd=self.root, capture_output=True, text=True, timeout=8)
            self.assertEqual(found.returncode, 1)
            for text in ("已观察到占锁", "logs_data/flow", "daily_exports", "禁止停旧", "未创建", "GID="):
                self.assertIn(text, found.stdout)
        released = subprocess.run(args, cwd=self.root, capture_output=True, text=True, timeout=8)
        self.assertIn("未见占锁", released.stdout)
        self.assertNotIn("marker", released.stdout)
        self.assertEqual(before, {p: p.lstat().st_ctime_ns for p in self.root.parent.rglob("*")})

    def test_only_todays_runtime_log_requires_append_access(self):
        root = self.root.parent / "shared/logs_data/flow"
        root.mkdir(parents=True)
        old = root / "2026-12-23_flow.txt"
        old.write_bytes(b"preserve")
        old.chmod(0o444)
        with patch.object(guard, "_log_day", return_value="2026-12-24"):
            guard.check(self.root)
            today = root / "2026-12-24_flow.txt"
            today.symlink_to(old)
            with self.assertRaisesRegex(ValueError, "链接"):
                guard.check(self.root)
            self.assertEqual(old.read_bytes(), b"preserve")

    def test_retry_requires_same_trusted_root_interpreter_as_initial_deploy(self):
        # 仅替身，不提权、不执行解释器。模拟守卫拒绝 root 使用不受信路径。
        with patch.object(Path, "cwd", return_value=self.root), patch.object(guard, "check"), \
                patch.object(guard, "check_node"), patch.object(guard, "revoke_local_attempt") as revoke, \
                patch.object(guard, "inspect_writer", return_value=None), patch.object(os, "geteuid", return_value=0), \
                patch.dict(os.environ, {"AITC_PYTHON": str(self.python)}), patch.object(guard, "launch") as launch, \
                patch.object(guard, "trusted_root", side_effect=ValueError("拒绝解释器")) as trusted:
            with self.assertRaisesRegex(SystemExit, "拒绝解释器"):
                guard.main("preflight")
            revoke.assert_not_called()
            (self.root / ".aitc-maintenance.lock").touch()
            (self.root / guard.ATTEMPT).write_text("previous")
            with self.assertRaisesRegex(SystemExit, "拒绝解释器"):
                guard.main("preflight")
            revoke.assert_called_once()
            self.assertEqual(trusted.call_count, 2)
            launch.assert_not_called()
