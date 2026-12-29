"""Linux procfs 与受管目录的合成快照。没有以 root 运行、加载旧程序或访问宿主任务。"""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from deployment.root_move import check


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(value, dict):
        value = json.dumps(value)
    path.write_bytes(value if isinstance(value, bytes) else value.encode())
    return path


def link(path, target):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(target)
    return path


class RootMoveCheckTests(TestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.old, self.new, self.proc = base / "old", base / "new", base / "proc"
        self.version = self.old / "AITC-V3.0.1221.0"
        self.shared = self.old / "shared"
        self.shared.mkdir(parents=True)
        self.tasks = base / "etc/cron.d"
        self.enterContext(patch.object(check, "_PROC", self.proc))
        self.enterContext(patch.object(check, "_TASKS", (self.tasks,)))
        self.env = {"AITC_DATA_ROOT": "../shared", "AITC_EXPERIENCE_VERSIONS_DIR": "../shared/experience_versions",
                    "NACOS_PASSWORD": "fixture-never-log"}
        put(self.proc / "mounts", "proc /proc proc rw,nosuid,nodev 0 0\n")
        put(self.proc / "self/status", f"Pid:\t{os.getpid()}\nNSpid:\t{os.getpid()}\n")
        link(self.proc / "self/ns/net", "net:[3]")
        link(self.proc / "self/ns/mnt", "mnt:[5]")
        put(self.proc / "1/comm", "init\n")
        self.process(1, base, b"/sbin/init")
        self.net()
        self.pid = os.getpid() + 10000

    def net(self, *ports):
        lines = ["sl local_address rem_address"]
        for idx, port in enumerate(ports, 1):
            lines.append(f"{idx}: 00000000:{port:04X} 00000000:0000 0A 0:0 0:0 0 0 0 {idx}")
        put(self.proc / "net/tcp", "\n".join(lines) + "\n")
        put(self.proc / "net/tcp6", "sl local_address remote_address\n")

    def process(self, pid, cwd, args, *, uid=0, start=37):
        p = self.proc / str(pid)
        put(p / "status", f"Pid:\t{pid}\nNSpid:\t{pid}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
        put(p / "stat", f"{pid} (name with ) spaces) S " + "0 " * 18 + str(start) + "\n")
        put(p / "cmdline", args + b"\0")
        put(p / "environ", b"")
        put(p / "maps", "")
        put(p / "cgroup", "0::/user.slice/session-2.scope")
        link(p / "cwd", cwd)
        link(p / "ns/net", "net:[3]")
        link(p / "ns/mnt", "mnt:[5]")
        (p / "fd").mkdir()
        return p

    def server(self, version=None, **kwargs):
        version = version or self.version
        put(version / "Server_AITC.py", "raise AssertionError('must not import')")
        py = put(version / ".venv/bin/python", "")
        put(version / ".venv/.aitc-release", str(version) + "\n")
        proc = self.process(self.pid, version, os.fsencode(py) + b"\0Server_AITC.py", **kwargs)
        link(proc / "exe", py)
        self.net(8088, 65432)
        for i in (1, 2):
            link(proc / f"fd/{i}", f"socket:[{i}]")
        return proc

    def inspect(self, online=None):
        return check.inspect_instance(self.old, self.new, online=online, expected_env=self.env)

    def test_optional_probe_is_single_attempt_and_separates_connect_headers_body(self):
        with patch.object(check, "HTTPConnection") as factory, patch.object(check, "time") as clock:
            clock.monotonic.side_effect = [0, 0.1, 0.2, 8.37, 8.38]
            conn = factory.return_value
            response = conn.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.length = None
            response.read.return_value = b"secret-not-exported"
            healthy = check.probe_http(8088)
            self.assertEqual(healthy["outcome"], "http_200")
            self.assertEqual(healthy["seconds"]["headers"], 8.17)
            self.assertNotIn("secret", str(healthy))
            factory.assert_called_once_with("127.0.0.1", 8088, timeout=12)
            conn.connect.assert_called_once()
            conn.request.assert_called_once_with("GET", "/health", headers={"Connection": "close"})
        with patch.object(check, "HTTPConnection") as factory:
            conn = factory.return_value
            conn.connect.side_effect = TimeoutError("private-address")
            failed = check.probe_http(8088)
            self.assertEqual((failed["at"], failed["outcome"]), ("connect", "timeout"))
            self.assertNotIn("private-address", str(failed))
            conn.request.assert_not_called()
            conn.connect.side_effect = None
            conn.getresponse.side_effect = TimeoutError()
            self.assertEqual(check.probe_http(8088)["at"], "headers")
            conn.getresponse.side_effect = None
            conn.getresponse.return_value.__enter__.return_value.read.side_effect = TimeoutError()
            self.assertEqual(check.probe_http(8088)["at"], "body")
            self.assertEqual(conn.close.call_count, 3)

    def test_slow_exit_is_passive_and_reused_pid_is_never_accepted(self):
        proc = self.process(self.pid, self.version, b"python")
        writer = dict(pid=self.pid, start_time=37)
        with patch.object(os, "kill", side_effect=AssertionError("禁止发信号")), patch.object(
                check, "time") as clock:
            clock.monotonic.side_effect = [0, 0, 20.1, 20.1]
            result = check.wait_exit(writer)
            self.assertEqual(result, dict(outcome="still_present", seconds=20.1))
            clock.sleep.assert_called_once_with(0.25)
        self.assertEqual(check.wait_exit(dict(writer, start_time=88))["outcome"], "pid_reused")
        (proc / "stat").unlink()
        self.assertEqual(check.wait_exit(writer)["outcome"], "exited")

    def test_missing_target_is_not_created_and_stopped_does_not_use_old_version(self):
        self.assertIsNone(self.inspect())
        check.check_handoff(self.new)
        self.assertFalse(self.new.exists())
        recovery = self.new / "AITC-V3.0.1221.0-recovery"
        self.server(recovery)
        self.assertEqual(self.inspect(recovery)["cwd"], str(recovery))
        self.assertFalse(self.version.exists())

    def test_current_and_stale_pid_or_wrong_root(self):
        self.server()
        info = self.inspect(self.version)
        self.assertEqual((info["start_time"], info["pid"], info["uid"]), (37, self.pid, 0))
        self.assertEqual(info["experience_root"], str(self.shared))
        self.assertNotIn("fixture-never-log", str(info))
        for online in (None, self.new / self.version.name):
            with self.assertRaises(ValueError):
                self.inspect(online)
        with patch.object(check, "_scan", side_effect=[info, {**info, "start_time": 38}]):
            with self.assertRaisesRegex(ValueError, "身份"):
                self.inspect(self.version)

    def test_two_services_and_shared_or_partial_socket_ownership(self):
        self.server()
        other = self.process(self.pid + 1, self.new, b"worker")
        fd = link(other / "fd/10", "socket:[2]")
        with self.assertRaisesRegex(ValueError, "占用"):
            self.inspect(self.version)
        fd.unlink()
        put(other / "cmdline", b"python\0Server_AITC.py\0")
        with self.assertRaises(ValueError):
            self.inspect(self.version)
        put(other / "cmdline", b"worker")
        self.net(8088)
        with self.assertRaisesRegex(ValueError, "独占"):
            self.inspect(self.version)
        self.net(8088, 65432, 8088)
        with self.assertRaisesRegex(ValueError, "重复"):
            self.inspect(self.version)

    def test_hidden_proc_and_unknown_listener_block_stopped(self):
        self.net(65432)
        with self.assertRaisesRegex(ValueError, "释放"):
            self.inspect()
        self.net()
        put(self.proc / "mounts", "proc /proc proc rw,hidepid=2 0 0\n")
        with self.assertRaisesRegex(ValueError, "可见"):
            self.inspect()
        put(self.proc / "mounts", "proc /proc proc rw 0 0\n")
        (self.proc / "1/cwd").unlink()
        with self.assertRaisesRegex(ValueError, "不可核实"):
            self.inspect()

    def test_automatic_restart_and_maintenance_task(self):
        task = put(self.tasks / "nightly", "# disabled\n@reboot root cd /not/a/target && true\n")
        self.assertIsNone(self.inspect())
        put(task, f"@reboot root cd {self.old}/latest && bash tools/start.sh\n")
        with self.assertRaisesRegex(ValueError, "自动拉起"):
            self.inspect()
        task.unlink()
        self.process(self.pid, self.version, b"/bin/bash\0tools/backfill.sh")
        with self.assertRaisesRegex(ValueError, "补训"):
            self.inspect()

    def test_live_manager_cannot_be_skipped_or_silently_fail(self):
        put(self.proc / "1/comm", "systemd")
        with patch.object(check.subprocess, "run") as show:
            show.return_value.returncode = 1
            with self.assertRaisesRegex(ValueError, "守护"):
                self.inspect()
            show.return_value.returncode = 0
            show.return_value.stdout = b"Id=refresh.service\nExecStart=python Server_AITC.py\n"
            with self.assertRaisesRegex(ValueError, "自动拉起"):
                self.inspect()

    def test_external_file_writer_and_locked_readonly_descriptor(self):
        # 检查进程自己认领的旧锁不会误判为竞争写入者。
        own = self.proc / "1" if os.getpid() == 1 else self.process(os.getpid(), self.old, b"mover")
        link(own / "fd/9", self.shared / ".aitc-start.lock")
        put(own / "fdinfo/9", "flags:\t02\nlock:\tFLOCK WRITE\n")
        other = self.process(self.pid, self.old.parent, b"worker")
        put(other / "maps", f"1-2 rw-s 0 00:01 3 {self.new}/shared/config/lib/road_info.json\n")
        with self.assertRaisesRegex(ValueError, "共享映射写入"):
            self.inspect()
        put(other / "maps", f"1-2 rw-p 0 00:01 3 {self.new}/shared/config/lib/road_info.json\n")
        link(other / "fd/8", self.new / "shared/config/lib/road_info.json")
        task = put(other / "fdinfo/8", "flags:\t0100000\n")
        self.assertIsNone(self.inspect())
        for data in ("flags:\t0100001\n", "flags:\t02\n", "flags:\t00\nlock:\tFLOCK WRITE\n"):
            put(task, data)
            with self.assertRaisesRegex(ValueError, "写入句柄"):
                self.inspect()

    def test_uid_interpreter_environment_and_credential_redaction(self):
        p = self.server(uid=1000)
        with self.assertRaisesRegex(ValueError, "账户"):
            self.inspect(self.version)
        put(p / "status", "Uid:\t0\t0\t0\t0\n")
        for key in ("AITC_DATA_ROOT", "AITC_CONFIG_ROOT", "AITC_PYTHON", "AITC_ROAD_INFO_PATH",
                    "AITC_EXPERIENCE_MANIFEST", "AITC_TCP_PORT", "NACOS_PASSWORD"):
            put(p / "environ", f"{key}=hidden-override\0")
            with self.assertRaises(ValueError) as exc:
                self.inspect(self.version)
            self.assertNotIn("hidden-override", str(exc.exception))
        put(p / "environ", "AITC_DATA_ROOT=../shared\0")
        with patch.dict(self.env, AITC_EXPERIENCE_CROSS_INFO="/outside"):
            with self.assertRaisesRegex(ValueError, "覆盖"):
                self.inspect(self.version)
        alias = link(self.version / "alias", self.shared)
        put(p / "environ", f"AITC_DATA_ROOT={alias}\0")
        with self.assertRaisesRegex(ValueError, "经验路径"):
            self.inspect(self.version)
        put(p / "environ", "AITC_DATA_ROOT=../shared\0")
        put(self.version / ".venv/.aitc-release", "/other")
        with self.assertRaisesRegex(ValueError, "绑定"):
            self.inspect(self.version)

    def test_active_candidate_requires_all_live_overrides(self):
        p = self.server()
        put(self.shared / "experience_reviews/current", "one\n")
        pool = self.shared / "experience_reviews/one/candidate"
        manifest = put(pool / "experience_versions/active_manifest.json", {})
        with self.assertRaisesRegex(ValueError, "经验路径"):
            self.inspect(self.version)
        paths = dict(AITC_EXPERIENCE_VERSIONS_DIR=manifest.parent, AITC_EXPERIENCE_MANIFEST=manifest,
                     AITC_EXPERIENCE_RUNTIME_TABLE=pool / "experience_pool/online_experience.json",
                     AITC_EXPERIENCE_POOL_STATE_DIR=pool / "experience_pool",
                     AITC_FLOW_ALLOCATOR_SHADOW_TABLE=pool / "experience_pool/online_experience.json")
        put(p / "environ", "".join(f"{k}={v}\0" for k, v in paths.items()))
        self.assertEqual(self.inspect(self.version)["experience_root"], str(pool))
        put(self.shared / "experience_reviews/current", "../one")
        with self.assertRaisesRegex(ValueError, "越界"):
            self.inspect(self.version)

    def test_pending_and_incomplete_handoff_fail_closed(self):
        for item in ("config_versions/pending.json", "experience_versions/active_manifest.json.pending"):
            pending = put(self.shared / item, {})
            with self.assertRaisesRegex(ValueError, "未完成"):
                check.check_handoff(self.old)
            pending.unlink()
        state = self.shared / ".aitc-upgrade"
        active = dict(service_uid=0, directory=self.version.name, release={"commit": "test"},
                      pid=self.pid, snapshot="a", at="now", experience_root=str(self.shared))
        put(state / "active.json", active)
        event = put(state / "handover.json", {"status": "listening", "commit": {**active, "pid": 1}})
        with self.assertRaisesRegex(ValueError, "提交证据"):
            check.check_handoff(self.old)
        put(event, {"status": "listening", "commit": active})
        check.check_handoff(self.old)
        put(state / "ready.json", {"permit_id": "another", "sha256": "abc"})
        with self.assertRaisesRegex(ValueError, "预检"):
            check.check_handoff(self.old)
