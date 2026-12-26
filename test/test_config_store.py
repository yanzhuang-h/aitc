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
