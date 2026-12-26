"""共享实例的离线同步。所有远端响应均由内存替身提供。"""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError

import phase_check
from app import config_store, paths
from lib import config_api, floating_value, schedule_functions
from lib.nacos_config_sync import (
    NacosConfigSync, NacosControllerTimetableSync, NacosIntersectionResultConfigSync,
    NacosRoadStateSync, NacosTimeScheduleSync,
)
from time_schedule import nacos_schedule_config as schedules


def reply(value):
    return {"content": json.dumps(value)}


def manifest(version=1, roads=("81", "82")):
    return {
        "schema_version": 1,
        "version": version,
        "items": {road: {"data_id": f"time_schedule_{road}.json", "version": version} for road in roads},
    }


def item(road, value=30, weekend=True):
    return {
        "schema_version": 1,
        "cross_id": road,
        "workday": {"8": [value] * 10},
        "weekend": {"8": [value + 1] * 10} if weekend else None,
    }


class ConfigSyncIntegrityTests(TestCase):
    def setUp(self):
        shared = Path(self.enterContext(TemporaryDirectory()))
        self.root = shared / "config"
        self.folder = self.root / "time_schedule/schedule_json"
        self.folder.mkdir(parents=True)
        self.enterContext(patch.object(paths, "DATA_ROOT", shared))
        for name in config_store.REQUIRED:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"[]" if name == "lib/floating_value.json" else b"{}")
        self.enterContext(patch.dict(os.environ, {
            "AITC_CONFIG_ROOT": str(self.root), "AITC_DATA_ROOT": str(shared),
            "NACOS_PASSWORD": "offline-test", "NACOS_SERVER_URL": "http://offline.invalid",
            "NACOS_CHECK_RULES": "false",
        }))
        self.enterContext(patch("urllib.request.urlopen", side_effect=AssertionError("external request")))
        self.enterContext(patch.object(schedule_functions, "SCHEDULE_DIR", self.folder))
        self.meta = self.root / "nacos_sync_state.json"
        self.manifest = self.folder / "time_schedule_manifest.json"
        self.workday = self.folder / "Time_schedule_81.json"
        self.weekend = self.folder / "Time_schedule_weekend_81.json"
        self.docs = {None: reply(manifest()), "time_schedule_81.json": reply(item("81")),
                     "time_schedule_82.json": reply(item("82"))}

    def task(self):
        return NacosTimeScheduleSync(self.folder, self.manifest)

    def poll(self, sync):
        with patch.object(sync, "_get_config", side_effect=lambda data_id=None: self.docs[data_id]):
            return sync.sync_once()

    def files(self):
        return {p.name: p.read_bytes() for p in self.folder.glob("*.json")} | {"state": self.meta.read_bytes()}

    def test_manifest_validation_and_io_failure_commit_nothing(self):
        sync = self.task()
        self.assertTrue(self.poll(sync))
        before = self.files()
        self.docs[None] = reply(manifest(2))
        self.docs["time_schedule_81.json"] = reply(item("81", 42))
        self.docs["time_schedule_82.json"] = reply(item("83"))
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.poll(sync)
        self.assertEqual(before, self.files())
        self.docs["time_schedule_82.json"] = reply(item("82", 46))
        write = schedules._write_json_atomic

        def fail_weekend(data, path):
            if path == self.weekend:
                raise OSError("disk full")
            return write(data, path)

        with patch.object(schedules, "_write_json_atomic", side_effect=fail_weekend):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.poll(sync)
        self.assertEqual(before, self.files())
        self.assertEqual(sync._versions, {"81": 1, "82": 1})
        self.assertTrue(self.poll(sync))
        self.assertEqual(json.loads(self.weekend.read_bytes())["8"][0], 43)
        self.assertFalse(self.poll(self.task()))

    def test_null_weekend_and_removed_item_are_not_deletions(self):
        sync = self.task()
        self.poll(sync)
        before = self.files()
        self.docs[None] = reply(manifest(2, ("81",)))
        self.docs["time_schedule_81.json"] = reply(item("81", 34, weekend=False))
        self.assertTrue(self.poll(sync))
        after = self.files()
        for name in (self.weekend.name, "Time_schedule_82.json", "Time_schedule_weekend_82.json"):
            self.assertEqual(before[name], after[name])
        self.docs[None] = reply(manifest())
        with self.assertRaisesRegex(ValueError, "old manifest"):
            self.poll(sync)
        self.assertEqual(after, self.files())

    def test_http_delete_survives_repeated_poll_and_restart(self):
        sync = self.task()
        self.poll(sync)
        status, result = config_api.handle_config_request(
            "DELETE", "/intersection_schedule/81?day_type=weekend",
        )
        self.assertEqual(status, 200)
        self.assertTrue(result["deleted"])
        self.assertIn("time_schedule/schedule_json/Time_schedule_weekend_81.json", config_store.http_changes())
        for worker in (sync, self.task()):
            with self.assertRaisesRegex(ValueError, "Nacos conflict"):
                self.poll(worker)
            self.assertFalse(self.weekend.exists())
        self.docs[None] = reply(manifest(2))
        with self.assertRaisesRegex(ValueError, "Nacos conflict"):
            self.poll(self.task())
        self.assertFalse(self.weekend.exists())

    def test_first_poll_refuses_http_change_without_an_accepted_revision(self):
        status, result = config_api.handle_config_request(
            "POST", "/intersection_schedule/update",
            {"Cross_id": "81", "schedule": {"8": [99]}},
        )
        self.assertEqual(status, 200)
        self.assertTrue(result["saved"])
        before = self.workday.read_bytes()
        with self.assertRaisesRegex(ValueError, "source=http"):
            self.poll(self.task())
        self.assertEqual(before, self.workday.read_bytes())
        self.assertFalse(self.meta.exists())

    def test_same_revision_checks_both_files_even_after_restart(self):
        self.poll(self.task())
        for path in (self.weekend, self.workday):
            before = path.read_bytes()
            path.write_bytes(b"{}")
            with self.assertRaisesRegex(ValueError, "conflict"):
                self.poll(self.task())
            self.assertEqual(path.read_bytes(), b"{}")
            path.write_bytes(before)

    def test_changed_manifest_during_fetch_rejected_before_write(self):
        sync = self.task()
        replies = [reply(manifest()), reply(item("81")), reply(item("82")), reply(manifest(2))]
        with patch.object(sync, "_get_config", side_effect=replies):
            with self.assertRaisesRegex(ValueError, "manifest changed"):
                sync.sync_once()
        self.assertFalse(self.workday.exists())
        self.assertFalse(self.meta.exists())

    def test_floating_http_write_during_pull_is_not_reverted_on_restart(self):
        path = self.root / "lib/floating_value.json"
        payload = {"Cross_id": "81", "Change_id": "1", "IS_work_day": "yes",
                   "time_during_start": "08:00", "time_during_end": "09:00", "phase_offsets": [3]}
        sync = NacosConfigSync(path)
        with patch.object(sync, "_get_config", return_value=reply([])):
            self.assertTrue(sync.sync_once())

        def fetch():
            def save(body, dry_run):
                return floating_value.validate_and_save_floating_value(
                    body, path=path, check_rules=False, dry_run=dry_run,
                )
            with patch.object(config_api, "validate_and_save_floating_value", side_effect=save):
                status, result = config_api.handle_config_request("POST", "/floating_value/update", payload)
            self.assertEqual(status, 200)
            self.assertTrue(result["saved"], result)
            return reply([dict(payload, phase_offsets=[1])])

        with patch.object(sync, "_get_config", side_effect=fetch), self.assertRaisesRegex(ValueError, "conflict"):
            sync.sync_once()
        local = path.read_bytes()
        sync = NacosConfigSync(path)
        for failure in (TimeoutError(), {"content": "{"}, reply([])):
            with patch.object(sync, "_get_config", side_effect=[failure]), self.assertRaises((ValueError, TimeoutError)):
                sync.sync_once()
            self.assertEqual(path.read_bytes(), local)
        with patch.object(sync, "_get_config", return_value=reply(json.loads(local))):
            self.assertTrue(sync.sync_once())
            self.assertFalse(sync.sync_once())

    def test_controller_keeps_snapshot_for_invalid_or_torn_pair(self):
        config_store.snapshot(self.root, self.root.parent, "install")
        path = self.root.parent / "datahub/runtime/controller_timetable.json"
        sync = NacosControllerTimetableSync(path)
        plans = reply({"81": {"1": [{"seqNo": "1", "stageNo": "101", "stageTime": "36"}]}})
        table = reply({"81": {"1": {"00:00": "1"}}})
        with patch.object(sync, "_get_config", side_effect=[plans, table, plans]):
            self.assertTrue(sync.sync_once())
        before = (path.read_bytes(), self.meta.read_bytes())
        for bad in ([plans, TimeoutError()], [plans, reply({}), reply({})], [plans, reply({}), plans]):
            with patch.object(sync, "_get_config", side_effect=bad), self.assertRaises((TimeoutError, ValueError)):
                sync.sync_once()
            self.assertEqual(before, (path.read_bytes(), self.meta.read_bytes()))

    def test_sdk_failure_and_console_relogin_do_not_publish_remote_config(self):
        sync = self.task()
        replies = [{"accessToken": "first"}, HTTPError("", 404, "", {}, None),
                   {"code": 403}, {"data": {"accessToken": "second"}},
                   {"code": 0, "data": reply(manifest())}]
        with patch.object(sync, "_request_json", side_effect=replies) as request:
            self.assertEqual(sync._get_config(), reply(manifest()))
        methods = [call.kwargs.get("method", "GET") for call in request.call_args_list]
        self.assertEqual(methods, ["POST", "GET", "GET", "POST", "GET"])
        for call in request.call_args_list:
            if call.kwargs.get("method") == "POST":
                self.assertTrue(call.args[0].endswith("/auth/user/login"))

    def test_handover_preserves_old_http_write_and_preflight_deletion(self):
        path = self.root / "lib/floating_value.json"
        records = [{"Cross_id": "81", "Change_id": "1", "IS_work_day": "yes",
                    "time_during_start": "08:00", "time_during_end": "09:00", "phase_offsets": [4]}]
        path.write_text(json.dumps(records))
        removed = self.workday.relative_to(self.root).as_posix()
        config_store.snapshot(self.root, self.root.parent, "upgrade:handover", deleted=[removed])
        sync = NacosConfigSync(path)
        with patch.object(sync, "_get_config", return_value=reply([])):
            with self.assertRaisesRegex(ValueError, "source=upgrade:handover"):
                sync.sync_once()
        self.assertEqual(json.loads(path.read_bytes()), records)
        with patch.object(sync, "_get_config", return_value=reply(records)):
            self.assertTrue(sync.sync_once())
        with self.assertRaisesRegex(ValueError, "source=upgrade:handover"):
            self.poll(self.task())
        self.assertFalse(self.workday.exists())
        self.assertFalse(self.manifest.exists())

    def test_install_can_replace_templates_including_same_version_schedule(self):
        self.manifest.write_text(json.dumps(manifest()))
        self.workday.write_text(json.dumps(item("81", 80)["workday"]))
        config_store.snapshot(self.root, self.root.parent, "install")
        self.assertTrue(self.poll(self.task()))
        self.assertEqual(json.loads(self.workday.read_bytes()), item("81")["workday"])
        sync = NacosConfigSync(self.root / "lib/floating_value.json")
        with patch.object(sync, "_get_config", return_value=reply([])):
            self.assertTrue(sync.sync_once())
            self.assertFalse(sync.sync_once())

    def test_repeat_poll_reuses_verified_digests_and_detects_same_length_replacement(self):
        sync = self.task()
        self.poll(sync)
        self.assertFalse(self.poll(sync))
        with patch("lib.nacos_config_sync._fingerprint", side_effect=AssertionError("unchanged file read")):
            self.assertFalse(self.poll(sync))
        original = self.workday.read_bytes()
        old_stat = self.workday.stat()
        other = self.folder / "other.tmp"
        other.write_bytes(original.replace(b"30", b"39", 1))
        os.utime(other, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
        os.replace(other, self.workday)
        with self.assertRaisesRegex(ValueError, "Nacos conflict"):
            self.poll(sync)

    def test_install_syncs_phase_and_road_state_after_validation(self):
        config_store.snapshot(self.root, self.root.parent, "install")
        phase = NacosIntersectionResultConfigSync(self.root / "intersection_result_config.json")
        limits = {"81": {"1": {"0": [10, 60]}}}
        with patch.object(phase_check, "intersection_result_config", {}):
            with patch.object(phase, "_get_config", return_value=reply(limits)):
                self.assertTrue(phase.sync_once())
                self.assertEqual(phase_check.get_intersection_result_config(), limits)
            with patch.object(phase, "_get_config", return_value=reply({})), self.assertRaises(ValueError):
                phase.sync_once()
            self.assertEqual(phase_check.get_intersection_result_config(), limits)
            self.assertEqual(json.loads(phase.path.read_bytes()), limits)
        road = NacosRoadStateSync(self.root / "lib/road_state.json")
        state = {"81": [{"Start_time": "08:00", "end_time": "09:00", "zhuangtai": 1, "enabled": True}]}
        with patch("lib.road_state._load_road_info", return_value={"81": {"1": {}}}):
            with patch.object(road, "_get_config", return_value=reply(state)):
                self.assertTrue(road.sync_once())
            with patch.object(road, "_get_config", return_value=reply({"82": []})), self.assertRaises(ValueError):
                road.sync_once()
        self.assertEqual(json.loads(road.path.read_bytes()), state)

    def test_handover_weekend_tombstone_survives_null_then_nonnull_revision(self):
        removed = self.weekend.relative_to(self.root).as_posix()
        config_store.snapshot(self.root, self.root.parent, "upgrade:handover", deleted=[removed])
        self.docs["time_schedule_81.json"] = reply(item("81", weekend=False))
        self.assertTrue(self.poll(self.task()))
        self.docs[None] = reply(manifest(2))
        self.docs["time_schedule_81.json"] = reply(item("81"))
        with self.assertRaisesRegex(ValueError, "source=upgrade:handover"):
            self.poll(self.task())
        self.assertFalse(self.weekend.exists())
