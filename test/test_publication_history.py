"""隔离发布记录的不变量。仅模拟受托发布，不接收任意 HTTP 注册。"""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from app import config_store as store, paths
from test import day_fixture, test_replay_day
from test.test_daily_sources import _snapshot
from tools import config_upgrade


def publication(rev, controls):
    return dict(revision=rev, controls=controls, schedule_ids={}, zero_ids=[], fingerprints={}, expires_at=None)


class PublicationHistoryTests(TestCase):
    def test_restart_rollback_and_damage(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        config = root / "config"
        for name in store.REQUIRED:
            path = config / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("[]" if name == "lib/floating_value.json" else "{}")
        self.enterContext(patch.dict(os.environ, AITC_CONFIG_ROOT=str(config)))
        self.enterContext(patch.object(paths, "DATA_ROOT", root))
        store.snapshot(config, root, "install")
        self.assertIsNone(store.checked_publication(root))
        first = publication(1, ["1700125"])
        revoked = publication(2, [])
        store.save_publication(first)
        before = store.current_id()
        with patch.object(store, "_record", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                store.save_publication(revoked)
        self.assertEqual(store.checked_publication(root), first)
        store.save_publication(revoked)
        after = store.current_id()
        self.assertNotEqual(before, after)
        self.assertEqual(store.checked_publication(root), revoked)
        with self.assertRaises(ValueError):
            store.save_publication(first)
        store.snapshot(config, root, "upgrade:handover")
        self.assertEqual(store.current_id(), after)
        self.assertEqual(store.checked_publication(root), revoked)
        with (patch.object(config_upgrade, "_active", return_value={"directory": "new", "release": "new"}),
              patch.object(config_upgrade, "_release", return_value="new"),
              patch.object(config_upgrade, "running", return_value=False),
              self.assertRaisesRegex(ValueError, "接管")):
            config_upgrade.legacy_copy(root / "new", root, root / "old")
        path = root / store.PUBLICATION
        path.write_text("{}")
        with self.assertRaises(ValueError):
            store.checked_publication(root)
        path.unlink()
        with self.assertRaises(ValueError):
            store.checked_publication(root)

    def test_removed_schedule_stays_strict_after_restart(self):
        from types import SimpleNamespace
        from datahub.result_warehouse import ResultWarehouse
        from lib.platform_registration import build_registry
        from runtime.registration import RoadAdmission

        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        config = root / "config"
        target, other = "1700035", "1700452"
        controls = [target, other]
        template = SimpleNamespace(road_registry=build_registry(controls, controls, {}, {}, {}, {}, {}, {}))
        cross = {r: {"phase": {"11": "LR", "12": "UD"}, "Cycle": [[11, 12]], "jtll_ddbh": {},
                     "LaneNo": {}} for r in controls}
        states = {r: {"4": {"phase": ["LR", "UD"], "min_pass_time": [20, 20],
                            "max_pass_time": [90, 90]}} for r in controls}
        inputs = {"lib/cross_info.json": cross, "lib/road_info.json": states, "lib/floating_value.json": []}
        for name in store.REQUIRED:
            path = config / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(inputs.get(name, {})))
        table = root / store.CONTROLLER
        table.parent.mkdir(parents=True)
        slot = {"program": "4", "start": "00:00", "end": "24:00", "schedule_id": "2",
                "stage_numbers": ["11", "12"], "phase_times": [48, 35]}
        table.write_text(json.dumps({"roads": {target: [slot]}}))
        self.enterContext(patch.dict(os.environ, AITC_CONFIG_ROOT=str(config)))
        self.enterContext(patch.object(paths, "DATA_ROOT", root))
        self.enterContext(patch.object(paths, "CONTROLLER_TIMETABLE_PATH", table))
        self.enterContext(patch("runtime.registration._paths", return_value=(
            config / "lib/cross_info.json", config / "lib/road_info.json", table,
            config / "intersection_result_config.json")))
        self.enterContext(patch("runtime.registration.get_intersection_result_config", return_value={}))
        store.snapshot(config, root, "install")

        live = RoadAdmission(template, ResultWarehouse())
        self.assertTrue(live.publish(1, controls, schedule_ids={target: "2"}))
        with live.activate():
            self.assertTrue(live.permits(target, 0))
        # 撤下调度 2 后默认调度 1 暂未到达，原进程会暂停此口，重启和日包装配也须如此。
        self.assertTrue(live.publish(2, controls))
        previous = store.current_id()
        fresh = RoadAdmission(template, ResultWarehouse())
        fresh.restore()
        self.assertEqual(store.current_id(), previous)
        for scope in (live, fresh):
            with scope.activate():
                self.assertFalse(scope.permits(target, 0))
                self.assertIn("调度", scope.active.issues[target])
                self.assertTrue(scope.permits(other, 0))
        self.assertFalse(fresh.publish(2, controls))
        self.assertEqual(store.checked_publication(root)["inherited_strict"], [target])
        with store.transaction("test.timetable"):
            table.write_text(json.dumps({"roads": {target: [{**slot, "schedule_id": "1"}]}}))
        self.assertTrue(fresh.recheck())
        with fresh.activate():
            self.assertTrue(fresh.permits(target, 0))

    def test_revoke_between_check_and_write_also_blocks_late_batch(self):
        import time
        from unittest.mock import Mock
        from runtime.tracing import DecisionTrace
        from test.test_dynamic_admission import dynamic_core, frame, NEW
        from lib.road_groups import TONGZHOU
        from tools.phase5_probe import round_trip

        with dynamic_core() as (app, client, manager, proofs, _):
            manager.publish(1, TONGZHOU | {NEW}, fingerprints=proofs)
            run = round_trip(app, client, 0)
            target = frame(app, NEW)
            self.assertTrue(target)
            batch = run["batch_id"]
            warehouse = app.decision_pipeline.result_warehouse
            previous = warehouse.flow_permission(NEW, batch)
            self.assertEqual(previous["mode"], "reference")
            sender = app.tcp_server.result_sender
            original = sender.select_frame

            def intercept(payload, key):
                selected = original(payload, key)
                self.assertIsNotNone(selected)
                manager.publish(2, TONGZHOU, fingerprints={})
                return selected

            client_stub = Mock()
            with patch.object(sender, "select_frame", side_effect=intercept):
                sender.send_batch([client_stub], [target], batch_id=batch)
            app.probe_rejections += 1
            client_stub.sendall.assert_not_called()
            self.assertIsNone(warehouse.flow_permission(NEW, batch))
            trace = DecisionTrace(intersection_id=NEW, batch_id="inflight", control_policy="test")
            manager.commit_batch([target], {NEW: previous}, "inflight", {NEW: trace})
            app.probe_direct_commits = 1
            self.assertEqual(app.probe_counts[0].call_args.kwargs["batch_id"], "inflight")
            self.assertEqual(trace.status, "withheld")
            self.assertFalse(warehouse.snapshot())
            manager.publish(3, TONGZHOU | {NEW}, fingerprints=proofs)
            self.assertFalse(manager.permits(NEW, time.time()))
            self.assertIsNone(original(target, batch))


class PublicationReplayTests(TestCase):
    setUp = test_replay_day.ReplayDay.setUp
    execute = test_replay_day.ReplayDay.execute

    def test_day_obeys_old_scope_and_revoke(self):
        revisions = iter([publication(1, ["1700125"]), publication(2, [])])

        def include(shared, kind, files):
            if kind == day_fixture.sources.CONFIG:
                files[store.PUBLICATION] = dict(schema=1, accepted_ns=1, publication=next(revisions))
            return _snapshot(shared, kind, files)

        with patch.object(day_fixture, "_snapshot", side_effect=include):
            day_fixture.make_day(self.base, self.day, change=True)
        result = self.execute("changes", "--start", "08:00", "--end", "08:01")
        self.assertFalse(result["actual_send_attempted"])
        self.assertEqual(len(result["segments"]), 2)
        before, after = (json.loads((self.path / "changes" / f"{n:04d}/replay/batch_evidence.jsonl").read_bytes())
                         for n in (1, 2))
        self.assertTrue(before["roads"]["1700125"]["send_allowed"])
        self.assertNotIn("1700125", after["roads"])
        self.assertTrue(after["roads"]["1300271"]["send_allowed"])
        self.assertEqual(len(before["roads"]), len(after["roads"]) + 1)
