"""平台双实例的配置和日志，不接入采集网络。"""
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, call, patch

from app import config, config_store, paths, run_history
from tools import timing_test_feed as feed


class FeedLaneConfig(TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(TemporaryDirectory())).resolve() / "dev"
        self.config = self.data / "config"
        self.enterContext(patch.dict(os.environ, {"AITC_CONFIG_ROOT": str(self.config)}, clear=True))
        self.enterContext(patch.object(paths, "CONFIG_ROOT", self.config))
        self.enterContext(patch.object(paths, "DATA_ROOT", self.data))

        self.enterContext(patch.object(Path, "cwd", return_value=self.data / "work"))
        self.dotenv = self.enterContext(patch.object(config, "_load_dotenv"))
        self.capture = self.data.parent / "bench/capture/live"

    def prepare(self, lane="dev"):
        return feed.prepare_lane(lane, self.capture, self.capture / "positions" / lane / "cursor.json")

    def test_legacy_entry_does_not_require_history(self):
        os.environ.pop("AITC_CONFIG_ROOT")
        self.assertIsNone(self.prepare())
        self.assertFalse(self.data.exists())

    def test_reject_other_lane_before_writing(self):
        with self.assertRaises(ValueError):
            self.prepare("run")
        with self.assertRaisesRegex(ValueError, "游标"):
            feed.prepare_lane("dev", self.capture, self.capture / "positions/run/cursor.json")
        with patch.object(Path, "cwd", return_value=self.data.parent / "run/work"):
            with self.assertRaisesRegex(ValueError, "工作目录"):
                self.prepare()
        for name in ("AITC_RUNTIME_OUTPUT_DIR", "AITC_EXPERIENCE_VERSIONS_DIR", "AITC_EXPERIENCE_RUNTIME_TABLE",
                     "AITC_EXPERIENCE_POOL_STATE_DIR", "AITC_EXPERIENCE_POOL_ARTIFACT_DIR",
                     "AITC_FLOW_ALLOCATOR_SHADOW_LOG_DIR", "AITC_CONTROL_SNAPSHOT_DIR",
                     "AITC_GREEN_WAVE_SHADOW_PATH", "AITC_OPS_MEMORY_DIR", "AITC_DIAGNOSTIC_LOG_DIR"):
            with self.subTest(name=name), patch.dict(os.environ, {name: str(self.data.parent / "run")}):
                with self.assertRaisesRegex(ValueError, name):
                    self.prepare()
        with patch.object(paths, "CONFIG_ROOT", self.data.parent / "run/config"):
            with self.assertRaises(ValueError):
                self.prepare()
        self.assertFalse(self.data.exists())

    def test_check_paths_from_dotenv_before_application_setup(self):
        self.dotenv.side_effect = lambda: os.environ.update(AITC_RUNTIME_DATA_DIR=str(self.data.parent / "run"))
        with self.assertRaisesRegex(ValueError, "AITC_RUNTIME_DATA_DIR"):
            self.prepare()
        self.assertFalse(self.data.exists())

    def test_snapshot_on_first_boot_reuse_on_restart_refuse_drift(self):
        for name in config_store.REQUIRED:
            path = self.config / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("[]" if "floating" in name else "{}")
        self.assertIs(self.prepare(), run_history)
        pointer = self.data / "config_versions/active.json"
        initial = pointer.read_bytes()
        self.prepare()
        self.assertEqual(initial, pointer.read_bytes())
        cross = self.config / "lib/cross_info.json"
        cross.write_text('{"1":{}}')
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(initial, pointer.read_bytes())
        self.assertEqual(cross.read_text(), '{"1":{}}')

    def test_bound_boot_and_stop_even_on_application_error(self):
        history = Mock()
        runtime = Mock()
        runtime.create_application.return_value.run.side_effect = RuntimeError("stop")
        self.enterContext(patch.dict(sys.modules, {"Server_AITC": Mock(), "runtime": runtime}))
        self.enterContext(patch.object(sys, "path", list(sys.path)))
        self.enterContext(patch.object(sys, "argv", ["feed", "--source", ".", "--capture", ".", "--state", "x"]))
        self.enterContext(patch.object(feed, "prepare_lane", return_value=history))
        self.enterContext(patch.object(feed.signal, "signal"))
        self.enterContext(patch.object(feed.threading, "Thread"))
        with self.assertRaisesRegex(RuntimeError, "stop"):
            feed.main()
        self.assertEqual(history.record.call_args_list, [call(), call(stopped=True)])
