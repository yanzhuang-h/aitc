import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lib import config_api
from lib import cross_info_functions
from lib import online_intersection_config
from lib import road_info_functions
from lib import schedule_functions


def _road_state():
    return {
        "phase": ["LR", "LRL", "UD"],
        "max_pass_time": [116, 56, 74],
        "min_pass_time": [0, 0, 0],
        "platform_max_pass_time": [96, 36, 54],
        "platform_min_pass_time": [68, 25, 49],
        "phase_weight": [0, 0, 0],
    }


def _cross_info():
    return {
        "phase": {"104": "UD", "110": "LR"},
        "LaneNo": {"L": {"1": "1A"}, "R": {}, "U": {}, "D": {}},
        "jtll_ddbh": {"500005": "D", "500006": "R"},
        "zhouqi": [[104, 110], [110, 104]],
    }


class ConfigApiTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.road_path = root / "road_info.json"
        self.cross_path = root / "cross_info.json"
        self.code_path = root / "code_config.json"
        self.schedule_dir = root / "schedule_json"
        self.online_path = root / "online_intersection_config.json"

        self.patches = [
            mock.patch.object(road_info_functions, "ROAD_INFO_PATH", str(self.road_path)),
            mock.patch.object(cross_info_functions, "CROSS_INFO_PATH", str(self.cross_path)),
            mock.patch.object(cross_info_functions, "CODE_CONFIG_PATH", str(self.code_path)),
            mock.patch.object(schedule_functions, "SCHEDULE_DIR", self.schedule_dir),
            mock.patch.object(online_intersection_config, "ONLINE_CONFIG_PATH", str(self.online_path)),
        ]
        for patcher in self.patches:
            patcher.start()
        self.addCleanup(self.tmp.cleanup)
        for patcher in self.patches:
            self.addCleanup(patcher.stop)

    def _post(self, path, body):
        return config_api.handle_config_request("POST", path, body)

    def test_get_distinguishes_unreadable_table_from_absent_road(self):
        for route, path in (("road_info", self.road_path), ("cross_info", self.cross_path),
                            ("cross_info_config", self.cross_path)):
            for payload in (None, "{", "[]", "{}"):
                if payload is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_text(payload, encoding="utf-8")
                for suffix in ("", "/1700344"):
                    with self.subTest(route=route, payload=payload, suffix=suffix):
                        code, body = config_api.handle_config_request("GET", f"/{route}{suffix}")
                        if payload == "{}":
                            self.assertEqual(code, 200)
                            if suffix:
                                self.assertEqual(body, {})
                        else:
                            self.assertEqual(code, 500)
                            self.assertIn("读取失败", body["reason"])
            self.assertEqual(config_api.handle_config_request("GET", f"/{route}/x")[0], 400)

    def test_road_info_validate_then_update(self):
        payload = {"Cross_id": "1300229", "road_info": {"0": _road_state()}}

        status, body = self._post("/road_info/validate", payload)
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "validated")
        self.assertFalse(self.road_path.exists())

        status, body = self._post("/road_info/update", payload)
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "success")
        saved = json.loads(self.road_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["1300229"]["0"]["phase"], ["LR", "LRL", "UD"] + [0] * 7)

        status, body = config_api.handle_config_request("GET", "/road_info?full=false")
        self.assertEqual(body["items"], ["1300229"])

        status, body = config_api.handle_config_request("GET", "/road_info/1300229")
        self.assertIn("0", body)

    def test_controller_periods_round_trip_reject_invalid_updates_and_clear(self):
        program = _road_state()
        original = {"workday": [{"start": "07:00", "end": "09:30", "phase_times": [82, 30, 50]}]}
        program["controller_periods"] = original
        payload = {"Cross_id": "1300229", "road_info": {"1": program}}
        self.assertEqual(self._post("/road_info/update", payload)[1]["status"], "success")
        def readback():
            return config_api.handle_config_request("GET", "/road_info/1300229")[1]["1"]

        self.assertEqual(readback()["controller_periods"], original)
        for invalid in (
            {"weekday": []},
            {"workday": [{"start": "09:30", "end": "25:00", "phase_times": [82, 30, 50]}]},
            {"workday": [{"start": "07:00", "end": "09:30", "phase_times": [82, 30]}]},
            {"workday": [{"start": "07:00", "end": "09:30", "phase_times": [82, True, 50]}]},
            {"workday": [*original["workday"], {"start": "23:30", "end": "07:01", "phase_times": [82, 30, 50]}]},
            {"workday": original["workday"], "weekend": [
                {"start": "23:30", "end": "07:01", "phase_times": [82, 30, 50]}]},
        ):
            with self.subTest(invalid=invalid):
                program["controller_periods"] = invalid
                self.assertEqual(self._post("/road_info/update", payload)[1]["status"], "error")
                self.assertEqual(readback()["controller_periods"], original)
        del program["controller_periods"]
        self.assertEqual(self._post("/road_info/update", payload)[1]["status"], "success")
        self.assertNotIn("controller_periods", readback())

    def test_road_info_delete_dry_run_and_real(self):
        payload = {"Cross_id": "1300229", "road_info": {"0": _road_state()}}
        self._post("/road_info/update", payload)

        status, body = config_api.handle_config_request(
            "DELETE", "/road_info/1300229?dry_run=true"
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "validated")
        self.assertTrue(self.road_path.exists())

        status, body = config_api.handle_config_request(
            "DELETE", "/road_info/1300229?dry_run=false"
        )
        self.assertTrue(body["deleted"])
        self.assertEqual(json.loads(self.road_path.read_text(encoding="utf-8")), {})

    def test_noncanonical_detector_ids_rejected_before_save(self):
        for mapping in ({"00123": "U"}, {"123": "U", " 123 ": "D"}):
            payload = {"Cross_id": "1700344", "cross_info": {**_cross_info(), "jtll_ddbh": mapping}}
            for action in ("validate", "update"):
                with self.subTest(mapping=mapping, action=action):
                    status, body = self._post(f"/cross_info_config/{action}", payload)
                    self.assertEqual(status, 400)
                    self.assertIn("jtll_ddbh", body["reason"])
                    self.assertFalse(body["saved"])
                    self.assertFalse(self.cross_path.exists())

    def test_cross_info_validate_update_and_code_config(self):
        payload = {
            "Cross_id": "1300229",
            "cross_info": _cross_info(),
            "code_config": {"global_group": "aibi_road", "cross_type": "Radar"},
        }

        status, body = self._post("/cross_info_config/validate", payload)
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "validated")
        self.assertFalse(self.cross_path.exists())

        status, body = self._post("/cross_info_config/update", payload)
        self.assertEqual(body["status"], "success")
        saved = json.loads(self.cross_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["1300229"]["Cycle"], [[104, 110], [110, 104]])
        self.assertEqual(
            saved["1300229"]["LaneNo"]["L"], {"1": "1A"}
        )
        code = json.loads(self.code_path.read_text(encoding="utf-8"))
        self.assertEqual(code["1300229"]["cross_type"], "Radar")

    def test_cross_info_rejects_bad_code_config(self):
        payload = {
            "Cross_id": "1300229",
            "cross_info": _cross_info(),
            "code_config": {"global_group": "unknown", "cross_type": "Radar"},
        }
        status, body = self._post("/cross_info_config/update", payload)
        self.assertEqual(status, 400)
        self.assertEqual(body["status"], "error")
        self.assertFalse(self.cross_path.exists())

    def test_schedule_validate_update_and_query(self):
        schedule = {str(hour): [60, 30, 20] for hour in range(24)}
        payload = {"Cross_id": "1300229", "day_type": "workday", "schedule": schedule}

        status, body = self._post("/intersection_schedule/validate", payload)
        self.assertEqual(body["status"], "validated")
        self.assertFalse((self.schedule_dir / "Time_schedule_1300229.json").exists())

        status, body = self._post("/intersection_schedule/update", payload)
        self.assertEqual(body["status"], "success")
        path = self.schedule_dir / "Time_schedule_1300229.json"
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(saved["0"], [60, 30, 20] + [0] * 7)

        status, body = config_api.handle_config_request(
            "GET", "/intersection_schedule/1300229?day_type=workday"
        )
        self.assertEqual(body["Cross_id"], "1300229")
        self.assertEqual(body["schedule"]["23"][:3], [60, 30, 20])

    def test_schedule_weekend_file_and_delete(self):
        payload = {
            "Cross_id": "1100308",
            "day_type": "weekend",
            "schedule": {"0": [10, 20]},
        }
        status, body = self._post("/intersection_schedule/update", payload)
        self.assertEqual(body["status"], "success")
        path = self.schedule_dir / "Time_schedule_weekend_1100308.json"
        self.assertTrue(path.exists())

        status, body = config_api.handle_config_request(
            "DELETE", "/intersection_schedule/1100308?day_type=weekend&dry_run=false"
        )
        self.assertTrue(body["deleted"])
        self.assertFalse(path.exists())

    def test_online_config_full_cover(self):
        payload = {
            "Cross_id": "1100308",
            "rid_list": [
                {"rid": "13GBT0C655013GB00C65400", "direction": "R"},
                {"rid": "13G9U0C652013GB00C65400", "direction": "L"},
            ],
        }
        status, body = self._post("/online_intersection_config/update", payload)
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "success")
        self.assertTrue(body["display_after_save"]["url"].endswith("1100308"))

        status, body = config_api.handle_config_request(
            "GET", "/online_intersection_config?Cross_id=1100308"
        )
        self.assertEqual(len(body["rid_list"]), 2)

        # 完整覆盖：再次提交只保留一条
        payload["rid_list"] = payload["rid_list"][:1]
        self._post("/online_intersection_config/update", payload)
        status, body = config_api.handle_config_request(
            "GET", "/online_intersection_config?Cross_id=1100308"
        )
        self.assertEqual(len(body["rid_list"]), 1)

    def test_online_config_add_and_delete_preserve_other_roads(self):
        first = {"1100308": [{"rid": "original", "direction": "R", "note": "keep"}]}
        payload = {"Cross_id": "1100309", "rid_list": [{"rid": "second", "direction": "L"}]}
        self.online_path.write_text(json.dumps(first), encoding="utf-8-sig")
        status, result = self._post("/online_intersection_config/update", payload)
        self.assertEqual(status, 200)
        self.assertTrue(result["saved"])
        self.assertEqual(json.loads(self.online_path.read_text(encoding="utf-8")),
                         {**first, "1100309": payload["rid_list"]})
        status, result = config_api.handle_config_request("DELETE", "/online_intersection_config/1100309")
        self.assertEqual(status, 200)
        self.assertTrue(result["deleted"])
        self.assertEqual(json.loads(self.online_path.read_text(encoding="utf-8")), first)

    def _assert_online_unreadable(self):
        route = "/online_intersection_config"
        payload = {"Cross_id": "1100308", "rid_list": [{"rid": "new", "direction": "R"}]}
        requests = [
            ("POST", route + "/update", payload),
            ("POST", route + "/update", dict(payload, dry_run=True)),
            ("DELETE", route + "/1100308", None),
            ("GET", route, None),
            ("GET", route + "?Cross_id=1100308", None),
        ]
        with mock.patch.object(online_intersection_config, "write_json_object") as writer:
            for method, path, body in requests:
                with self.subTest(method=method, path=path):
                    status, result = config_api.handle_config_request(method, path, body)
                    self.assertEqual(status, 500)
                    self.assertEqual(result["status"], "error")
                    self.assertFalse(result["saved"])
                    self.assertIn("RID", result["reason"])
            writer.assert_not_called()

    def test_online_config_corruption_cannot_be_silently_replaced(self):
        for raw in (
            b'{"1100308":', b'\xff', b'[]', b'{"bad": []}',
            b'{"1100308":[],"1100309":null}',
            b'{"1100308":[{"rid":"x"}]}',
            b'{"1100308":[{"rid":"x","direction":["L"]}]}',
            b'{"1100308":[],"1100308":[]}',
            b'{"1100308":[{"rid":"x","direction":"L"},{"rid":"x","direction":"R"}]}',
        ):
            with self.subTest(raw=raw):
                self.online_path.write_bytes(raw)
                self._assert_online_unreadable()
                self.assertEqual(self.online_path.read_bytes(), raw)

    def test_online_config_io_errors_are_not_a_missing_file(self):
        self.online_path.write_bytes(b'{"1100308":[]}')
        # 编译后 open 可能已被绑定，在配置读取边界注入权限错误。
        with mock.patch.object(online_intersection_config, "read_json_object",
                               side_effect=PermissionError("denied")) as reader:
            self._assert_online_unreadable()
            reader.assert_called()
        self.assertEqual(self.online_path.read_bytes(), b'{"1100308":[]}')

    def test_online_config_directory_is_not_a_missing_file(self):
        # 真实 I/O 错误，root 环境下同样可复现。
        self.online_path.mkdir()
        self._assert_online_unreadable()
        self.assertTrue(self.online_path.is_dir())

    def test_online_config_broken_link_is_not_a_first_install(self):
        self.online_path.symlink_to(self.online_path.with_suffix(".missing"))
        self._assert_online_unreadable()
        self.assertTrue(self.online_path.is_symlink())

    def test_online_config_write_failure_is_a_server_error(self):
        original = b'{"1100308":[]}'
        self.online_path.write_bytes(original)
        route = "/online_intersection_config"
        with mock.patch.object(online_intersection_config, "write_json_object",
                               side_effect=OSError("private path")):
            for method, path, payload in [
                ("POST", route + "/update", {"Cross_id": "1100309", "rid_list": []}),
                ("DELETE", route + "/1100308", None),
            ]:
                status, body = config_api.handle_config_request(method, path, payload)
                self.assertEqual(status, 500)
                self.assertFalse(body["saved"])
                self.assertNotIn("private path", body["reason"])
                self.assertEqual(self.online_path.read_bytes(), original)

    def test_online_config_preserves_existing_unknown_direction_only(self):
        stored = {"1100308": [{"rid": "old", "direction": None}]}
        route = "/online_intersection_config"
        self.online_path.write_text(json.dumps(stored))
        status, body = config_api.handle_config_request("GET", route + "/1100308")
        self.assertEqual(status, 200)
        self.assertEqual(body["rid_list"], stored["1100308"])
        payload = {"Cross_id": "1100309", "rid_list": stored["1100308"]}
        self.assertEqual(self._post(route + "/update", payload)[0], 400)
        payload["rid_list"] = []
        self.assertEqual(self._post(route + "/update", payload)[0], 200)
        self.assertEqual(config_api.handle_config_request("DELETE", route + "/1100309")[0], 200)
        self.assertEqual(json.loads(self.online_path.read_text()), stored)

    def test_online_config_holds_process_lock_during_read_and_write(self):
        probe = """
import fcntl, sys
with open(sys.argv[1], 'a+') as handle:
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(0)
    sys.exit(1)
"""
        def verify_locked(operation):
            def checked(*args, **kwargs):
                subprocess.run([sys.executable, "-c", probe, str(self.online_path) + ".lock"],
                               check=True, timeout=5)
                return operation(*args, **kwargs)
            return checked

        config = online_intersection_config
        route = "/online_intersection_config"
        payload = {"Cross_id": "1100308", "rid_list": []}
        self.assertEqual(self._post(route + "/update", dict(payload, dry_run=True))[0], 200)
        self.assertFalse(Path(str(self.online_path) + ".lock").exists())
        with mock.patch.object(config, "_read_for_api", verify_locked(config._read_for_api)), \
                mock.patch.object(config, "write_json_object", verify_locked(config.write_json_object)):
            self.assertEqual(self._post(route + "/update", payload)[0], 200)
            self.assertEqual(config_api.handle_config_request("DELETE", route + "/1100308")[0], 200)

    def test_online_config_rejects_empty_direction(self):
        payload = {"Cross_id": "1100308", "rid_list": [{"rid": "x", "direction": ""}]}
        status, body = self._post("/online_intersection_config/update", payload)
        self.assertEqual(status, 400)
        self.assertEqual(body["status"], "error")

    def test_floating_value_routes(self):
        with mock.patch.object(config_api, "validate_and_save_floating_value") as fake:
            fake.return_value = {"status": "validated", "saved": False}
            status, body = self._post("/floating_value/validate", {"Cross_id": "1300069"})
            self.assertEqual(status, 200)
            fake.assert_called_once()
            self.assertTrue(fake.call_args.kwargs["dry_run"])

            fake.return_value = {"status": "success", "saved": True}
            status, body = self._post("/floating_value/update", {"Cross_id": "1300069"})
            self.assertEqual(body["saved"], True)
            self.assertFalse(fake.call_args.kwargs["dry_run"])

    def test_unknown_path_returns_none(self):
        self.assertIsNone(config_api.handle_config_request("GET", "/health"))
        self.assertIsNone(config_api.handle_config_request("GET", "/radar"))


if __name__ == "__main__":
    unittest.main()
