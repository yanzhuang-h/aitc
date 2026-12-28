"""A04、A10。临时实例和双回环监听替身，不运行真实业务服务或加载现场 .env。"""
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import shlex
from unittest import TestCase
from unittest.mock import patch

from app import config_store
from tools import config_upgrade as upgrade
from tools import experience_review as review


OLD = "38ae026599f8bd91b5d458287850893705fc4ee3"
ROAD = "lib/road_info.json"
CODE = "lib/code_config.json"
RID = "lib/online_intersection_config.json"


def write(root, name, value):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def read(root, name):
    return json.loads((root / name).read_bytes())


def release(version, commit):
    for name in (*config_store.REQUIRED, *upgrade.BASELINES):
        write(version, name, [] if name == "lib/floating_value.json" else {})
    write(version, "release-info.json", {"commit": commit, "version": version.name})
    (version / ".env").write_text("AITC_DATA_ROOT=../shared\n"
                                  "AITC_EXPERIENCE_VERSIONS_DIR=../shared/experience_versions\n"
                                  "AITC_LLM_ENABLED=0\nAITC_ENABLE_CONFIG_SYNC=0\n")
    for name in ("deploy.sh", "start.sh", "experience_review.py", "update_env.sh", "config_upgrade.py", "deployment_guard.py"):
        out = version / "tools" / name
        out.parent.mkdir(exist_ok=True)
        shutil.copyfile(upgrade.ROOT / "tools" / name, out)
    (version / "Server_AITC.py").write_text("raise SystemExit(1)\n")


class UpgradeTests(TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.shared = self.parent / "shared"
        self.shared.mkdir()
        self.cfg = self.shared / "config"
        self.version = self.parent / "AITC-V3.0.next"
        release(self.version, "b" * 40)
        self.enterContext(patch.dict(os.environ, {"AITC_CONFIG_ROOT": str(self.cfg),
                                                 "AITC_DATA_ROOT": str(self.shared)}, clear=True))
        self.process = self.enterContext(patch.object(upgrade, "running", return_value=None))

    def preview(self):
        return upgrade.preflight(self.version, self.shared)

    def switch(self):
        result = upgrade.handover(self.version, self.shared)
        self.process.return_value = (123, self.version, dict(os.environ))
        upgrade.finish(self.version, self.shared, result, 123, self.shared)
        self.process.return_value = None
        return result

    def test_controller_scope_cannot_disappear_at_deploy_or_start(self):
        old = self.parent / "previous"
        release(old, OLD)
        key = "NACOS_CONTROLLER_NAMESPACE"
        self.process.return_value = (10, old, dict(upgrade._env(old), **{key: "site"}))
        for value in ("", "other"):
            with patch.dict(os.environ, {key: value}), self.assertRaisesRegex(ValueError, "命名空间"):
                self.preview()
        self.assertFalse((self.version / upgrade.PLAN).exists())
        with patch.dict(os.environ, {key: "site"}):
            self.preview()
        self.process.return_value = None
        with self.assertRaisesRegex(ValueError, "命名空间"):
            self.switch()
        self.assertFalse(self.cfg.exists())
        with patch.dict(os.environ, {key: "site"}):
            self.switch()

    def test_foreign_owner_refused_before_state_directory_is_created(self):
        with patch.object(os, "geteuid", return_value=self.shared.stat().st_uid + 1):
            with self.assertRaisesRegex(ValueError, "归属"):
                upgrade._state(self.shared)
        self.assertFalse((self.shared / upgrade.STATE).exists())

    def test_bound_abnormal_shutdown_without_changing_run_metadata(self):
        self.preview()
        path = "server_logs/boot/run.json"
        write(self.shared, path, {"stopped_ns": None})
        self.switch()
        self.assertIsNone(read(self.shared, path)["stopped_ns"])
        self.assertGreater(read(self.shared, "server_logs/boot/stop_bound.json")["not_running_by_ns"], 0)

    def test_legacy_first_poll_must_not_undo_a_newer_http_change(self):
        env = {"NACOS_PASSWORD": "mock", "AITC_CONFIG_SYNC_TASKS": "floating_value"}
        path = "lib/floating_value.json"
        args = env, self.version, self.shared
        with self.assertRaisesRegex(ValueError, "Nacos"):
            upgrade._legacy_sync_guard(*args, upgrade._inventory(self.version))
        write(self.version, "nacos_sync_state.json", {"floating-value": {
            "revision": "v", "files": {path: upgrade._inventory(self.version)[path]}}})
        upgrade._legacy_sync_guard(*args, upgrade._inventory(self.version))
        write(self.version, path, [{"road": "A"}])
        with self.assertRaisesRegex(ValueError, "Nacos"):
            upgrade._legacy_sync_guard(*args, upgrade._inventory(self.version))

    def test_existing_release_needs_valid_manifest_even_without_backfill(self):
        write(self.shared, review.MANIFEST, {"runtime_path": str(self.shared / review.TABLE)})
        write(self.shared, review.TABLE, {})
        with self.assertRaisesRegex(ValueError, "指纹"):
            review._target(self.version, self.shared)

    def test_install_restart_preserves_shared_and_never_reseeds_deletions(self):
        write(self.version, CODE, {"x": 1})
        self.preview()
        self.preview()
        self.assertFalse(self.cfg.exists())
        a = self.switch()
        (self.cfg / CODE).unlink()
        write(self.cfg, ROAD, {"B": {}})
        b = self.switch()
        self.assertNotEqual(a["snapshot"], b["snapshot"])
        self.assertFalse((self.cfg / CODE).exists())
        self.assertIn("B", read(self.cfg, ROAD))
        self.assertEqual(read(self.version, CODE), {"x": 1})
        self.assertIsNone(b["changes"][CODE]["after"])

    def test_1221_accepts_only_consistent_sample_masks_not_published_masks(self):
        table = {"100": {"U": {"60": [0, 1] + [0] * 8}}}
        masks = {"100/U/60": [1]}
        active = {"active_sha256": review._canonical_hash(table)}
        sample = {"rolling_table": table, "seeded_point_lane_masks": masks}
        upgrade._check_legacy_pool(active, sample)
        for state in (dict(sample, rolling_table={}), dict(sample, pending_publication=True),
                      dict(sample, seeded_point_lane_masks={"100/U/60": [10]})):
            with self.assertRaises(ValueError):
                upgrade._check_legacy_pool(active, state)
        for key in ("seeded_point_lane_masks", "rollback_seeded_point_lane_masks"):
            with self.assertRaises(ValueError):
                upgrade._check_legacy_pool({**active, key: masks}, sample)

    def test_timeline_and_deletion_on_legacy_reupgrade(self):
        old = self.parent / "AITC-V3.0.1221.0"
        release(old, OLD)
        write(old, ROAD, {"A": {}})
        write(old, CODE, {"x": 1})
        self.process.return_value = (10, old, upgrade._env(old))
        day_start = self.preview()
        for pool in ("E1", "E2"):
            # 经验选择由原独立流程负责，配置交接只观察标记。
            work = self.shared / "experience_reviews" / pool
            write(work, "review.json", {})
            write(work / "candidate", review.MANIFEST, {})
            (self.shared / review.ACTIVE).write_text(pool)
        write(old, ROAD, {"B": {}})
        write(old, RID, {"new": []})
        (old / CODE).unlink()
        self.process.return_value = None
        first = self.switch()
        self.assertEqual(read(day_start, ROAD), {"A": {}})
        self.assertEqual(read(self.cfg, ROAD), {"B": {}})
        self.assertIsNone(first["changes"][CODE]["after"])
        self.assertTrue((self.cfg / RID).exists())
        write(self.cfg, ROAD, {"C": {}})
        previous = config_store.snapshot(self.cfg, self.shared, "http:road")
        # 无法核实候选池时阻止回切。补齐隔离样例的 E2 活动清单和锁。
        pool = review._source(self.shared)
        for path in (review.SAMPLES, review.TABLE):
            write(pool, path, {})
            Path(str(pool / path) + ".lock").touch()
        snapshot = pool / "experience_versions/experience_E2.json"
        write(pool, snapshot.relative_to(pool), {})
        manifest = dict(runtime_path=str(pool / review.TABLE), version_path=str(snapshot),
                        active_sha256=review._canonical_hash({}), release_id="E2")
        write(pool, review.MANIFEST, dict(manifest, seeded_point_lane_masks={"r": [1]}))
        with self.assertRaisesRegex(ValueError, "车道掩码"):
            upgrade.legacy_copy(self.version, self.shared, old)
        write(pool, review.MANIFEST, manifest)
        compat = upgrade.legacy_copy(self.version, self.shared, old)
        self.assertIn("C", read(compat, ROAD))
        self.assertIn("B", read(old, ROAD))
        self.process.return_value = (12, compat, upgrade._env(compat))
        self.preview()
        write(compat, ROAD, {"D": {}})
        (compat / RID).unlink()
        write(compat, CODE, {"new": 2})
        self.process.return_value = None
        final = self.switch()
        self.assertEqual(read(self.cfg, ROAD), {"D": {}})
        self.assertEqual(read(self.cfg, CODE), {"new": 2})
        self.assertFalse((self.cfg / RID).exists())
        self.assertIsNone(final["changes"][RID]["after"])
        self.assertEqual(read(self.shared / "config_versions" / previous / "files", ROAD), {"C": {}})
        self.assertEqual((self.shared / review.ACTIVE).read_text(), "E2")
        self.assertEqual(read(pool, review.MANIFEST), manifest)

    def test_conflict_link_corruption_and_ambiguous_source_stop_early(self):
        old = self.parent / "old"
        release(old, OLD)
        with self.assertRaisesRegex(ValueError, "唯一"):
            self.preview()
        self.process.return_value = (1, old, upgrade._env(old))
        (old / ROAD).unlink()
        (old / ROAD).symlink_to(self.version / ROAD)
        with self.assertRaisesRegex(ValueError, "链接"):
            self.preview()
        (old / ROAD).unlink()
        (old / ROAD).write_text("{")
        with self.assertRaisesRegex(ValueError, ROAD):
            self.preview()
        write(old, ROAD, {"legacy": {}})
        shutil.copytree(self.version / "lib", self.cfg / "lib")
        write(self.cfg, "intersection_result_config.json", {})
        with self.assertRaisesRegex(ValueError, "冲突"):
            self.preview()
        self.assertFalse((self.version / upgrade.PLAN).exists())
        self.assertEqual(read(self.cfg, ROAD), {})

    def test_port_failure_interruption_and_repeated_start(self):
        self.preview()
        self.process.return_value = (123, self.version, dict(os.environ))
        with self.assertRaisesRegex(ValueError, "第二个"):
            self.switch()
        self.process.return_value = None
        with patch.object(config_store, "snapshot", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.switch()
        self.assertIsNone(upgrade._active(self.shared))
        self.switch()
        self.assertEqual(upgrade._active(self.shared)["directory"], self.version.name)

    def test_schedule_deletion_and_interrupted_transaction_recover(self):
        schedule = f"{config_store.SCHEDULE}/Time_schedule_123.json"
        manifest = f"{config_store.SCHEDULE}/time_schedule_manifest.json"
        write(self.version, schedule, {"1": [1] * 10})
        write(self.version, manifest, {"schema_version": 1, "items": {"123": {"version": 1}}})
        self.preview()
        self.switch()
        self.preview()
        (self.cfg / schedule).unlink()
        write(self.cfg, ROAD, {"confirmed": {}})
        saved = config_store.snapshot(self.cfg, self.shared, "http:delete")
        write(self.shared, "config_versions/pending.json", {"before": saved})
        write(self.cfg, ROAD, {"unacknowledged": {}})
        event = self.switch()
        self.assertIsNone(event["changes"][schedule]["after"])
        self.assertFalse((self.cfg / schedule).exists())
        self.assertTrue((self.cfg / manifest).exists())
        self.assertEqual(read(self.cfg, ROAD), {"confirmed": {}})
        self.assertFalse((self.shared / "config_versions/pending.json").exists())

    def test_rejected_child_has_no_active_version_or_export_entry(self):
        self.preview()
        with patch.object(review, "_ports_free"), patch.object(review.subprocess, "Popen") as spawn:
            spawn.return_value.poll.return_value = 1
            with self.assertRaisesRegex(ValueError, "已退出"):
                review._launch(self.version, self.shared, self.shared, None, upgrade=upgrade)
        self.assertIsNone(upgrade._active(self.shared))
        self.assertFalse((self.shared / "export_daily.sh").exists())
        self.assertEqual(read(self.shared / upgrade.STATE, "handover.json")["status"], "failed")

    def test_selected_candidate_hash_follows_actual_config(self):
        self.preview()
        self.switch()
        write(self.cfg, ROAD, {"after": {}})
        root = review._config_root(self.version, self.shared)
        self.assertEqual(read(root, ROAD), {"after": {}})
        self.assertNotEqual(review._sha(review._config_files(root)[ROAD]), review._sha(self.version / ROAD))
        with patch.dict(os.environ, {"AITC_ROAD_INFO_PATH": str(self.version / ROAD)}):
            with self.assertRaisesRegex(ValueError, "AITC_ROAD_INFO_PATH"):
                self.preview()


class ShellUpgradeTest(TestCase):
    def test_original_deploy_and_start_with_post_preflight_changes(self):
        parent = Path(self.enterContext(TemporaryDirectory())).resolve()
        shared = parent / "shared"
        shared.mkdir()
        old, version = parent / "old", parent / "new"
        release(old, OLD)
        release(version, "a" * 40)
        write(old, ROAD, {"before": {}})
        write(old, CODE, {"x": 1})
        for module in ("app/__init__", "app/config", "app/config_store", "app/paths", "lib/__init__",
                       "lib/data_ANS/__init__", "lib/data_ANS/experience_release", "lib/data_ANS/lane_policy"):
            for path in (upgrade.ROOT / module).parent.glob(Path(module).name + ".*"):
                if path.suffix in (".py", ".so"):
                    dst = version / path.relative_to(upgrade.ROOT)
                    dst.parent.mkdir(exist_ok=True, parents=True)
                    shutil.copyfile(path, dst)
        python = version / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
        python.chmod(0o700)
        (version / ".venv/.aitc-release").write_text(str(version))
        ports = []
        with socket.socket() as http, socket.socket() as tcp:
            for sock in (http, tcp):
                sock.bind(("127.0.0.1", 0))
                ports.append(sock.getsockname()[1])
        with (version / ".env").open("a") as env:
            for kind, port in zip(("HTTP", "TCP"), ports):
                env.write(f"AITC_{kind}_HOST=127.0.0.1\nAITC_{kind}_PORT={port}\n")
        (version / "tools/export_daily.sh").write_text('echo "new:$1"\n')
        (version / "Server_AITC.py").write_text("""import json, os, socket, time
from pathlib import Path
root = Path(os.environ["AITC_CONFIG_ROOT"])
Path("observed.json").write_text(json.dumps({"road":json.loads((root/"lib/road_info.json").read_bytes()),
   "deleted":not (root/"lib/code_config.json").exists(), "added":(root/"lib/online_intersection_config.json").exists()}))
from http.server import HTTPServer, BaseHTTPRequestHandler
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        assert self.path in ("/road_info?full=true", "/cross_info?full=true")
        data = json.loads((root / "lib" / (self.path[1:].split("?")[0]+".json")).read_bytes())
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"status":"success","items":data}).encode())
tcp = socket.socket()
tcp.bind(("127.0.0.1", int(os.environ["AITC_TCP_PORT"])))
tcp.listen()
server = HTTPServer(("127.0.0.1", int(os.environ["AITC_HTTP_PORT"])), Handler)
server.timeout = 10
for _ in range(3):
    server.handle_request()
""")
        (old / "Server_AITC.py").write_text('import time\ntime.sleep(20)\n')
        clean = {"PATH": os.defpath}
        def invoke(script, ok=True):
            proc = subprocess.run(["bash", version / "tools" / (script + ".sh")], env=clean, cwd=parent,
                                  capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode == 0, ok, proc.stdout + proc.stderr)

        with subprocess.Popen([sys.executable, "Server_AITC.py"], cwd=old, env=clean) as prior:
            try:
                invoke("deploy")
                write(old, ROAD, {"after": {}})
                write(old, RID, {"new": []})
                (old / CODE).unlink()
                invoke("start", False)
            finally:
                prior.terminate()
        self.assertFalse((shared / "config").exists())
        with (shared / ".aitc-start.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            invoke("start", False)
        invoke("start")
        active = upgrade._active(shared)
        try:
            self.assertEqual(read(version, "observed.json"),
                             {"road": {"after": {}}, "added": True, "deleted": True})
            self.assertEqual(subprocess.check_output(["bash", shared / "export_daily.sh", "yesterday"],
                                                     env=clean, text=True).strip(), "new:yesterday")
            invoke("start", False)
        finally:
            child = upgrade.running(parent)
            if child and child[:2] == (active["pid"], version):
                os.kill(active["pid"], signal.SIGTERM)
