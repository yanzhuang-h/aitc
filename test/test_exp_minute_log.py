"""EXP 仅是兼容输出。以实际 TCP 和真实写入边界核对关闭与恢复。"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from app.config import RuntimeSettings
from datahub.output_store import FileRuntimeOutputStore
from test.fixtures.v2_acceptance import acceptance_application, broadcast_results, tcp_channel
from test.fixtures.v2_baseline_controller import isolated_runtime
from test.integration import test_v2_acceptance as acceptance
from test.integration.test_decision_tracing import records


def enabled(value):
    env = {} if value is None else {"AITC_EXP_MINUTE_LOG_ENABLED": value}
    with patch.dict(os.environ, env, clear=True), patch("app.config._load_dotenv"):
        return RuntimeSettings.from_environment(core_only=True).exp_minute_log_enabled


class ExpMinuteTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def test_disabled_skips_only_exp_and_rejects_invalid_setting(self):
        self.assertTrue(enabled(None))
        self.assertTrue(enabled("on"))
        with self.assertRaisesRegex(ValueError, "AITC_EXP_MINUTE_LOG_ENABLED"):
            enabled("maybe")
        store = FileRuntimeOutputStore(self.root, exp_minute_log_enabled=enabled("off"))
        for data in ({}, {"trial": 1}):
            self.assertIsNone(store.write_experience(data, "100"))
        self.assertFalse((self.root / "EXP").exists())
        for kind in ("flow", "extend", "queue", "send", "flow_pre", "queue_pre"):
            self.assertTrue(store.write(kind, {"sample": 1}).is_file())

    def test_restart_same_minute_overwrite_then_preserve_and_resume_across_midnight(self):
        with patch("datahub.output_store.datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 29, 23, 59)
            store = FileRuntimeOutputStore(self.root)
            path = store.write_experience({"v": 1}, "100")
            self.assertEqual(path, store.write_experience({}, "100"))
            self.assertEqual(path.name, "EXP_2026-12-29-23-59.json")
            self.assertEqual(json.loads(path.read_bytes()), {"EXP": {}})
            paused = FileRuntimeOutputStore(self.root, exp_minute_log_enabled=False)
            paused.write_experience({"v": 2}, "100")
            clock.now.return_value = datetime(2026, 12, 30)
            paused.write_experience({}, "100")
            self.assertEqual(list(path.parent.iterdir()), [path])
            new = FileRuntimeOutputStore(self.root).write_experience({"v": 3}, "100")
            self.assertEqual(new.name, "EXP_2026-12-30-00-00.json")
            self.assertEqual(json.loads(new.read_bytes()), {"EXP": {"v": 3}})
            self.assertEqual(json.loads(path.read_bytes()), {"EXP": {}})

    def test_concurrent_roads_and_write_permission_error(self):
        roads = [str(i) for i in range(24)]
        for mode in (False, True):
            store = FileRuntimeOutputStore(self.root, exp_minute_log_enabled=mode)
            with ThreadPoolExecutor(6) as pool:
                paths = list(pool.map(lambda r: store.write_experience({"road": r}, r), roads))
            if mode:
                self.assertEqual([json.loads(p.read_bytes())["EXP"]["road"] for p in paths], roads)
                self.assertEqual([p.parent.name for p in paths], roads)
            else:
                self.assertFalse(any(paths))
                self.assertFalse((self.root / "EXP").exists())
        with patch.object(Path, "open", side_effect=PermissionError("read-only")) as write:
            with self.assertRaises(PermissionError):
                store.write_experience({}, "100")
            FileRuntimeOutputStore(self.root, exp_minute_log_enabled=False).write_experience({}, "100")
            write.assert_called_once()

    def _round(self, flag):
        mode = enabled(flag)
        with (isolated_runtime(), acceptance_application(exp_minute_log_enabled=mode) as (app, logger),
              tcp_channel(app) as client):
            acceptance.V2AcceptanceTest().feed(app, client)
            pipeline = app.decision_pipeline
            writer = pipeline.writer
            sender = app.tcp_server.result_sender
            with (patch.object(writer, "write_experience", wraps=writer.write_experience) as output,
                  patch.object(pipeline, "coordinate", wraps=pipeline.coordinate) as coordinate,
                  patch.object(sender, "frame_allowed", wraps=sender.frame_allowed) as allowed):
                result = pipeline.run_once()
                frames, received = broadcast_results(app, client, len(result))
            stored, batch = pipeline.result_warehouse.snapshot_with_batch()
            self.assertEqual(received, stored)
            self.assertEqual(stored, result)
            self.assertEqual(len(frames), 168)
            self.assertEqual([call.args for call in allowed.call_args_list], [(r, batch) for r in result])
            coordinate.assert_called_once()
            self.assertEqual(output.call_count, 235)
            self.assertEqual(sum(c.args[0] == {} for c in output.call_args_list), 123)
            directory = writer.store.root / "EXP"
            self.assertEqual(directory.exists(), mode)
            self.assertEqual(len(list(directory.glob("*/*.json"))), output.call_count if mode else 0)
            keys = ("intersection_id", "candidate_signal_plan", "final_signal_plan", "safety_report", "fallback_reason")
            trace = records(logger)
            self.assertEqual(len(trace), 235)
            self.assertTrue(all(r["batch_id"] == batch and not r["llm_participated"] for r in trace))
            return (deepcopy([c.args for c in output.call_args_list]), deepcopy(coordinate.call_args.args[:2]),
                    [[row[k] for k in keys] for row in trace], stored, frames)

    def test_exp_switch_preserves_coordination_safety_permissions_and_wire_bytes(self):
        baseline = self._round(None)
        self.assertEqual(self._round("0"), baseline)
        self.assertEqual(self._round("1"), baseline)
