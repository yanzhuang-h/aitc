from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tools import config_upgrade, daily_export
from test.test_daily_sources import seed_sources
from test.test_daily_logs import seed_logs


def prepare(parent, day):
    shared = parent / "shared"
    seed_sources(shared, day)
    seed_logs(shared, day)
    release = parent / "demo"
    (release / "tools").mkdir(parents=True)
    for name in ("export_daily.sh", "daily_export.py", "daily_sources.py", "daily_logs.py", "deployment_guard.py"):
        shutil.copyfile(daily_export.ROOT / "tools" / name, release / "tools" / name)
    (release / "app").mkdir()
    (release / "infra").mkdir()
    for module in ("infra/send_evidence", "app/__init__", "app/config_store"):
        for src in (daily_export.ROOT / module).parent.glob(Path(module).name + ".*"):
            if src.suffix in (".py", ".so"):
                shutil.copyfile(src, release / src.relative_to(daily_export.ROOT))
    (release / ".venv/bin").mkdir(parents=True)
    (release / ".venv/bin/python").symlink_to(sys.executable)
    (release / ".venv/.aitc-release").write_text(str(release))
    (shared / ".aitc-upgrade").mkdir()
    (shared / ".aitc-upgrade/active.json").write_text('{"directory":"demo"}')
    (shared / "export_daily.sh").write_bytes(config_upgrade._LAUNCHER)
    return shared


class DailyExport(TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(TemporaryDirectory())) / 'home/user/Server_AITC/TLSserver'
        self.day = str(datetime.now(daily_export.ZONE).date() - timedelta(days=1))
        self.shared = prepare(self.parent, self.day)

    def run_export(self, *args, code=0):
        proc = subprocess.run(["bash", str(self.shared / "export_daily.sh"), *args],
                              cwd=self.parent, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
        return json.loads(proc.stdout.splitlines()[0])

    def test_launcher_rejects_unsafe_paths_before_loading_environment(self):
        release = self.parent / "demo"
        python = release / ".venv/bin/python"
        python.unlink()
        marker = release / ".venv/.aitc-release"
        python.write_text("#!/bin/sh\ntouch accessed\n")
        python.chmod(0o700)
        active = self.shared / ".aitc-upgrade/active.json"
        for case, path in (("state", active.parent), ("entry", release / "tools/export_daily.sh"),
                           ("venv", python.parent), ("uid", active), ("marker", marker)):
            with self.subTest(guard=case):
                mode = path.stat().st_mode
                if case == "uid":
                    active.write_text('{"directory":"demo","service_uid":-1}')
                elif case == "marker":
                    marker.write_text("previous")
                else:
                    path.chmod(0o775)
                result = subprocess.run(["/bin/bash", self.shared / "export_daily.sh", "--check"],
                                        cwd=self.parent, capture_output=True, timeout=10)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((release / "accessed").exists())
                self.assertFalse((release / ".aitc-maintenance.lock").exists())
                self.assertFalse((self.shared / "daily_exports").exists())
                path.chmod(mode)
                active.write_text('{"directory":"demo"}')
                marker.write_text(str(release))

    def test_daily_uses_system_bootstrap_without_path_or_pythonpath_imports(self):
        bait = self.parent / "python3"
        bait.write_text("#!/bin/sh\nexit 91\n")
        bait.chmod(0o700)
        env = {"PATH": f"{self.parent}:{os.defpath}", "PYTHONPATH": str(self.parent),
               "AITC_PYTHON": str(bait)}
        (self.parent / "sitecustomize.py").write_text("raise SystemExit(92)\n")
        with patch.dict(os.environ, env, clear=True):
            self.assertFalse(self.run_export("--check")["deliverable"])
        self.assertFalse((self.shared / "daily_exports").exists())
        self.assertFalse((self.parent / "demo/.aitc-maintenance.lock").exists())

    def test_new_archive_does_not_depend_on_umask(self):
        stage = self.parent / "stage"
        stage.mkdir()
        source = stage / "manifest.json"
        source.write_bytes(b"{}")
        archive = self.parent / "day.tar.gz"
        previous = os.umask(0)
        try:
            daily_export._pack(stage, archive, {source.name: daily_export._hash(source)})
        finally:
            os.umask(previous)
        self.assertEqual(archive.stat().st_mode & 0o777, 0o600)

    def test_existing_read_only_default_acl_keeps_new_archive_private(self):
        import struct

        folder = self.shared / "daily_exports"
        folder.mkdir(mode=0o700)
        acl = struct.pack("<I", 2) + b"".join(
            struct.pack("<HHI", tag, bits, 0xFFFFFFFF) for tag, bits in ((1, 7), (4, 5), (32, 5)))
        os.setxattr(folder, "system.posix_acl_default", acl)
        day = self.run_export()
        self.assertEqual(Path(day["path"]).stat().st_mode & 0o777, 0o600)
        self.assertTrue(self.run_export()["reused"])

    def test_one_archive_read_only_receipt_preserves_private_source(self):
        result = self.run_export()
        path = self.shared / "daily_exports" / f"{self.day}.tar.gz"
        self.assertTrue(result["deliverable"])
        self.assertEqual(result["path"], str(path))
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        before = path.stat()
        self.assertEqual((before.st_uid, before.st_mode & 0o777, before.st_nlink), (os.geteuid(), 0o600, 1))
        # 只传本次日包的只读描述符，接收方独立计算摘要。异账号访问另做受控专项。
        with path.open("rb") as src:
            read = subprocess.run([sys.executable, "-I", "-B", "-S", "-c",
                                   "import hashlib,sys; print(hashlib.file_digest(sys.stdin.buffer,'sha256').hexdigest())"],
                                  stdin=src, capture_output=True, check=True, timeout=30)
        self.assertEqual(read.stdout.decode().strip(), result["sha256"])
        after = path.stat()
        self.assertTrue(os.path.samestat(before, after))
        self.assertEqual(before.st_ctime_ns, after.st_ctime_ns)

    def test_one_command_retry_and_missing_core_log(self):
        self.assertFalse(self.run_export("--check")["deliverable"])
        self.assertFalse((self.shared/"daily_exports").exists())
        day = self.run_export()
        self.assertTrue(day["deliverable"])
        self.assertEqual(day["day"], self.day)
        with tarfile.open(day["path"]) as archive:
            self.assertIn("manifest.json", archive.getnames())
            self.assertIn("SHA256SUMS", archive.getnames())
        again = self.run_export("--date", self.day)
        self.assertTrue(again["reused"])
        self.assertEqual(day["sha256"], again["sha256"])
        (self.shared / "logs_data/flow" / (self.day + "_flow.txt")).unlink()
        partial = self.run_export("--date", self.day, "--check", code=2)
        self.assertFalse(partial["deliverable"])
        with self.assertRaisesRegex(ValueError, "完整包已保留"):
            daily_export.export(self.shared, self.day)
        self.assertEqual(daily_export._hash(Path(day["path"])), day["sha256"])

    def test_interleaved_roads_are_retained_without_hiding_local_clock_regression(self):
        logs = self.shared / "logs_data"
        ext = logs / "extend" / f"{self.day}_extend.txt"
        shadow = logs / "shadow" / f"flow_time_allocator_{self.day}.jsonl"
        rows = ext.read_bytes().splitlines(keepends=True)
        earlier = dict(json.loads(rows[1]), interId="9000002")
        earlier["AITC_SYS_TS"] -= 1
        rows.insert(2, json.dumps(earlier).encode() + b"\n")
        ext.write_bytes(b"".join(rows))
        other = shadow.read_bytes().splitlines(keepends=True)
        sibling = dict(json.loads(other[1]), road_id="9000002")
        sibling["observed_at"] = json.loads(other[0])["observed_at"]
        other.insert(2, json.dumps(sibling).encode() + b"\n")
        shadow.write_bytes(b"".join(other))
        result = self.run_export()
        self.assertTrue(result["deliverable"])
        self.assertEqual(len(result["warnings"]), 2)
        with tarfile.open(result["path"]) as archive:
            for path in (ext, shadow):
                self.assertEqual(archive.extractfile(path.name).read(), path.read_bytes())
        # 同一路口回退，哪怕隔了一条其他路口记录也不能漏报。
        rows.insert(3, json.dumps(dict(earlier, interId="9000001")).encode() + b"\n")
        ext.write_bytes(b"".join(rows))
        sibling["batch_id"] = json.loads(other[0])["batch_id"]
        other[2] = json.dumps(sibling).encode() + b"\n"
        shadow.write_bytes(b"".join(other))
        failed = self.run_export("--check", code=2)
        self.assertFalse(failed["deliverable"])
        for path in (ext, shadow):
            self.assertTrue(any(path.name in gap and "逆序" in gap for gap in failed["gaps"]))

    def test_missing_previous_learning_is_advisory_only(self):
        source = str(datetime.fromisoformat(self.day).date() - timedelta(days=1))
        runs = self.shared / "experience_pool/runs"
        (runs / (source + ".json")).unlink()
        (runs / (self.day + ".json")).write_text(json.dumps({"source_date": self.day}))
        result = self.run_export()
        self.assertEqual((result["day"], result["status"], result["gaps"]), (self.day, "complete", []))
        self.assertTrue(result["deliverable"])
        self.assertIn(source, result["warnings"][0])
        with tarfile.open(result["path"]) as archive:
            manifest = json.load(archive.extractfile("manifest.json"))
            self.assertEqual(manifest["learning"], [])
            self.assertEqual(manifest["learning_source_date"], source)
            self.assertEqual(manifest["warnings"], result["warnings"])
            self.assertFalse(any("experience_pool/runs/" in name for name in archive.getnames()))
            self.assertIn(self.day + "_flow.txt", archive.getnames())
            self.assertTrue(any(n.startswith("experience_history/") for n in archive.getnames()))
        self.assertTrue(self.run_export()["reused"])
        (self.shared / "logs_data/extend" / (self.day + "_extend.txt")).unlink()
        self.assertFalse(self.run_export("--check", code=2)["deliverable"])
        self.assertEqual(daily_export._hash(Path(result["path"])), result["sha256"])

    def test_absent_learning_artifact_is_optional_but_unsafe_data_is_blocked(self):
        next((self.shared / "logs_data/experience_pool/daily").glob("*/observations.json")).unlink()
        result = self.run_export()
        self.assertTrue(result["deliverable"])
        self.assertIn("observations.json", result["warnings"][0])
        samples = self.shared / "experience_pool/online_experience_samples.json"
        samples.write_text('{"password":"hidden-example"}')
        with self.assertRaisesRegex(ValueError, "敏感"):
            daily_export.export(self.shared, self.day)
        self.assertEqual(daily_export._hash(Path(result["path"])), result["sha256"])

    def test_skipped_learning_report_still_passes_through_security_check(self):
        path = next((self.shared / "experience_pool/runs").glob("*.json"))
        record = json.loads(path.read_bytes())
        record.update(status="skipped_missing_source_data", password="hidden-example")
        path.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, "敏感"):
            daily_export.export(self.shared, self.day)
        self.assertFalse(list(self.shared.rglob("*.tar.gz")))

    def test_full_disk_and_interruption_do_not_replace(self):
        original = daily_export.export(self.shared)
        directory = self.shared / "daily_exports"
        with patch.object(daily_export, "_write_manifest", side_effect=OSError(28, "disk full")):
            with self.assertRaises(OSError):
                daily_export.export(self.shared)
        with patch.object(daily_export, "_publish", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                daily_export.export(self.shared)
        self.assertEqual(list(directory.glob(".partial-*")), [])
        self.assertEqual(daily_export._hash(Path(original["path"])), original["sha256"])

    def test_empty_and_nonempty_plate_keep_both_observations(self):
        path = self.shared / "logs_data/flow" / (self.day + "_flow.txt")
        first, second, *rest = path.read_bytes().splitlines()
        data = [dict(json.loads(first), ycsb_cthphm=""), dict(json.loads(second), ycsb_cthphm="TEST_ONLY")]
        path.write_bytes(b"\n".join([json.dumps(v).encode() for v in data] + rest) + b"\n")
        report = self.run_export()
        with tarfile.open(report["path"]) as archive:
            rows = archive.extractfile(path.name).readlines()
            self.assertEqual(len(rows), len(rest) + 2)
            self.assertEqual([json.loads(line)["ycsb_cthphm"] for line in rows[:2]], ["", ""])
        self.assertIn(b"TEST_ONLY", path.read_bytes())

    def test_no_raw_credentials_in_delivery_or_exception(self):
        item = self.shared / "experience_pool/online_experience_samples.json"
        item.write_text('{"password":"hidden-example"}')
        with self.assertRaises(ValueError) as raised:
            daily_export.export(self.shared)
        self.assertNotIn("hidden-example", str(raised.exception))
        self.assertFalse(list(self.shared.rglob("*.tar.gz")))
