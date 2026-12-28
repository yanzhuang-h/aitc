"""隔离实例的权限回归。服务发现用替身，文件、轮转、交接和日包使用实际入口。"""
from contextlib import closing
import fcntl
from itertools import count
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
from tempfile import TemporaryDirectory
import time
from datetime import datetime, timedelta
from unittest import TestCase
from unittest.mock import patch

from app import config_store, paths, run_history
from lib.data_ANS.experience_pool import pool_update_lock
from test.test_config_upgrade import OLD, ROAD, read, release, write
from test.test_daily_export import prepare
from test.test_daily_logs import seed_logs
from tools import config_upgrade as upgrade, daily_export, deployment_guard as guard, experience_review as review


class DeploymentLifecycle(TestCase):
    def setUp(self):
        self.addCleanup(time.tzset)
        self.addCleanup(os.umask, os.umask(0o077))
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.parent = self.base / "TLSserver"
        self.shared = self.parent / "shared"
        self.cfg = self.shared / "config"
        self.shared.mkdir(parents=True)
        self.old = self.parent / "AITC-V3.0.1221.0"
        self.first = self.parent / "AITC-V3.0.test1"
        release(self.old, OLD)
        release(self.first, "b" * 40)
        self.enterContext(patch.dict(os.environ, {
            "AITC_CONFIG_ROOT": str(self.cfg), "AITC_DATA_ROOT": str(self.shared), "TZ": "Asia/Shanghai",
        }, clear=True))
        time.tzset()
        self.writer = self.enterContext(patch.object(upgrade, "running", return_value=(
            101, self.old, upgrade._env(self.old)
        )))

    def test_deploy_rejects_unsafe_writers_before_environment_preparation(self):
        # 即使误放行也只落哨兵，绝不触发环境安装、下载或服务切换。
        marker = self.first / "unexpected"
        (self.first / "tools/update_env.sh").write_text("touch unexpected\nexit 89\n")
        for rel in ("experience_history", "experience_history/events.jsonl",
                    "experience_pool/online_experience_samples.json.lock",
                    "experience_pool/online_experience.json.lock"):
            with self.subTest(relative=rel, guard="relative"):
                path = self.shared / rel
                if path.suffix:
                    path.parent.mkdir(exist_ok=True)
                    path.write_bytes(b"keep")
                    path.chmod(0o666)
                else:
                    path.mkdir()
                    path.chmod(0o777)
                result = subprocess.run(["/bin/bash", "tools/deploy.sh"], cwd=self.first, env={"PATH": os.defpath},
                                        capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(path.name, result.stderr)
                self.assertIn("可写", result.stderr)
                self.assertFalse(marker.exists())
                self.assertFalse((self.first / guard.ATTEMPT).exists())
                self.assertFalse((self.first / ".aitc-maintenance.lock").exists())
                self.assertEqual(path.stat().st_mode & 0o777, 0o666 if path.suffix else 0o777)
                if path.suffix:
                    self.assertEqual(path.read_bytes(), b"keep")
                path.chmod(0o600 if path.suffix else 0o700)

    def test_cutover_rechecks_history_and_locks_without_creating_them(self):
        upgrade.preflight(self.first, self.shared)
        self.writer.return_value = None
        for name in ("experience_history/events.jsonl", "experience_pool/online_experience.json.lock"):
            with self.subTest(name=name, guard="name"):
                entry = self.shared / name
                self.assertFalse(entry.exists())
                entry.parent.mkdir(exist_ok=True)
                entry.symlink_to(self.old / ROAD)
                with self.assertRaisesRegex(ValueError, "链接"):
                    upgrade.handover(self.first, self.shared)
                self.assertFalse(self.cfg.exists())
                self.assertTrue(entry.is_symlink())
                self.assertEqual(read(self.old, ROAD), {})
                entry.unlink()

    def test_checks_selected_and_pending_pool_without_recreating_or_taking_lock(self):
        work = self.shared / "experience_reviews/synthetic"
        write(work, review.REPORT, {})
        pool = work / "candidate"
        lock = pool / "experience_pool/online_experience_samples.json.lock"
        lock.parent.mkdir(parents=True)
        lock.touch()
        lock.chmod(0o666)
        guard.check_migration(self.first, self.shared)  # 未选中的池不影响普通升级。
        (self.first / review.PENDING).write_text(work.name)
        with self.assertRaisesRegex(ValueError, "可写"):
            review._target(self.first, self.shared)
        (self.first / review.PENDING).unlink()
        (self.shared / review.ACTIVE).write_text(work.name)
        with self.assertRaisesRegex(ValueError, "可写"):
            guard.check_migration(self.first, self.shared)
        lock.chmod(0o600)
        with lock.open("a+") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            guard.check_migration(self.first, self.shared)
            self.assertTrue(os.path.samestat(os.fstat(stream.fileno()), lock.stat()))
            with lock.open("a+") as other, self.assertRaises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _rotate(self, handler, version, midnight, day):
        # seed_logs 合成业务文本；把它作为活跃流内容，归档必须由真实的日志处理器创建。
        seed_logs(self.shared, day)
        active = version / "server.log"
        rotated = run_history._run_dir() / f"server.log.{day}"
        data = rotated.read_text()
        rotated.unlink()
        handler.stream.write(data)
        handler.flush()
        previous = active.stat()
        handler.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(name)s - %(message)s"))
        handler.rolloverAt = midnight
        with patch("time.time", return_value=midnight + 1), patch("time.time_ns", return_value=(midnight + 1) * 10**9):
            handler.emit(logging.LogRecord("test", logging.INFO, "", 0, "after-midnight", (), None))
        self.assertTrue(os.path.samestat(previous, rotated.stat()))
        self.assertEqual(rotated.stat().st_nlink, 1)
        self.assertEqual(rotated.read_text(), data)
        self.assertIn("after-midnight", active.read_text())
        self.assertTrue(active.samefile(run_history._run_dir() / "server.log"))
        self.assertEqual(active.stat().st_nlink, 2)
        guard.check_node(active, directory=False)

    def test_two_handovers_midnight_and_daily_export(self):
        day = datetime.now(daily_export.ZONE).date() - timedelta(days=2)
        start = int(datetime.combine(day, datetime.min.time(), daily_export.ZONE).timestamp())
        # 复用日包测试中的最小安装。仅拷入程序和日更夹具，版本、决策日志及快照在本实例创建。
        kit = prepare(self.base / "kit", str(day))
        last = self.parent / "AITC-V3.0.test2"
        shutil.copytree(kit.parent / "demo", last, symlinks=True)
        release(last, "c" * 40)
        (last / ".venv/.aitc-release").write_text(str(last))
        for name in ("experience_pool", "logs_data/experience_pool"):
            shutil.copytree(kit / name, self.shared / name)
        for key, value in (("DATA_ROOT", self.shared), ("CONFIG_ROOT", self.cfg)):
            self.enterContext(patch.object(paths, key, value))
        self.enterContext(patch.object(run_history, "_run", None))
        self.enterContext(patch.object(run_history, "_experience", None))
        os.environ.update({k: str(v) for k, v in review._paths(self.shared).items()})
        write(self.shared, review.TIMETABLE, {"roads": {}})
        revision = None
        evidence = []
        for index, version in enumerate((self.first, last)):
            with patch.object(paths, "PROJECT_ROOT", version), patch(
                "time.time_ns", side_effect=count((start - (2 - index) * 600) * 10**9).__next__
            ):
                upgrade.preflight(version, self.shared)
                self.writer.return_value = None
                event = upgrade.handover(version, self.shared)
                self.writer.return_value = (102 + index, version, dict(os.environ))
                upgrade.finish(version, self.shared, event, 102 + index, self.shared)
                self.assertEqual(upgrade._active(self.shared)["directory"], version.name)
                if not index:
                    with config_store.transaction("http:road_info"):
                        write(self.cfg, ROAD, {"9000001": {}})
                    revision = config_store.current_id()
                else:
                    self.assertEqual(config_store.current_id(), revision)
                    self.assertEqual(read(self.cfg, ROAD), {"9000001": {}})

                table = {"9000001": {"U": {str(30 + index): [0] * 10}}}
                snapshot = f"experience_versions/experience_synthetic_{index}.json"
                with pool_update_lock(self.shared / review.SAMPLES), pool_update_lock(self.shared / review.TABLE):
                    write(self.shared, review.TABLE, table)
                    write(self.shared, snapshot, table)
                    write(self.shared, review.MANIFEST, {
                        "runtime_path": str(self.shared / review.TABLE), "release_id": str(index),
                        "version_path": str(self.shared / snapshot), "active_sha256": review._canonical_hash(table),
                    })
                guard.check_migration(version, self.shared)
                with closing(run_history.log_handler()) as handler:
                    run_history.record()
                    boot = run_history._run_dir()
                    evidence.append(run_history.experience_id())
                    self.assertTrue(evidence[-1])
                    if index:
                        self._rotate(handler, version, start + 86400, str(day))
                    with patch("time.time_ns", return_value=(start + (86460 if index else -900)) * 10**9):
                        run_history.record(stopped=True)
                    self.assertIsNotNone(read(boot, "run.json")["stopped_ns"])
        self.assertNotEqual(*evidence)
        command = ["/bin/bash", "shared/export_daily.sh", "--date", str(day)]
        result = subprocess.run(command, cwd=self.parent, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout.splitlines()[0])
        self.assertTrue(report["deliverable"])
        with tarfile.open(report["path"]) as bundle:
            archived = bundle.extractfile(f"server_logs/{boot.name}/server.log.{day}").read()
            self.assertIn(b"aitc.decision_batch", archived)
            self.assertNotIn(b"after-midnight", archived)
            self.assertIn(f"config_versions/{revision}/files/{ROAD}", bundle.getnames())
            self.assertIn(f"experience_history/{evidence[-1]}/files/{review.TABLE}", bundle.getnames())
        for path in [self.shared, *self.shared.rglob("*")]:
            self.assertFalse(path.is_symlink(), path.name)
            self.assertEqual(path.stat().st_uid, os.geteuid(), path.name)
            self.assertFalse(path.stat().st_mode & 0o022, path.name)
