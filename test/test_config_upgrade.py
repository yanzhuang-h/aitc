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
        upgrade.finish(self.version, self.shared, result, 123, Path(result["permit"]["selected_pool"]))
        self.process.return_value = None
        return result

    def test_legacy_preflight_requires_closed_config_and_matching_authority(self):
        old = self.parent / "previous"
        release(old, OLD)
        self.process.return_value = (10, old, upgrade._env(old))
        pending = "config_versions/pending.json"
        for name, message in ((pending, "未闭合事务"), (config_store.PUBLICATION, "平台授权")):
            self.preview()
            write(self.shared, name, {"simulated": True})
            with self.assertRaisesRegex(ValueError, message):
                self.preview()
            self.assertEqual(read(self.shared, name), {"simulated": True})
            self.assertEqual(read(self.shared / upgrade.STATE, upgrade.READY)["status"], "checking")
            self.assertFalse(self.cfg.exists())
            (self.shared / name).unlink()

    def test_unfinished_config_is_not_an_old_release_snapshot(self):
        self.preview()
        self.switch()
        old = self.parent / "previous"
        release(old, OLD)
        write(self.shared, "config_versions/pending.json", {"simulated": True})
        with self.assertRaisesRegex(ValueError, "未闭合事务"):
            upgrade.legacy_copy(self.version, self.shared, old)
        self.assertFalse((self.shared / upgrade.STATE / "legacy.json").exists())

    def test_default_acl_effective_mask_is_checked_before_approval(self):
        from tools import deployment_guard as guard
        import struct

        def acl(group, mask, owner=7):
            entries = [(1, owner), (4, group), (16, mask), (32, 0)]
            return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", key, mode, 0xffffffff)
                                                   for key, mode in entries)

        original = os.getxattr
        old = self.parent / "old"
        release(old, OLD)
        self.process.return_value = (10, old, upgrade._env(old))
        history = self.shared / "config_versions"
        history.mkdir()
        for path in (self.parent, self.version, self.shared, history):
            for value in (acl(7, 7), acl(5, 5, 5)):
                def get(target, name, **kwargs):
                    if target == path:
                        return value
                    return original(target, name, **kwargs)

                with patch.object(os, "getxattr", side_effect=get):
                    with self.assertRaisesRegex(ValueError, "默认 ACL"):
                        guard.check(self.version)
                    with self.assertRaisesRegex(ValueError, "默认 ACL"):
                        self.preview()
                self.assertFalse((self.shared / upgrade.STATE / upgrade.READY).exists())
                self.assertFalse((history / ".lock").exists())
                self.assertFalse(self.cfg.exists())
        with patch.object(os, "getxattr", return_value=acl(7, 5)):
            self.preview()
            self.assertIsNotNone(upgrade._prepared(self.version, self.shared))
            self.process.return_value = None
            self.switch()
            guard.check(self.version)
            self.switch()

    def test_existing_history_objects_require_actual_open_without_mutation(self):
        from tools import deployment_guard as guard
        history = self.shared / "config_versions"
        history.mkdir()
        old = self.parent / "old"
        release(old, OLD)
        self.process.return_value = (10, old, upgrade._env(old))
        original = os.open
        for name in (".lock", "events.jsonl"):
            path = history / name
            path.touch()
            before = path.stat()

            def denied(candidate, flags, *args, **kwargs):
                if Path(candidate) == path:
                    self.assertEqual(flags & os.O_ACCMODE, os.O_RDWR)
                    self.assertFalse(flags & (os.O_CREAT | os.O_TRUNC))
                    raise PermissionError(13, "denied")
                return original(candidate, flags, *args, **kwargs)

            with patch.object(os, "open", side_effect=denied):
                with self.assertRaisesRegex(ValueError, "无法打开"):
                    guard.check(self.version)
                with self.assertRaisesRegex(ValueError, "无法打开"):
                    self.preview()
            self.assertIsNone(upgrade._prepared(self.version, self.shared))
            self.assertFalse(self.cfg.exists())
            self.assertEqual((before.st_ino, before.st_ctime_ns), (path.stat().st_ino, path.stat().st_ctime_ns))
            path.unlink()

    def test_history_lock_change_at_cutover_and_recovery_is_rechecked(self):
        from tools import deployment_guard as guard
        history = self.shared / "config_versions"
        history.mkdir()
        lock = history / ".lock"
        old = self.parent / "old"
        release(old, OLD)
        self.process.return_value = (10, old, upgrade._env(old))
        self.preview()
        self.process.return_value = None
        self.assertFalse(lock.exists())
        lock.symlink_to(self.version / ROAD)
        with self.assertRaisesRegex(ValueError, "链接"):
            self.switch()
        self.assertFalse(self.cfg.exists())
        self.assertTrue(lock.is_symlink())
        lock.unlink()
        with patch.object(config_store, "snapshot", side_effect=PermissionError(13, "simulated")):
            with self.assertRaises(PermissionError):
                self.switch()
        inode = self.cfg.stat().st_ino
        lock.symlink_to(self.version / ROAD)
        with self.assertRaisesRegex(ValueError, "链接"):
            self.switch()
        self.assertTrue(lock.is_symlink())
        lock.unlink()
        self.switch()
        guard.check(self.version)
        self.assertEqual(self.cfg.stat().st_ino, inode)
        self.assertEqual(read(self.shared / upgrade.STATE, "active.json")["service_uid"], os.geteuid())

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

    def test_previous_experience_is_independent_and_blocked_rollback_is_recoverable(self):
        self.preview()
        self.switch()
        old = self.parent / "previous"
        release(old, OLD)
        current = {"1700344": {"U": {"50": [0, 0, 3] + [0] * 7}}}
        previous = {"1700344": {"U": {"50": [0, 0, 2] + [0] * 7}}}
        active = "experience_versions/experience_current.json"
        prior = "experience_versions/experience_previous.json"
        manifest = dict(runtime_path=str(self.shared / review.TABLE), release_id="test",
                        version_path=str(self.shared / active), rollback_version_path=str(self.shared / prior),
                        active_sha256=review._canonical_hash(current), previous_sha256=review._canonical_hash(previous))
        for path in (review.TABLE, review.SAMPLES):
            write(self.shared, path, current if path == review.TABLE else {"roads": {}, "state": {}})
            Path(str(self.shared / path) + ".lock").touch()
        write(self.shared, active, current)
        write(self.shared, prior, current)
        write(self.shared, review.MANIFEST, manifest)
        with self.assertRaisesRegex(ValueError, "rollback_version_path"):
            upgrade.legacy_copy(self.version, self.shared, old)
        self.assertFalse((self.shared / upgrade.STATE / "legacy.json").exists())
        self.assertFalse(list(self.parent.glob("previous-compat-*")))
        self.assertEqual(read(self.shared, review.TABLE), current)
        write(self.shared, prior, previous)
        copy = upgrade.legacy_copy(self.version, self.shared, old)
        self.assertEqual(copy.name, read(self.shared / upgrade.STATE, "legacy.json")["directory"])
        self.assertEqual(read(self.shared, review.MANIFEST), manifest)
        self.assertEqual(read(self.shared, prior), previous)

    def test_timeline_and_deletion_on_legacy_reupgrade(self):
        old = self.parent / "AITC-V3.0.1221.0"
        release(old, OLD)
        write(old, ROAD, {"A": {}})
        write(old, CODE, {"x": 1})
        self.process.return_value = (10, old, upgrade._env(old))
        self.preview()
        for pool in ("E1", "E2"):
            # 完整预检已绑定经验，之后换池须在旧版运行时重新核验。
            work = self.shared / "experience_reviews" / pool
            write(work, "review.json", {})
            write(work / "candidate", review.MANIFEST, {})
            (self.shared / review.ACTIVE).write_text(pool)
        pool = review._source(self.shared)
        for path in (review.SAMPLES, review.TABLE):
            write(pool, path, {})
            Path(str(pool / path) + ".lock").touch()
        snapshot = pool / "experience_versions/experience_E2.json"
        write(pool, snapshot.relative_to(pool), {})
        manifest = dict(runtime_path=str(pool / review.TABLE), version_path=str(snapshot),
                        active_sha256=review._canonical_hash({}), release_id="E2")
        write(pool, review.MANIFEST, manifest)
        self.process.return_value = None
        with self.assertRaisesRegex(ValueError, "经验选择"):
            self.switch()
        self.assertFalse(self.cfg.exists())
        paths = {key: str(value) for key, value in review._paths(pool).items()}
        self.process.return_value = (10, old, dict(upgrade._env(old), **paths))
        day_start = self.preview()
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
        write(pool, review.MANIFEST, dict(manifest, seeded_point_lane_masks={"r": [1]}))
        with self.assertRaisesRegex(ValueError, "车道掩码"):
            upgrade.legacy_copy(self.version, self.shared, old)
        write(pool, review.MANIFEST, manifest)
        compat = upgrade.legacy_copy(self.version, self.shared, old)
        self.assertIn("C", read(compat, ROAD))
        self.assertIn("B", read(old, ROAD))
        self.process.return_value = (12, compat, dict(upgrade._env(compat), **paths))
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

    def test_daily_launcher_upgrades_only_known_bytes_and_undo_restores_them(self):
        origin = self.parent / "previous"
        release(origin, OLD)
        self.process.return_value = (10, origin, upgrade._env(origin))
        (self.version / "tools/export_daily.sh").write_text("exit 0")
        path = self.shared / "export_daily.sh"
        old = upgrade._LEGACY_LAUNCHER
        self.assertEqual(upgrade.hashlib.sha256(old).hexdigest(), "02d620eb843bc7a295b63b41f849f7380938b3c4bedabb1089e173b6026ffc69")
        path.write_bytes(old)
        self.preview()
        self.assertEqual(path.read_bytes(), old)
        self.process.return_value = None
        event = upgrade.handover(self.version, self.shared)
        save = upgrade._save

        def reject_active(target, content):
            if target == self.shared / upgrade.STATE / upgrade.ACTIVE:
                raise OSError("active failed")
            save(target, content)

        with patch.object(upgrade, "_save", side_effect=reject_active), self.assertRaises(OSError):
            upgrade.finish(self.version, self.shared, event, 123, self.shared)
        self.assertNotEqual(path.read_bytes(), old)
        upgrade._undo_uncommitted(self.shared, event)
        self.assertEqual(path.read_bytes(), old)
        self.switch()
        self.assertEqual(path.read_bytes(), upgrade._LAUNCHER)
        self.assertEqual(upgrade._active(self.shared)["service_uid"], os.geteuid())

    def test_unknown_daily_launcher_kept_before_and_after_preflight(self):
        origin = self.parent / "previous"
        release(origin, OLD)
        self.process.return_value = (10, origin, upgrade._env(origin))
        (self.version / "tools/export_daily.sh").write_text("exit 0")
        path = self.shared / "export_daily.sh"
        path.write_bytes(b"unmanaged")
        with self.assertRaisesRegex(ValueError, "入口"):
            self.preview()
        self.assertEqual(path.read_bytes(), b"unmanaged")
        path.write_bytes(upgrade._LAUNCHER)
        self.preview()
        self.process.return_value = None
        event = upgrade.handover(self.version, self.shared)
        path.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "入口"):
            upgrade.finish(self.version, self.shared, event, 123, self.shared)
        self.assertEqual(path.read_bytes(), b"changed")
        self.assertIsNone(upgrade._active(self.shared))

    def test_rejected_child_has_no_active_version_or_export_entry(self):
        self.preview()
        with patch.object(review, "_ports_free"), patch.object(review.subprocess, "Popen") as spawn:
            spawn.return_value.poll.return_value = 1
            with self.assertRaisesRegex(ValueError, "已退出"):
                review._launch(self.version, self.shared, self.shared, None, upgrade=upgrade)
        self.assertIsNone(upgrade._active(self.shared))
        self.assertFalse((self.shared / "export_daily.sh").exists())
        self.assertEqual(read(self.shared / upgrade.STATE, "handover.json")["status"], "failed")

    def test_failed_new_experience_check_voids_earlier_preflight(self):
        self.preview()
        previous = read(self.version, upgrade.PLAN)
        with patch.object(review, "_target", side_effect=ValueError("活动清单不完整")):
            with self.assertRaisesRegex(ValueError, "清单"):
                self.preview()
        self.assertEqual(read(self.version, upgrade.PLAN), previous)
        # 旧计划文件即使完好，失败的下一轮也必须取消许可。
        with self.assertRaisesRegex(ValueError, "完整预检许可"):
            self.switch()
        self.assertFalse(self.cfg.exists())
        self.assertIsNone(upgrade._active(self.shared))

    def test_failed_retry_before_environment_cannot_revive_previous_permission(self):
        from tools import deployment_guard as guard
        import struct
        old = self.parent / "previous"
        release(old, OLD)
        self.process.return_value = (10, old, upgrade._env(old))
        self.preview()
        plan = self.version / upgrade.PLAN
        receipt = self.shared / upgrade.STATE / upgrade.READY
        original = (plan.read_bytes(), receipt.read_bytes())
        ticket = self.version / guard.ATTEMPT
        self.assertIsNotNone(upgrade._prepared(self.version, self.shared))
        prior = ticket.read_bytes()
        lock = self.version / ".aitc-maintenance.lock"
        lock.touch()
        with patch.object(guard, "inspect_writer", return_value=(12, self.version, os.geteuid()+1)):
            with self.assertRaisesRegex(ValueError, "服务进程 UID"):
                guard.revoke_local_attempt(self.version, self.shared)
        self.assertEqual(ticket.read_bytes(), prior)
        history = self.shared / "config_versions"
        history.mkdir(exist_ok=True)
        bad = history / ".lock"
        bad.symlink_to(plan)
        def deploy():
            return subprocess.run(["bash", "tools/deploy.sh"], cwd=self.version, capture_output=True,
                                  text=True, timeout=10, env={"PATH": os.defpath})
        with guard.locked(lock):
            self.assertNotEqual(deploy().returncode, 0)
            self.assertEqual(ticket.read_bytes(), prior)
        result = deploy()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("链接", result.stderr)
        self.assertTrue(bad.is_symlink())
        bad.unlink()
        self.assertEqual((plan.read_bytes(), receipt.read_bytes()), original)
        self.assertIsNone(upgrade._prepared(self.version, self.shared))
        self.process.return_value = None
        with self.assertRaisesRegex(ValueError, "完整预检许可"):
            self.switch()
        self.process.return_value = (10, old, upgrade._env(old))
        self.preview()
        # 现场 shared 0777 触发早退。即使恢复目录权限也不能复用旧许可。
        original_mode = self.shared.stat().st_mode & 0o777
        self.shared.chmod(0o777)
        try:
            result = deploy()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("组或其他用户可写", result.stderr)
            self.assertIn("停旧", result.stderr)
        finally:
            self.shared.chmod(original_mode)
        self.assertIsNone(upgrade._prepared(self.version, self.shared))
        self.preview()
        acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", tag, bits, 0xffffffff)
                                                 for tag, bits in ((1, 7), (4, 7), (32, 0)))
        get = os.getxattr
        with patch.object(os, "getxattr", side_effect=lambda p, *a, **kw: acl if p == self.shared else get(p, *a, **kw)):
            with self.assertRaisesRegex(ValueError, "默认 ACL"):
                self.preview()
        self.assertIsNone(upgrade._prepared(self.version, self.shared))
        self.preview()
        self.process.return_value = None
        self.switch()

    def test_history_lock_change_while_writing_plan_or_receipt_never_leaves_approval(self):
        old = self.parent / "previous"
        release(old, OLD)
        self.process.return_value = (10, old, upgrade._env(old))
        history = self.shared / "config_versions"
        history.mkdir()
        lock = history / ".lock"
        save = upgrade._save
        for stage in (upgrade.PLAN, upgrade.READY):
            def change(path, data):
                save(path, data)
                if path.name == stage and data.get("status") != "checking":
                    lock.symlink_to(self.version / upgrade.PLAN)

            with patch.object(upgrade, "_save", side_effect=change):
                with self.assertRaisesRegex(ValueError, "链接"):
                    self.preview()
            self.assertTrue(lock.is_symlink())
            lock.unlink()
            self.assertIsNone(upgrade._prepared(self.version, self.shared))
            self.assertFalse(self.cfg.exists())

    def test_environment_failure_revokes_candidate_before_venv(self):
        from tools import deployment_guard as guard
        self.preview()
        with patch.object(guard, "check", return_value=None), patch.object(
                guard.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "ensure")):
            with self.assertRaises(subprocess.CalledProcessError):
                guard.launch("preflight", self.version)
        with self.assertRaisesRegex(ValueError, "完整预检许可"):
            self.switch()
        self.assertFalse(self.cfg.exists())

    def test_missing_permission_cannot_recover_first_upgrade_after_mistaken_stop(self):
        old = self.parent / "previous"
        release(old, OLD)
        write(old, ROAD, {"live": {}})
        with self.assertRaisesRegex(ValueError, "唯一"):
            self.preview()
        with self.assertRaisesRegex(ValueError, "禁止手建"):
            self.switch()
        self.assertEqual(read(old, ROAD), {"live": {}})
        self.assertFalse(self.cfg.exists())

    def test_ticket_and_local_plan_cannot_authorize_another_instance(self):
        from tools.deployment_guard import ATTEMPT
        self.preview()
        other = self.parent / "separate"
        version = other / self.version.name
        shared = other / "shared"
        release(version, "b" * 40)
        (shared / upgrade.STATE).mkdir(parents=True)
        for name in (ATTEMPT, upgrade.PLAN):
            shutil.copy2(self.version / name, version / name)
        with self.assertRaisesRegex(ValueError, "完整预检许可"):
            upgrade.start_plan(version, shared)
        shutil.copy2(self.shared / upgrade.STATE / upgrade.READY, shared / upgrade.STATE / upgrade.READY)
        with self.assertRaisesRegex(ValueError, "预检实例"):
            upgrade.start_plan(version, shared)
        self.assertFalse((shared / "config").exists())

    def test_replaced_source_rejected_even_with_same_release(self):
        old = self.parent / "old"
        release(old, OLD)
        self.process.return_value = (10, old, upgrade._env(old))
        self.preview()
        self.process.return_value = None
        old.rename(self.parent / "preserved")
        release(old, OLD)
        with self.assertRaisesRegex(ValueError, "版本目录"):
            self.switch()
        self.assertFalse(self.cfg.exists())

    def test_incomplete_receipt_or_modified_backup_is_not_permission(self):
        original = upgrade._save

        def interrupt(path, data):
            original(path, data)
            if path.name == upgrade.READY and "sha256" in data:
                raise OSError("receipt")

        with patch.object(upgrade, "_save", side_effect=interrupt):
            with self.assertRaisesRegex(OSError, "receipt"):
                self.preview()
        self.assertTrue((self.version / upgrade.PLAN).is_file())
        with self.assertRaisesRegex(ValueError, "完整预检许可"):
            self.switch()
        stage = self.preview()
        write(stage, ROAD, {"tampered": {}})
        with self.assertRaisesRegex(ValueError, "预检副本"):
            self.switch()
        self.assertFalse(self.cfg.exists())

    def test_active_restart_without_plan_or_after_failed_recheck(self):
        self.preview()
        self.switch()
        write(self.cfg, ROAD, {"retained": {}})
        with patch.object(review, "_target", side_effect=ValueError("经验核验失败")):
            with self.assertRaisesRegex(ValueError, "经验核验"):
                self.preview()
        (self.version / upgrade.PLAN).unlink()
        self.switch()
        self.assertEqual(read(self.cfg, ROAD), {"retained": {}})
        self.assertEqual(upgrade._active(self.shared)["directory"], self.version.name)

    def test_inflight_recovery_uses_journal_not_version_plan(self):
        self.preview()
        with patch.object(config_store, "snapshot", side_effect=OSError("stopped")):
            with self.assertRaisesRegex(OSError, "stopped"):
                self.switch()
        event = upgrade._journal(self.shared)
        with self.assertRaisesRegex(ValueError, "未完成交接"):
            self.preview()
        (self.version / upgrade.PLAN).unlink()
        recovered = self.switch()
        self.assertEqual(recovered["permit_id"], event["permit_id"])
        self.assertTrue(upgrade._committed(upgrade._journal(self.shared), upgrade._active(self.shared)))

    def test_no_space_before_new_ticket_cannot_resurrect_previous_permit(self):
        self.preview()
        with patch("tools.deployment_guard._write_ticket", side_effect=OSError(28, "full")):
            with self.assertRaises(OSError):
                self.preview()
        self.assertIsNone(upgrade._prepared(self.version, self.shared))
        with self.assertRaises(ValueError):
            self.switch()
        self.assertFalse(self.cfg.exists())

    def test_failed_receipt_sync_also_invalidates_ticket(self):
        save = upgrade._save

        def interrupted(path, obj):
            save(path, obj)
            if path.name == upgrade.READY and "sha256" in obj:
                raise OSError(28, "full")

        with patch.object(upgrade, "_save", side_effect=interrupted):
            with self.assertRaises(OSError):
                self.preview()
        self.assertIsNone(upgrade._prepared(self.version, self.shared))
        self.assertFalse(self.cfg.exists())

    def test_modified_plan_and_mismatched_account_never_switch(self):
        self.preview()
        plan = read(self.version, upgrade.PLAN)
        write(self.version, upgrade.PLAN, dict(plan, selected_pool=str(self.parent)))
        with self.assertRaisesRegex(ValueError, "完整预检许可"):
            self.switch()
        self.preview()
        with patch.object(os, "geteuid", return_value=os.geteuid() + 1):
            with self.assertRaisesRegex(ValueError, "运行账户|归属"):
                upgrade.start_plan(self.version, self.shared)
        self.assertFalse(self.cfg.exists())

    def test_changed_writer_during_experience_check_invalidates_cutover(self):
        old = self.parent / "running"
        release(old, OLD)
        self.process.return_value = (10, old, upgrade._env(old))
        def replaced(*args, **kwargs):
            self.process.return_value = (11, old, upgrade._env(old))
            return self.shared
        with patch.object(review, "_target", side_effect=replaced):
            with self.assertRaisesRegex(ValueError, "写入者"):
                self.preview()
        self.assertFalse((self.version / upgrade.PLAN).exists())
        self.assertFalse(self.cfg.exists())

    def test_writer_exit_during_environment_preparation_stops_preflight(self):
        from tools import deployment_guard as guard

        previous = (10, self.parent / "old", os.geteuid())
        with patch.object(guard, "check", return_value=None), patch.object(guard.subprocess, "run") as run:
            with self.assertRaisesRegex(ValueError, "环境准备期间写入者"):
                guard.launch("preflight", self.version, writer=previous)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0][-1], "--ensure")
        self.assertFalse((self.version / upgrade.PLAN).exists())

    def test_writer_change_after_lock_is_not_silent_registered_restart(self):
        from tools import deployment_guard as guard

        self.preview()
        self.switch()
        before = upgrade._active(self.shared)
        expected = guard.writer_key((before["pid"], self.version, os.geteuid()))
        with self.assertRaisesRegex(ValueError, "写入者"):
            upgrade.preflight(self.version, self.shared, expected_writer=expected)
        self.assertEqual(before, upgrade._active(self.shared))
        self.assertIsNone(upgrade._prepared(self.version, self.shared))

    def test_failed_other_version_revokes_unstarted_candidate(self):
        old = self.parent / "old"
        release(old, OLD)
        self.process.return_value = (10, old, upgrade._env(old))
        self.preview()
        other = self.parent / "other"
        release(other, "a" * 40)
        with patch.object(review, "_target", side_effect=ValueError("经验核验失败")):
            with self.assertRaisesRegex(ValueError, "经验核验失败"):
                upgrade.preflight(other, self.shared)
        self.assertEqual(read(self.shared / upgrade.STATE, upgrade.READY)["status"], "checking")
        self.process.return_value = None
        with self.assertRaisesRegex(ValueError, "完整预检许可"):
            self.switch()
        self.assertFalse(self.cfg.exists())

    def test_busy_instance_lock_does_not_cancel_other_version(self):
        from tools import deployment_guard as guard

        self.preview()
        other = self.parent / "other"
        release(other, "a" * 40)
        before = upgrade._prepared(self.version, self.shared)
        with guard.locked(self.shared / ".aitc-start.lock"), patch.object(guard.subprocess, "run") as run:
            with self.assertRaises(BlockingIOError):
                guard.launch("preflight", other)
            run.assert_not_called()
        self.assertEqual(upgrade._prepared(self.version, self.shared), before)

    def test_other_version_env_failure_revokes_prior_candidate(self):
        from tools import deployment_guard as guard

        self.preview()
        other = self.parent / "other"
        release(other, "a" * 40)
        with patch.object(guard, "check", return_value=None), patch.object(
                guard.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "ensure")):
            with self.assertRaises(subprocess.CalledProcessError):
                guard.launch("preflight", other)
        self.assertIsNone(upgrade._prepared(self.version, self.shared))

    def test_live_experience_override_does_not_match_current(self):
        old = self.parent / "old"
        release(old, OLD)
        env = dict(upgrade._env(old), AITC_EXPERIENCE_RUNTIME_TABLE="unrelated/table.json")
        self.process.return_value = (10, old, env)
        with self.assertRaisesRegex(ValueError, "实际经验路径"):
            self.preview()
        self.assertFalse((self.version / upgrade.PLAN).exists())

    def test_candidate_experience_requires_all_writer_paths(self):
        old = self.parent / "old"
        release(old, OLD)
        work = self.shared / "experience_reviews/E2"
        pool = work / "candidate"
        write(work, "review.json", {})
        write(pool, review.MANIFEST, {})
        (self.shared / review.ACTIVE).write_text("E2")
        env = {key: str(path) for key, path in review._paths(pool).items()}
        del env["AITC_FLOW_ALLOCATOR_SHADOW_TABLE"]
        self.process.return_value = (10, old, dict(upgrade._env(old), **env))
        with self.assertRaisesRegex(ValueError, "AITC_FLOW_ALLOCATOR_SHADOW_TABLE"):
            self.preview()
        self.assertFalse(self.cfg.exists())

    def test_replacing_shared_config_tree_is_not_hot_update(self):
        self.preview()
        self.switch()
        self.preview()
        prior = self.shared / "kept"
        self.cfg.rename(prior)
        shutil.copytree(prior, self.cfg)
        with self.assertRaisesRegex(ValueError, "配置来源目录"):
            self.switch()
        self.assertEqual(read(self.cfg, ROAD), read(prior, ROAD))

    def test_selected_pool_identity_survives_name_reuse(self):
        old = self.parent / "old"
        release(old, OLD)
        self.process.return_value = (10, old, upgrade._env(old))
        pool = self.shared / "experience_reviews/E2/candidate"
        pool.mkdir(parents=True)
        with patch.object(review, "_target", return_value=pool):
            self.preview()
            self.process.return_value = None
            pool.rename(pool.with_name("original"))
            pool.mkdir()
            with self.assertRaisesRegex(ValueError, "经验选择"):
                self.switch()
        self.assertFalse(self.cfg.exists())

    def test_change_to_effective_config_path_after_preview_is_blocked(self):
        self.preview()
        with patch.dict(os.environ, {"AITC_ROAD_INFO_PATH": str(self.version / ROAD)}):
            with self.assertRaisesRegex(ValueError, "AITC_ROAD_INFO_PATH"):
                self.switch()
        self.assertFalse(self.cfg.exists())

    def test_active_restart_ignores_missing_previous_after_commit(self):
        old = self.parent / "old"
        release(old, OLD)
        self.process.return_value = (10, old, upgrade._env(old))
        self.preview()
        self.process.return_value = None
        self.switch()
        old.rename(self.parent / "preserved")
        (self.version / upgrade.PLAN).unlink()
        write(self.cfg, ROAD, {"current": {}})
        self.switch()
        self.assertEqual(read(self.cfg, ROAD), {"current": {}})

    def test_first_record_and_between_directory_renames(self):
        old = self.parent / "old"
        release(old, OLD)
        self.process.return_value = (10, old, upgrade._env(old))
        shutil.copytree(old / "lib", self.cfg / "lib")
        write(self.cfg, "intersection_result_config.json", {})
        self.preview()
        write(old, ROAD, {"post-preview": {}})
        self.process.return_value = None
        with patch.object(upgrade, "_save", side_effect=OSError("before journal")), self.assertRaises(OSError):
            self.switch()
        self.assertIsNone(upgrade._journal(self.shared))
        self.assertEqual(read(self.cfg, ROAD), {})
        rename = Path.rename
        def fail_second(path, dest):
            if dest == self.cfg:
                raise OSError("second rename")
            return rename(path, dest)
        with patch.object(Path, "rename", fail_second), self.assertRaisesRegex(OSError, "second rename"):
            self.switch()
        event = upgrade._journal(self.shared)
        self.assertEqual(event["step"], "replace_config")
        self.assertFalse(self.cfg.exists())
        self.assertEqual(read(Path(event["saved"]), ROAD), {})
        (self.version / upgrade.PLAN).unlink()
        self.switch()
        self.assertEqual(read(self.cfg, ROAD), {"post-preview": {}})
        self.assertEqual(read(Path(event["saved"]), ROAD), {})

    def test_resume_committed_changes_without_reseeding_after_handover(self):
        write(self.version, CODE, {"template": 1})
        self.preview()
        upgrade.handover(self.version, self.shared)
        (self.cfg / CODE).unlink()
        write(self.cfg, ROAD, {"http": {}})
        config_store.snapshot(self.cfg, self.shared, "http:road")
        write(self.version, ROAD, {"other": {}})
        with self.assertRaisesRegex(ValueError, "旧配置"):
            self.switch()
        write(self.version, ROAD, {})
        write(self.cfg, ROAD, {"unexpected": {}})
        with self.assertRaisesRegex(ValueError, "已提交版本"):
            self.switch()
        self.assertEqual(read(self.cfg, ROAD), {"unexpected": {}})
        write(self.cfg, ROAD, {"http": {}})
        self.switch()
        self.assertEqual(read(self.cfg, ROAD), {"http": {}})
        self.assertFalse((self.cfg / CODE).exists())

    def test_recovery_also_checks_matching_original_bytes_against_latest_revision(self):
        self.preview()
        upgrade.handover(self.version, self.shared)
        saved = (self.cfg / ROAD).read_bytes()
        write(self.cfg, ROAD, {"http": {}})
        config_store.snapshot(self.cfg, self.shared, "http:road")
        active = read(self.shared, "config_versions/active.json")
        (self.cfg / ROAD).write_bytes(saved)
        with self.assertRaisesRegex(ValueError, "已提交版本"):
            self.switch()
        self.assertEqual(read(self.shared, "config_versions/active.json"), active)
        write(self.cfg, ROAD, {"http": {}})
        previous = self.shared / "held"
        self.cfg.rename(previous)
        shutil.copytree(previous, self.cfg)
        with self.assertRaisesRegex(ValueError, "目录身份"):
            self.switch()
        self.assertEqual(read(self.shared, "config_versions/active.json"), active)

    def test_launch_failures_only_stop_this_child_and_allow_retry(self):
        from types import SimpleNamespace
        from contextlib import ExitStack

        self.preview()
        settings = SimpleNamespace(http_host="127.0.0.1", http_port=1)
        (self.version / "tools/export_daily.sh").write_text("exit 0")
        log = self.version / "AITC.log"
        for step in ("review", "open_log", "spawn", "listen", "road_info", "cross_info", "export_daily", "active"):
            with ExitStack() as stack:
                mock = stack.enter_context
                mock(patch.object(review, "_ports_free"))
                spawn = mock(patch.object(review.subprocess, "Popen"))
                wait = mock(patch.object(review, "_wait_listening"))
                proc = spawn.return_value
                proc.pid, proc.poll.return_value = 789, None
                proc.terminate.side_effect = lambda: setattr(self.process, "return_value", None)
                def listening(*args):
                    self.process.return_value = (789, self.version, dict(os.environ))
                wait.side_effect = OSError(step) if step == "listen" else listening
                http = mock(patch.object(upgrade, "HTTPConnection"))
                reply = http.return_value.getresponse.return_value
                reply.status = 200
                reply.read.side_effect = [b'{}' if name == step else b'{"status":"success","items":{}}'
                                          for name in ("road_info", "cross_info")]
                if step == "review":
                    def target(*args, config_root=None):
                        return self.shared if config_root else self.parent
                    mock(patch.object(review, "_target", side_effect=target))
                elif step == "open_log":
                    log.symlink_to(self.parent / "forbidden")
                    stack.callback(log.unlink)
                elif step == "spawn":
                    spawn.side_effect = OSError(step)
                elif step in ("export_daily", "active"):
                    original = upgrade._write
                    def fail(path, data):
                        if step == "active" and path == self.shared / upgrade.STATE / upgrade.ACTIVE:
                            raise OSError(step)
                        original(path, data)
                        if step == "export_daily" and path == self.shared / "export_daily.sh":
                            raise OSError(step)
                    mock(patch.object(upgrade, "_write", side_effect=fail))
                with self.assertRaises((ValueError, OSError), msg=step):
                    review._launch(self.version, self.shared, self.shared, settings, upgrade=upgrade)
                event = upgrade._journal(self.shared)
                self.assertEqual((event["step"], event["status"]), (step, "failed"))
                self.assertIsNone(upgrade._active(self.shared))
                self.assertFalse((self.shared / "export_daily.sh").exists())
                self.assertFalse((self.parent / "forbidden").exists())
                self.assertEqual(spawn.call_count, int(step not in ("review", "open_log")))
                self.assertEqual(proc.terminate.call_count, int(step not in ("review", "open_log", "spawn")))
        self.switch()

    def test_orphan_experience_marker_before_commit_and_unknown_writer(self):
        old = self.parent / "old"
        release(old, OLD)
        self.process.return_value = (10, old, upgrade._env(old))
        candidate = self.shared / "experience_reviews/test/candidate"
        write(candidate.parent, review.REPORT, {})
        write(candidate, review.MANIFEST, {})
        with patch.object(review, "_target", return_value=candidate):
            self.preview()
            self.process.return_value = None
            event = upgrade.handover(self.version, self.shared)
            event.update(old_pool=str(self.shared), experience_root=str(candidate))
            original = upgrade._write
            def after_marker(path, data):
                original(path, data)
                if path == self.shared / review.ACTIVE:
                    raise OSError("current")
            with patch.object(upgrade, "_write", side_effect=after_marker), self.assertRaisesRegex(OSError, "current"):
                upgrade.finish(self.version, self.shared, event, 321, candidate)
            self.assertEqual(review._source(self.shared), candidate)
            self.process.return_value = (321, self.version, dict(os.environ))
            with self.assertRaisesRegex(ValueError, "写入者"):
                upgrade.start_plan(self.version, self.shared)
            self.assertEqual(review._source(self.shared), candidate)
            self.process.return_value = None
            upgrade.start_plan(self.version, self.shared)
            self.assertEqual(review._source(self.shared), self.shared)
            self.assertTrue((candidate / review.MANIFEST).exists())

    def test_error_after_active_replace_does_not_stop_registered_child(self):
        self.preview()
        original = upgrade._write
        def late_error(path, data):
            original(path, data)
            if path == self.shared / upgrade.STATE / upgrade.ACTIVE:
                raise OSError("after replace")
        with patch.object(upgrade, "_write", side_effect=late_error), patch.object(review, "_ports_free"), \
                patch.object(review, "_wait_listening"), patch.object(upgrade, "check_child"), \
                patch.object(review.subprocess, "Popen") as spawn:
            spawn.return_value.pid = 789
            spawn.return_value.poll.return_value = None
            with self.assertRaisesRegex(RuntimeError, "已写入"):
                review._launch(self.version, self.shared, self.shared, None, upgrade=upgrade)
            spawn.return_value.terminate.assert_not_called()
        active = upgrade._active(self.shared)
        self.assertEqual(active["pid"], 789)
        self.assertEqual(active["service_uid"], os.geteuid())
        self.assertTrue(upgrade._committed(upgrade._journal(self.shared), active))

    def test_stop_timeout_blocks_retry_and_never_kills_by_saved_pid(self):
        self.preview()
        with patch.object(review, "_ports_free"), patch.object(review, "_wait_listening", side_effect=OSError), \
                patch.object(review.subprocess, "Popen") as spawn:
            proc = spawn.return_value
            proc.pid, proc.poll.return_value = 789, None
            proc.wait.side_effect = subprocess.TimeoutExpired("synthetic", 10)
            with self.assertRaisesRegex(RuntimeError, "未确认退出"):
                review._launch(self.version, self.shared, self.shared, None, upgrade=upgrade)
            self.assertEqual(upgrade._journal(self.shared)["pid"], 789)
            self.process.return_value = (789, self.version, dict(os.environ))
            with self.assertRaisesRegex(ValueError, "第二个"):
                review._launch(self.version, self.shared, self.shared, None, upgrade=upgrade)
            proc.terminate.assert_called_once()
            proc.kill.assert_not_called()
            spawn.assert_called_once()
        self.assertIsNone(upgrade._active(self.shared))

    def test_external_switch_back_does_not_authorize_legacy_downgrade(self):
        self.preview()
        self.switch()
        original = self.version
        self.version = self.parent / "next"
        release(self.version, "d" * 40)
        self.preview()
        self.switch()
        write(self.cfg, ROAD, {"latest": {}})
        self.version = original
        self.preview()
        self.switch()
        self.assertEqual(read(self.cfg, ROAD), {"latest": {}})
        old = self.parent / "legacy"
        release(old, OLD)
        with patch.object(config_store, "checked_publication", return_value={}):
            with self.assertRaisesRegex(ValueError, "有损回退"):
                upgrade.legacy_copy(self.version, self.shared, old)
        self.assertFalse((self.shared / upgrade.STATE / "legacy.json").exists())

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
import sys
assert sys.flags.no_user_site and not {"PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE"} & os.environ.keys()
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
        # 父进程已用 -I，真正的子进程也不能回到旧解释器或用户安装源。
        clean.update(PYTHONHOME=str(old / "gone"), PYTHONPATH=str(old), PYTHONUSERBASE=str(old))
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
