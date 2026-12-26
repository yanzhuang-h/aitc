"""同一组合成过车经旧日志、日包压缩文件及解包目录，核对走廊证据。"""
from contextlib import redirect_stdout
from datetime import date, time
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from datahub import daily_package
from test.test_daily_export import prepare
from test.test_daily_logs import seed_logs
from test.test_daily_sources import _snapshot, _write
from tools import daily_export
from tools.replay_tongzhou_corridors import CORRIDORS, historical_report, main, _package_config


class CorridorDayTests(TestCase):
    day = date(2026, 12, 24)
    key = "chunming-west-northbound"

    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.cross = {r: {"jtll_ddbh": {f"cam{r}": direction}}
                      for roads, direction in CORRIDORS.values() for r in roads}
        self.roads = CORRIDORS[self.key][0]

    def test_legacy_and_package_use_the_same_passages_without_disclosing_identifiers(self):
        day = str(self.day)
        shared = prepare(self.base, day)
        run_path = shared / "server_logs/boot-1/run.json"
        run = json.loads(run_path.read_bytes())
        versions = shared / "config_versions"
        original = versions / run["config_id"] / "files"
        files = {str(p.relative_to(original)): json.loads(p.read_bytes()) for p in original.rglob("*.json")}
        files["lib/cross_info.json"] = self.cross
        cid = _snapshot(shared, "config_versions", files)
        _write(run_path, dict(run, config_id=cid))
        event = dict(id=cid, at_ns=run["started_ns"], previous=None, deleted=[])
        _write(versions / "events.jsonl", event)
        _write(versions / "active.json", dict(event, events_end=(versions / "events.jsonl").stat().st_size))
        seed_logs(shared, day)
        flow = shared / "logs_data/flow" / f"{day}_flow.txt"
        rows = [json.loads(line) for line in flow.read_bytes().splitlines()]
        for row, road in zip(rows, self.roads):
            row.update(jtll_ddbh=f"cam{road}", ycsb_cthphm="SYNTHETIC_A", ycsb_cpzxd=0.8)
        rows[3].update(ycsb_cthphm="SYNTHETIC_B", ycsb_cpzxd=1)
        rows[4].update(ycsb_cthphm="UNKNOWN", ycsb_cpzxd=1, AITC_TRAVEL_ID="spoofed")
        rows[5].update(ycsb_cthphm="SYNTHETIC_A", ycsb_cpzxd=0.79)
        for row, road in zip(rows[6:8], self.roads):
            row.update(jtll_ddbh=f"cam{road}", ycsb_cthphm="SYNTHETIC_C", ycsb_cpzxd=True)
        raw = "".join(json.dumps(r) + "\n" for r in rows)
        flow.write_text(raw)
        (shared / "SHA256SUMS").write_text("legacy archive inventory")
        legacy = historical_report(shared, self.day, time(0), time(1), self.cross)
        archive = Path(daily_export.export(shared, day)["path"])
        self.assertTrue(daily_export.export(shared, day)["reused"])
        self.assertEqual(flow.read_text(), raw)
        folder = self.base / "upload" / day
        folder.mkdir(parents=True)
        package = folder / archive.name
        package.write_bytes(archive.read_bytes())
        unpacked = daily_package.unpack(package, self.base / "private")
        content = (unpacked / flow.name).read_text()
        for value in ("SYNTHETIC", "spoofed"):
            self.assertNotIn(value, content)
        first = [json.loads(row) for row in content.splitlines()[:8]]
        keys = [r.get("AITC_TRAVEL_ID") for r in first]
        self.assertEqual(keys, [day+"/1"]*3 + [day+"/2", None, None, None, None])
        self.assertTrue(all(row["ycsb_cthphm"] == "" for row in first))
        for root in (folder.parent, unpacked):
            with redirect_stdout(StringIO()) as stdout:
                main(["--data-root", str(root), "--date", day, "--start", "00:00", "--end", "01:00"])
            output = stdout.getvalue()
            report = json.loads(output)["historical"]
            self.assertEqual(report["mapping"]["config_ids"], [cid])
            self.assertNotIn(day + "/1", output)
            self.assertEqual(report["corridors"], legacy["corridors"])
            links = report["corridors"][self.key]["matched_travel"]
            self.assertEqual([(r["samples"], r["median_seconds"]) for r in links], [(1, 50), (1, 50)])
        with self.assertRaisesRegex(ValueError, "不一致"):
            historical_report(unpacked, self.day, time(0), time(1), {})
        (unpacked / flow.name).write_text("")
        with self.assertRaises(ValueError):
            historical_report(unpacked, self.day, time(0), time(1))
        with self.assertRaises(ValueError):
            historical_report(package, date(2026, 12, 25), time(0), time(1))

    def test_changed_mapping_in_downstream_window_is_not_silently_selected(self):
        files = {f"config_versions/{k}/files/lib/cross_info.json": {"sha256": k} for k in "ab"}
        timeline = [dict(at_ns=t*10**6, config_id=k) for t, k in [(0, "a"), (150_020, "b")]]
        manifest = dict(files=files, timeline=timeline)
        self.assertEqual(_package_config(self.base, manifest, 10, 20)[1], ["a"])
        self.assertEqual(_package_config(self.base, manifest, 10, 21), (None, ["a", "b"]))
        self.assertEqual(_package_config(self.base, manifest, 150_020, 160_000)[1], ["b"])

    def test_scrubbed_observations_are_not_zero_travel_matches(self):
        row = dict(ts=1798041600000, jtll_ddbh=f"cam{self.roads[0]}", ycsb_cpzxd=1, ycsb_cthphm="")
        (self.base / f"{self.day}_flow.txt").write_text(json.dumps(row))
        result = historical_report(self.base, self.day, time(0), time(1), self.cross)["corridors"][self.key]
        self.assertIsNone(result["matched_travel"])
        self.assertEqual(result["travel_gap"], "vehicle_identity_unavailable")

    def test_detector_also_assigned_outside_corridor_is_excluded(self):
        road = self.roads[0]
        detector = f"cam{road}"
        self.cross["1900001"] = {"jtll_ddbh": {detector: "U"}}
        rows = [dict(ts=1798041600000 + i * 10000, jtll_ddbh=f"cam{r}",
                     ycsb_cpzxd="0.8", ycsb_cthphm="SYNTHETIC_A") for i, r in enumerate(self.roads)]
        (self.base / f"{self.day}_flow.txt").write_text("\n".join(map(json.dumps, rows)))
        report = historical_report(self.base, self.day, time(0), time(1), self.cross)
        self.assertEqual(report["files_checked"]["flow"]["ambiguous_approaches"], [road])
        self.assertIsNone(report["corridors"][self.key]["matched_travel"])
        # 同进口还有独立检测器时仍能使用无争议的证据。
        self.cross[road]["jtll_ddbh"]["other"] = "D"
        report = historical_report(self.base, self.day, time(0), time(1), self.cross)
        self.assertEqual([x["samples"] for x in report["corridors"][self.key]["matched_travel"]], [0, 1])

    def test_legacy_sources_reject_directory_and_file_links(self):
        name = f"{self.day}_flow.txt"
        outside = self.base / "outside"
        outside.mkdir()
        (outside / name).write_text("{}")
        for target in ("logs_data", "12.24", name):
            with self.subTest(target=target):
                root = self.base / ("archive-" + target)
                root.mkdir()
                if target == "logs_data":
                    (root / "SHA256SUMS").touch()
                (root / target).symlink_to(outside / name if target == name else outside)
                with self.assertRaisesRegex(ValueError, "链接"):
                    historical_report(root, self.day, time(0), time(1), self.cross)
