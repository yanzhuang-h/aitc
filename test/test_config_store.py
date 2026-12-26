"""只使用临时镜像验证多文件写入、进程断点与异常文件。"""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from app import config_store as store, paths
from lib import cross_info_functions as cross


class ConfigTransactions(TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.data / "config"
        for name in store.REQUIRED:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("[]" if "floating" in name else "{}")
        self.cross = self.root / "lib/cross_info.json"
        self.code = self.root / "lib/code_config.json"
        self.cross.write_text('{"1": {}, "2": {}}')
        self.code.write_text('{"1": {}}')
        self.enterContext(patch.dict(os.environ, AITC_CONFIG_ROOT=str(self.root)))
        self.enterContext(patch.object(paths, "DATA_ROOT", self.data))
        self.enterContext(patch.object(cross, "CROSS_INFO_PATH", self.cross))
        self.enterContext(patch.object(cross, "CODE_CONFIG_PATH", self.code))
        self.first = store.snapshot(self.root, self.data, "test")

    def test_multi_file_rollback_and_atomic_commit(self):
        write = cross.write_json_object
        def fail(path, data):
            if path == self.code:
                raise OSError("second file failed")
            write(path, data)
        with patch.object(cross, "write_json_object", fail):
            self.assertEqual(cross.delete_cross_info("1")["status"], "error")
        self.assertEqual(store.current_id(), self.first)
        self.assertIn("1", json.loads(self.cross.read_bytes()))
        self.assertTrue(cross.delete_cross_info("1")["saved"])
        self.assertNotEqual(store.current_id(), self.first)
        self.assertEqual(json.loads(self.cross.read_bytes()), {"2": {}})
        self.assertEqual(json.loads(self.code.read_bytes()), {})
        self.assertIn("lib/code_config.json", store.http_changes())
        folder = self.data / "config_versions" / self.first / "files"
        self.assertIn("1", json.loads((folder / "lib/cross_info.json").read_bytes()))

    def test_crash_recovery_requires_exclusive_owner(self):
        journal = self.data / "config_versions/pending.json"
        journal.write_text(json.dumps({"before": self.first}))
        self.cross.write_text("{}")
        with self.assertRaises(RuntimeError), store.read_lock():
            self.fail()
        store.recover(self.root, self.data)
        self.assertIn("1", json.loads(self.cross.read_bytes()))
        self.assertFalse(journal.exists())

    def test_missing_or_drifted_files_never_recreated(self):
        self.code.unlink()
        self.assertFalse(cross.delete_cross_info("1")["saved"])
        self.assertFalse(self.code.exists())
        self.cross.unlink()
        self.assertFalse(cross.delete_cross_info("1")["saved"])
        self.assertFalse(self.cross.exists())

    def test_pointer_failure_before_and_after_replace_restores_event_and_business_files(self):
        history = self.data / "config_versions"
        pointer, events = history / "active.json", history / "events.jsonl"
        files = [self.cross, self.code, pointer, events]
        original = [p.read_bytes() for p in files]
        atomic = store._atomic
        for after in (False, True):
            injected = False

            def fail(path, data):
                nonlocal injected
                if path == pointer and not injected:
                    injected = True
                    if after:
                        atomic(path, data)
                    raise OSError("pointer fsync failed")
                atomic(path, data)

            with self.subTest(after_replace=after), patch.object(store, "_atomic", fail):
                result = cross.delete_cross_info("1")
                self.assertTrue(injected)
                self.assertFalse(result["saved"])
                self.assertEqual(original, [p.read_bytes() for p in files])
                self.assertFalse((history / "pending.json").exists())
        self.assertTrue(cross.delete_cross_info("1")["saved"])
        self.assertEqual(len(events.read_bytes().splitlines()), 2)

    def test_crash_between_event_append_and_pointer_publish(self):
        history = self.data / "config_versions"
        events = history / "events.jsonl"
        committed = events.read_bytes()
        (history / "pending.json").write_text(json.dumps({"before": self.first}))
        self.cross.write_text("{}")
        with events.open("ab") as stream:
            stream.write(b'{"id": "uncommitted"}\n')
        store.recover(self.root, self.data)
        self.assertEqual(events.read_bytes(), committed)
        self.assertIn("1", json.loads(self.cross.read_bytes()))
        self.assertTrue(cross.delete_cross_info("1")["saved"])

    def test_capture_reuses_only_unchanged_files_in_same_transaction(self):
        before = store._capture(self.root, self.data)
        # 生产写入口使用同目录 os.replace，避免同一时钟刻度内就地改写无法由 stat 区分。
        temp = self.cross.with_suffix(".tmp")
        temp.write_text('{"2": {}, "3": {}}')
        os.replace(temp, self.cross)
        with patch.object(Path, "read_bytes", autospec=True, side_effect=Path.read_bytes) as read:
            after = store._capture(self.root, self.data, before=before)
        read.assert_called_once_with(self.cross)
        self.assertNotEqual(before[0], after[0])
        self.assertEqual(after[0], store._capture(self.root, self.data)[0])

    def test_recovery_keeps_committed_event_and_files_if_journal_cleanup_was_interrupted(self):
        history = self.data / "config_versions"
        self.assertTrue(cross.delete_cross_info("1")["saved"])
        latest = store.current_id()
        records = (history / "events.jsonl").read_bytes()
        (history / "pending.json").write_text(json.dumps({"before": self.first}))
        store.recover(self.root, self.data)
        self.assertEqual(store.current_id(), latest)
        self.assertEqual((history / "events.jsonl").read_bytes(), records)
        self.assertNotIn("1", json.loads(self.cross.read_bytes()))
