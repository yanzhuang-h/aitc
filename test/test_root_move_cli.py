"""受控进程桩。文件系统、两次采集、互斥、身份校验和持久化均走真实实现。"""
from dataclasses import replace
from datetime import date
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from deployment.root_move import cli, data, materials as m
from test.test_root_move_data import make_pool, put


class TransferTest(unittest.TestCase):
    def setUp(self):
        parent = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.site = m.Site(parent / "original", parent / "clean", parent / "material",
                           parent / "python", 8088, 65432)
        site = self.site
        site.python.touch(0o700)
        self.source = self.online = site.source / m.OLD
        self.shared = site.source / "shared"
        self.target = site.target / m.OLD
        self.commands = []
        for name in data.REQUIRED:
            put(self.source / name, {})
        put(self.shared / data._CONTROLLER, {"roads": {}})
        make_pool(self.shared)
        self.lock = self.shared / ".aitc-start.lock"
        self.lock.touch()
        (self.source / ".aitc-maintenance.lock").touch()
        settings = "AITC_DATA_ROOT=../shared\nAITC_EXPERIENCE_VERSIONS_DIR=../shared/experience_versions\n"
        files = {}
        for name in m.COMMITS:
            folder = site.material / name
            put(folder / ".env", settings)
            put(folder / "release-info.json", {"commit": m.COMMITS[name]})
            files[name] = m.inventory(folder)
        for name in files[m.OLD]:
            (self.source / name).write_bytes((site.material / m.OLD / name).read_bytes())
        self.enterContext(patch.object(m, "verify", return_value=files))
        self.enterContext(patch.object(cli, "_space"))
        self.enterContext(patch.object(cli.check, "inspect_instance", side_effect=self.inspect))
        self.enterContext(patch.object(cli.subprocess, "run", side_effect=self.invoke))

    def inspect(self, *args, online, **kwargs):
        if online != self.online:
            raise ValueError("存在其他写入者")
        if online:
            return dict(cwd=str(online), experience_root=str(online.parent / "shared"))

    def invoke(self, args, *, cwd, env, **kwargs):
        self.assertEqual(args[0], "/bin/bash")
        self.assertEqual(cwd.parent, self.site.target)
        self.commands.append((cwd, args[1]))
        if args[1] == "tools/update_env.sh":
            self.assertEqual(args[2], "--isolated")
            put(cwd / ".venv/.aitc-release", str(cwd))
            (cwd / ".venv/bin").mkdir()
            (cwd / ".venv/bin/python").symlink_to(self.site.python)
        else:
            self.assertEqual(args[1], "tools/start.sh")
            self.assertNotIn("AITC_PYTHON", env)
            self.assertIsNone(self.online)
            self.online = cwd

    def do(self, action):
        return cli.Transfer(self.site).execute(action)

    def test_optional_checks_cannot_stop_or_replace_switch_checks(self):
        with patch.object(cli.check, "probe_http", return_value=dict(outcome="timeout", at="headers")) as probe:
            self.do("prepare")
            probe.assert_not_called()
            self.assertFalse(self.do("probe")["may_stop"])
            probe.assert_called_once_with(self.site.http)
        with patch.object(cli.check, "wait_exit", return_value=dict(outcome="still_present")):
            self.assertFalse(self.do("wait-exit")["may_stop"])
        with patch.object(cli.check, "wait_exit", return_value=dict(outcome="exited")):
            with self.assertRaisesRegex(ValueError, "写入者"):
                self.do("wait-exit")
            self.online = None
            self.assertEqual(self.do("wait-exit")["outcome"], "exited")
        other = cli.Transfer(self.site)
        other.host += ".different"
        with self.assertRaisesRegex(ValueError, "主机"):
            other.execute("switch")
        self.assertEqual(self.do("status")["phase"], "prepared")
        self.assertFalse((self.site.target / "shared").exists())
        self.assertEqual(self.do("switch")["phase"], "running")

    def test_missing_host_cannot_downgrade_to_legacy_record(self):
        self.do("prepare")
        transfer = cli.Transfer(self.site)
        transfer.execute("status")
        state = transfer.state
        del state["host"]
        cli._write(transfer.path, json.dumps(state).encode())
        with self.assertRaisesRegex(ValueError, "主机"):
            self.do("status")
        state["identity"] = transfer.legacy_identity
        cli._write(transfer.path, json.dumps(state).encode())
        self.assertIsNone(self.do("status")["prepared_host"])
        self.online = None
        with self.assertRaisesRegex(ValueError, "主机"):
            self.do("switch")

    def disconnect_before_publish(self):
        self.do("prepare")
        self.online = None
        with patch.object(Path, "rename", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            self.do("switch")
        self.assertEqual(self.do("status")["phase"], "starting")
        self.assertFalse((self.site.target / "shared").exists())

    def test_prepublication_disconnect_blocks_changed_source_or_copy(self):
        self.disconnect_before_publish()
        copy = put(self.target / "lib/cross_info.json", {"changed": 1})
        with self.assertRaisesRegex(ValueError, "安装副本变动.*cross_info"):
            self.do("recover")
        put(copy, {})
        original = put(self.source / "lib/road_info.json", {"late": 2})
        with self.assertRaisesRegex(ValueError, "原数据发生变动.*road_info"):
            self.do("recover")
        self.assertEqual(json.loads(original.read_bytes()), {"late": 2})
        self.assertFalse((self.site.target / "shared").exists())
        self.assertIsNone(self.online)

    def test_prepublication_disconnect_keeps_original_window_across_midnight(self):
        self.site = replace(self.site, upgrade=m.RELEASE, history="essential-v1")
        put(self.site.material / m.RELEASE / ".env", (self.source / ".env").read_text())
        log = "logs_data/flow/2026-12-20_flow.txt"
        put(self.shared / log, "keep")
        put(self.shared / "logs_data/flow/2026-12-19_flow.txt", "older")
        with patch.object(cli, "_history_start", return_value=date(2026, 12, 20)):
            self.disconnect_before_publish()
        with patch.object(cli, "_history_start", return_value=date(2026, 12, 21)):
            self.assertEqual(self.do("recover")["phase"], "recovered")
        self.assertEqual((self.site.target / "shared" / log).read_text(), "keep")
        self.assertEqual(sum(cmd == "tools/start.sh" for _, cmd in self.commands), 1)

    def test_disconnect_after_launch_recovers_without_second_start(self):
        self.do("prepare")
        self.online = None
        save = cli.Transfer._save

        def disconnect(instance, phase, **fields):
            if phase == "running":
                raise InterruptedError
            return save(instance, phase, **fields)

        with patch.object(cli.Transfer, "_save", disconnect), self.assertRaises(InterruptedError):
            self.do("switch")
        self.assertEqual(self.online, self.target)
        self.assertEqual(self.do("status")["phase"], "starting")
        path = put(self.online / "lib/road_info.json", {"after": 10})
        self.assertEqual(self.do("recover")["phase"], "running")
        self.assertEqual(json.loads(path.read_bytes()), {"after": 10})
        self.assertEqual(sum(cmd == "tools/start.sh" for _, cmd in self.commands), 1)

    def test_prepare_and_final_capture_then_independent_upgrade(self):
        put(self.source / "lib/code_config.json", {})
        self.assertFalse(self.do("check")["may_stop"])
        self.assertFalse(self.site.target.exists())
        self.assertTrue(self.do("prepare")["may_stop"])
        self.assertFalse((self.site.target / "shared").exists())
        with self.assertRaisesRegex(ValueError, "写入者"):
            self.do("switch")
        self.online = None
        (self.source / "lib/code_config.json").unlink()
        put(self.source / "lib/road_info.json", {"change": 2})
        put(self.source / "lib/online_intersection_config.json", {})
        self.assertEqual(self.do("switch")["phase"], "running")
        self.assertEqual(self.online, self.target)
        self.assertEqual(json.loads((self.target / "lib/road_info.json").read_bytes()), {"change": 2})
        self.assertFalse((self.target / "lib/code_config.json").exists())
        self.assertTrue((self.target / "lib/online_intersection_config.json").exists())
        self.assertFalse(self.do("upgrade-ready")["may_stop"])
        self.assertEqual(self.online, self.target)
        with self.assertRaises(ValueError):
            self.do("switch")
        self.assertEqual(sum(cmd == "tools/start.sh" for _, cmd in self.commands), 1)

    def test_essential_prepare_pins_history_and_rechecks_final_inputs(self):
        site = replace(self.site, upgrade=m.RELEASE, history="essential-v1")
        put(site.material / m.RELEASE / ".env", (self.source / ".env").read_text())
        self.site = site
        initial = put(self.shared / "logs_data/flow/2026-12-20_flow.txt", "before")
        put(self.shared / "logs_data/queue/2026-12-19_queue.txt", "old")
        put(self.source / "server.log", "legacy")
        with patch.object(cli, "_history_start", return_value=date(2026, 12, 20)):
            inspected = self.do("check")
            self.assertFalse(inspected["may_stop"])
            self.assertEqual(inspected["history_since"], "2026-12-20")
            self.assertFalse(site.target.exists())
            self.assertTrue(self.do("prepare")["may_stop"])
        self.online = None
        self.site = replace(site, history="all")
        with self.assertRaisesRegex(ValueError, "已改变"):
            self.do("switch")
        self.site = site
        initial.write_text("final")
        put(self.shared / "logs_data/flow/2027-01-04_flow.txt", "new")
        with patch.object(cli, "_history_start", return_value=date(2026, 12, 21)):
            self.assertEqual(self.do("switch")["phase"], "running")
        logs = site.target / "shared/logs_data"
        self.assertEqual((logs / "flow/2026-12-20_flow.txt").read_text(), "final")
        self.assertEqual((logs / "flow/2027-01-04_flow.txt").read_text(), "new")
        self.assertFalse((logs / "queue/2026-12-19_queue.txt").exists())
        self.assertFalse((self.target / "server.log").exists())
        self.assertEqual((self.source / "server.log").read_text(), "legacy")

    def test_essential_history_is_explicit_and_only_for_release(self):
        folder = self.site.material.parent / "helper"
        path = folder / "instance.json"
        args = vars(self.site).copy()
        del args["history"]
        put(path, json.dumps(args, default=str))
        self.assertEqual(m.Site.load(folder).history, "all")
        for upgrade, history in ((m.NEXT, "essential-v1"), (m.FIX, "essential-v1"),
                                 (m.RELEASE, "none"), (m.RELEASE, True)):
            put(path, json.dumps(dict(args, upgrade=upgrade, history=history), default=str))
            with self.assertRaisesRegex(ValueError, "未核准的迁移范围"):
                m.Site.load(folder)
        put(path, json.dumps(dict(args, upgrade=m.RELEASE, history="essential-v1"), default=str))
        self.assertEqual(m.Site.load(folder).history, "essential-v1")

    def test_first_journal_interruption_never_claims_unknown_tree(self):
        with patch.object(cli, "_write", side_effect=OSError("fault")), self.assertRaises(OSError):
            self.do("prepare")
        self.assertFalse(self.site.target.exists())
        self.assertEqual(self.commands, [])
        self.site.target.mkdir()
        with self.assertRaises((ValueError, OSError)):
            self.do("prepare")
        self.assertEqual(list(self.site.target.iterdir()), [])
        self.site.target.rmdir()
        self.assertTrue(self.do("prepare")["may_stop"])

    def test_binding_collision_and_concurrent_prepare(self):
        with cli._lock(self.site.target.parent), self.assertRaises(BlockingIOError):
            self.do("prepare")
        self.assertFalse(self.site.target.exists())
        (self.source / ".env").write_text("NACOS_PASSWORD=not-for-disclosure")
        with self.assertRaisesRegex(ValueError, "来源或环境") as caught:
            self.do("prepare")
        self.assertNotIn("not-for-disclosure", str(caught.exception))
        self.assertFalse(self.commands)

    def test_interrupted_sync_and_busy_lock(self):
        self.do("prepare")
        self.online = None
        with self.lock.open("rb") as stream:
            cli.fcntl.flock(stream, cli.fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                self.do("switch")
        with patch.object(data, "copy_snapshot", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            self.do("switch")
        self.assertFalse((self.site.target / "shared").exists())
        self.assertEqual(self.do("status")["phase"], "syncing")
        self.assertEqual(self.do("switch")["phase"], "running")

    def test_failed_start_preserves_new_root_and_recovers_to_unused_version(self):
        self.do("prepare")
        self.online = None
        with patch.object(cli.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "start")), \
                self.assertRaises(subprocess.CalledProcessError):
            self.do("switch")
        self.assertEqual(self.do("status")["phase"], "starting")
        with self.assertRaises(ValueError):
            self.do("switch")
        put(self.target / "lib/road_info.json", {"latest": True})
        self.assertEqual(self.do("recover")["phase"], "recovered")
        self.assertEqual(self.online.name, m.RESERVE)
        self.assertEqual(json.loads((self.online / "lib/road_info.json").read_bytes()), {"latest": True})
        self.assertEqual(json.loads((self.source / "lib/road_info.json").read_bytes()), {})

    def test_root_replaced_or_permission_drift_blocks_switch(self):
        self.do("prepare")
        self.online = None
        self.shared.rename(self.site.source / "backup")
        self.shared.mkdir()
        with self.assertRaisesRegex(ValueError, "替换"):
            self.do("switch")
        self.assertFalse((self.site.target / "shared").exists())
        self.site.target.chmod(0o777)
        with self.assertRaisesRegex(ValueError, "权限"):
            self.do("prepare")
        self.assertIsNone(self.online)

    def test_claim_after_interrupted_recovery_does_not_copy_over_new_writes(self):
        self.do("prepare")
        self.online = None
        self.do("switch")
        self.online = None
        save = cli.Transfer._save

        def crash(instance, phase, **fields):
            if phase == "recovered":
                raise InterruptedError
            return save(instance, phase, **fields)

        with patch.object(cli.Transfer, "_save", crash), self.assertRaises(InterruptedError):
            self.do("recover")
        self.assertEqual(self.online.name, m.RESERVE)
        history = list(self.commands)
        path = put(self.online / "lib/road_info.json", {"after": 42})
        self.assertEqual(self.do("recover")["phase"], "recovered")
        self.assertEqual(self.commands, history)
        self.assertEqual(json.loads(path.read_bytes()), {"after": 42})

    def test_new_tree_permission_drift_blocks_before_publication(self):
        self.do("prepare")
        self.online = None
        path = self.site.target / m.RESERVE / "lib/road_info.json"
        path.chmod(0o666)
        with self.assertRaisesRegex(ValueError, "road_info.json.*0666"):
            self.do("switch")
        self.assertIsNone(self.online)
        self.assertEqual(path.stat().st_mode & 0o777, 0o666)
        self.assertFalse((self.site.target / "shared").exists())

    def test_user_writable_interpreter_startup_hook_rejected(self):
        self.do("prepare")
        self.online = None
        entry = put(self.target / ".venv/lib/sitecustomize.py", "untrusted")
        entry.chmod(0o666)
        with self.assertRaisesRegex(ValueError, "sitecustomize"):
            self.do("switch")
        self.assertIsNone(self.online)
        self.assertFalse((self.site.target / "shared").exists())
