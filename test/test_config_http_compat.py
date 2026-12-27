"""旧客户端的实际 HTTP 请求、JSON 类型和每一步写盘结果对照。

默认对照本提交的旧布局。若另有已核对的旧版源码目录，将其作为
AITC_HTTP_REFERENCE_SOURCE 传入即可复用同一脚本跨版本验证。
"""

import hashlib
import http.client
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
ROAD = "9000001"
OTHER = "9000002"
PROGRAM = {
    "phase": ["LR", "LRL", "UD"],
    "min_pass_time": [0, 0, 0], "max_pass_time": [116, 56, 74],
    "platform_min_pass_time": [68, 25, 49], "platform_max_pass_time": [96, 36, 54],
    "phase_weight": [0, 0, 0],
}
CROSS = {
    "phase": {"104": "UD", "110": "LR"},
    "LaneNo": {"L": {"1": "1A"}, "R": {}, "U": {}, "D": {}},
    "jtll_ddbh": {"500005": "D", "500006": "R"},
    "zhouqi": [[104, 110], [110, 104]],
}
WAVE = {
    "segment_id": "demo",
    "green_wave_info": {
        "ORDER": [ROAD, OTHER], "LEFT_OFFSET_RID": ROAD,
        "LEFT_TARGET_OFFSET_MAP": {ROAD: 0, OTHER: 25},
        "morning_peak_trigger": {"direction": "L", "start": "07:00:00", "end": "09:30:00"},
    },
}


def _seed(root):
    (root / "time_schedule/schedule_json").mkdir(parents=True, exist_ok=True)
    (root / "lib").mkdir(exist_ok=True)
    for name, data in {
        "intersection_result_config.json": {OTHER: {"0": {"0": [10, 70]}}},
        "lib/road_info.json": {}, "lib/cross_info.json": {}, "lib/road_state.json": {},
        "lib/green_wave_corridors.json": {"version": 1, "corridors": {}},
        "lib/floating_value.json": [],
    }.items():
        (root / name).write_text(json.dumps(data), encoding="utf-8")


def _files(root):
    return {
        str(path.relative_to(root)): (path.stat().st_ino, path.stat().st_mtime_ns,
                                      hashlib.sha256(path.read_bytes()).hexdigest())
        for pattern in ("lib/*.json", "intersection_result_config.json", "time_schedule/schedule_json/*.json")
        for path in root.glob(pattern)
    }


class _Client(unittest.TestCase):
    """只在临时程序副本的独立进程内调用。"""

    def call(self, method, url, body=None, *, status=200, write=False, foreign=False):
        before = _files(self.config)
        headers = {"Content-Type": "application/json"}
        if foreign:
            headers["Origin"] = "https://client.invalid"
        conn = http.client.HTTPConnection(*self.server.address, timeout=5)
        try:
            conn.request(method, url, None if body is None else json.dumps(body), headers)
            response = conn.getresponse()
            data = json.loads(response.read())
        finally:
            conn.close()
        self.assertEqual(response.status, status, (method, url, data))
        after = _files(self.config)
        if write:
            self.assertIs(data["saved"], True, url)
            self.assertNotEqual(before, after, url)
        else:
            self.assertEqual(before, after, url)
        # 比较 JSON 文本，避免 Python 将 true、1、1.0 判成同一值。仅消除副本根目录差异。
        payload = json.dumps(data, sort_keys=True, ensure_ascii=False)
        if self.config != ROOT:
            self.assertNotIn(str(self.config), payload)
        self.records.append([method, url, response.status, payload.replace(str(ROOT), "<release>"),
                             {key: value[2] for key, value in after.items()}])
        return data

    def roads(self):
        call = self.call
        periods = {"workday": [{"start": "23:30", "end": "06:00", "phase_times": [82, 30, 50]}],
                   "weekend": [{"start": "07:00", "end": "09:30", "phase_times": [82, 30, 50]}]}
        body = {"Cross_id": int(ROAD), "road_info": {"1": dict(PROGRAM, controller_periods=periods),
                                                   "2": PROGRAM}}
        call("POST", "/road_info/update", body, status=403, foreign=True)
        call("POST", "/road_info/update", dict(body, Cross_id=False), status=400)
        call("GET", "/road_info/x", status=400)
        self.assertEqual(call("GET", f"/road_info/{ROAD}"), {})
        self.assertIs(call("POST", "/road_info/validate", body)["saved"], False)
        result = call("POST", "/road_info/update", body, write=True)
        self.assertEqual(result["items"][0]["file"], {"path": "lib/road_info.json", "operation": "created"})
        self.assertEqual(result["Cross_id"], ROAD)
        first = call("GET", f"/road_info/{ROAD}")
        self.assertEqual(first["1"]["phase"], PROGRAM["phase"] + [0] * 7)
        self.assertEqual(first["1"]["controller_periods"], periods)
        invalid = {"weekend": [dict(periods["weekend"][0], start="05:59")], "workday": periods["workday"]}
        call("POST", "/road_info/update", dict(body, road_info={"1": dict(PROGRAM, controller_periods=invalid)}),
             status=400)
        call("POST", "/road_info/add", body, status=400)
        call("POST", "/road_info/add", {"Cross_id": OTHER, "road_info": {"0": PROGRAM}}, write=True)
        self.assertEqual(call("GET", "/road_info?full=false")["items"], [ROAD, OTHER])
        other = call("GET", "/road_info?full=true")["items"][OTHER]
        call("POST", "/road_info/update", {"Cross_id": ROAD, "road_info": {"1": PROGRAM}}, write=True)
        self.assertEqual(call("GET", f"/road_info/{ROAD}"), {"1": first["2"]})
        self.assertEqual(call("GET", f"/road_info/{OTHER}"), other)
        call("DELETE", f"/road_info/{ROAD}?dry_run=true")
        call("DELETE", f"/road_info/{ROAD}", write=True)
        call("POST", "/road_info/delete", {"Cross_id": OTHER}, write=True)
        self.assertEqual(call("GET", "/road_info")["items"], [])

    def crosses(self):
        call = self.call
        code = {"global_group": "aibi_road", "cross_type": "Radar"}
        body = {"Cross_id": ROAD, "cross_info": CROSS, "code_config": code}
        for route in ("/cross_info", "/cross_info_config"):
            call("POST", route + "/validate", body)
            for change in ({"jtll_ddbh": {"001": "U"}}, {"LaneNo": {"X": {}}}, {"jtll_ddbh": {"1": "X"}}):
                call("POST", route + "/update", dict(body, cross_info={**CROSS, **change}), status=400)
            call("POST", route + "/add", {"Cross_id": ROAD, "cross_info": CROSS}, write=True)
            call("POST", route + "/add", body, status=400)
            call("POST", route + "/update", body, write=True)
            saved = call("GET", f"/cross_info/{ROAD}")
            self.assertEqual(saved["Cycle"], CROSS["zhouqi"])
            self.assertEqual(saved, call("GET", f"/cross_info_config/{ROAD}"))
            self.assertEqual(call("GET", route)["items"], [ROAD])
            self.assertEqual(call("GET", route + "?full=true")["items"], {ROAD: saved})
            code_file = self.config / "lib/code_config.json"
            if route == "/cross_info":
                call("POST", route + "/delete", {"Cross_id": ROAD, "dry_run": True})
                call("POST", route + "/delete", {"Cross_id": ROAD, "delete_code": False}, write=True)
            else:
                call("DELETE", f"{route}/{ROAD}?dry_run=1")
                call("DELETE", f"{route}/{ROAD}?delete_code=false", write=True)
            self.assertEqual(json.loads(code_file.read_bytes()), {ROAD: code})
            self.assertEqual(call("GET", f"{route}/{ROAD}"), {})
            call("POST", route + "/update", body, write=True)
            if route == "/cross_info":
                call("POST", route + "/delete", {"Cross_id": ROAD}, write=True)
            else:
                call("DELETE", f"{route}/{ROAD}", write=True)
            self.assertEqual(json.loads(code_file.read_bytes()), {})

    def other_config(self):
        call = self.call
        for day in ("workday", "weekend"):
            payload = {"Cross_id": ROAD, "day_type": day, "schedule": {"0": [60, 30, 20]}}
            call("POST", "/intersection_schedule/validate", payload)
            result = call("POST", "/intersection_schedule/update", payload, write=True)
            item = call("GET", f"/intersection_schedule/{ROAD}?day_type={day}")
            self.assertEqual(item["schedule"]["0"], [60, 30, 20] + [0] * 7)
            self.assertEqual(item["file"], result["file"])
        call("DELETE", f"/intersection_schedule/{ROAD}?day_type=weekend&dry_run=true")
        call("DELETE", f"/intersection_schedule/{ROAD}?day_type=weekend", write=True)
        call("POST", "/intersection_schedule/delete", {"Cross_id": ROAD}, write=True)
        call("POST", "/intersection_schedule/update", dict(payload, day_type="invalid"), status=400)
        rid = {"Cross_id": ROAD, "rid_list": [{"rid": "road-a", "direction": "L"}]}
        call("POST", "/online_intersection_config/validate", rid, status=404)
        call("POST", "/online_intersection_config/update", dict(rid, dry_run=True))
        result = call("POST", "/online_intersection_config/update", rid, write=True)
        self.assertEqual(result["file"], "lib/online_intersection_config.json")
        self.assertEqual(call("GET", result["display_after_save"]["url"])["rid_list"], rid["rid_list"])
        call("POST", "/online_intersection_config/update", dict(rid, rid_list=[]), write=True)
        self.assertEqual(call("GET", f"/online_intersection_config/{ROAD}")["rid_list"], [])
        call("DELETE", f"/online_intersection_config/{ROAD}", write=True)
        offsets = {"Cross_id": OTHER, "Change_id": "0", "IS_work_day": "yes",
                   "time_during_start": "11:00", "time_during_end": "11:30", "phase_offsets": [2]}
        call("GET", "/floating_value", status=404)
        call("POST", "/floating_value/validate", offsets)
        result = call("POST", "/floating_value/update", offsets, write=True)
        self.assertEqual(result["path"], str(ROOT / "lib/floating_value.json"))
        call("POST", "/floating_value/update", dict(offsets, phase_offsets=[999]), status=400)

    def wave(self):
        from lib import green_wave_coordination, green_wave_functions

        call = self.call
        state = green_wave_coordination._GREEN_WAVE_STATE_MAP
        state["demo"] = {"cnt": 2}
        result = call("POST", "/green_wave/validate", WAVE)
        self.assertEqual(result["status"], "validated")
        self.assertEqual(state["demo"]["cnt"], 2)
        self.assertEqual(result["items"][0]["file"]["path"], str(ROOT / "lib/green_wave_corridors.json"))
        call("POST", "/green_wave/update", dict(WAVE, dry_run=True), write=True)
        self.assertNotIn("demo", state)
        self.assertEqual(call("GET", "/green_wave"), call("GET", "/green_wave?full=false"))
        full = call("GET", "/green_wave?full=0")["items"][0]
        self.assertEqual(full, call("GET", "/green_wave/demo")["corridor"])
        actual = call("GET", "/api/green-wave/config/demo")["corridor"]
        self.assertEqual(full, dict(actual, segment_id="demo"))
        self.assertEqual(green_wave_functions.load_enabled_green_wave_corridors(), [actual])
        body = {"corridor": dict(actual, name="renamed")}
        call("POST", "/green_wave/validate", body)
        call("POST", "/green_wave/update", body, write=True)
        self.assertEqual(call("GET", "/api/green-wave/config")["items"], [body["corridor"]])
        bad = call("POST", "/green_wave/update", dict(WAVE, segment_id="overlap"))
        self.assertEqual(bad["status"], "error")
        call("PATCH", "/green_wave/demo/enabled", {"enabled": 1}, status=400)
        call("PATCH", "/green_wave/demo/enabled", {"enabled": False}, write=True)
        call("PATCH", "/green_wave/demo/enabled", {"enabled": True}, write=True)
        call("POST", "/green_wave/delete", {"segment_id": "demo"}, status=400)
        call("POST", "/green_wave/delete", {"corridor_id": "demo"}, write=True)
        self.assertEqual(green_wave_functions.load_enabled_green_wave_corridors(), [])
        call("DELETE", "/green_wave/demo", status=501)
        call("DELETE", "/green_wave/delete", status=405)
        self.assertIs(call("GET", "/green_wave/demo")["corridor"]["enabled"], False)

    def probe(self):
        from runtime import HttpRuntimeServer
        from datahub.config import ConfigService
        from control.synergy.green_wave_service import GreenWaveDataService
        from app.paths import PROJECT_ROOT

        self.assertEqual(PROJECT_ROOT, ROOT)
        self.assertEqual(ROOT, Path.cwd() / "release")
        self.config = Path(os.getenv("AITC_CONFIG_ROOT", ROOT))
        self.records = []
        self.server = HttpRuntimeServer(host="127.0.0.1", port=0, ingestor=None,
                                        config_service=ConfigService(), query_service=None,
                                        green_wave_service=GreenWaveDataService())
        self.server.start()
        try:
            self.roads()
            self.crosses()
            self.other_config()
            self.wave()
            Path("trace.json").write_text(json.dumps(self.records), encoding="utf-8")
            if self.config != ROOT:
                # 共享目录不允许缺表重建，此项为新布局独立断言。
                path = self.config / "lib/green_wave_corridors.json"
                path.unlink()
                failed = self.call("POST", "/green_wave/update", WAVE)
                self.assertEqual(failed["status"], "error")
                self.assertFalse(path.exists())
        finally:
            self.server.stop()


def _copy_program(source, release):
    # 仅复制代码，绝不复制 .env、真实配置、实例数据或可写链接。
    release.mkdir()
    for file in (p for p in source.iterdir() if p.suffix in (".py", ".so")):
        shutil.copyfile(file, release / file.name)
    for package in ("agent", "agents", "app", "contracts", "core", "control", "datahub", "infra", "legacy", "lib",
                    "models", "offline_tools", "runtime", "safety", "time_schedule", "tools"):
        for file in (source / package).rglob("*"):
            if file.suffix not in (".py", ".so"):
                continue
            target = release / file.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(file, target)
    (release / "test").mkdir()
    shutil.copyfile(__file__, release / "test/probe.py")


class ConfigHttpCompatibility(unittest.TestCase):
    def exercise(self, source, shared):
        with TemporaryDirectory() as directory:
            work = Path(directory).resolve()
            release = work / "release"
            _copy_program(source, release)
            _seed(release)
            template = _files(release)
            env = {k: v for k, v in os.environ.items() if not k.startswith(("AITC_", "NACOS_"))}
            env["AITC_DATA_ROOT"] = str(work / "data")
            if shared:
                config = work / "data/config"
                _seed(config)
                env["AITC_CONFIG_ROOT"] = str(config)
            command = ("import sys; sys.path[:0] = ['release', 'release/test']; "
                       "from probe import _Client; _Client().probe()")
            run = subprocess.run([sys.executable, "-I", "-B", "-c", command], cwd=work, env=env,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
            self.assertEqual(run.returncode, 0, run.stdout)
            if shared:
                self.assertEqual(template, _files(release), "共享模式改写了版本模板")
            return json.loads((work / "trace.json").read_bytes())

    def test_old_clients_and_shared_layout(self):
        reference = Path(os.getenv("AITC_HTTP_REFERENCE_SOURCE", ROOT))
        original = self.exercise(reference, False)
        shared = self.exercise(ROOT, True)
        for old, new in zip(original, shared, strict=True):
            with self.subTest(method=old[0], url=old[1]):
                self.assertEqual(old, new)
