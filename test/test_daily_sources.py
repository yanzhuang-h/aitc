"""隔离合成日期材料的生成及读回，不依赖开发机实际数据。"""

from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from zoneinfo import ZoneInfo

from app import config_store
from tools import daily_sources as daily


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value) + "\n", encoding="utf-8")


def _event(shared, kind, **row):
    path = shared / kind / "events.jsonl"
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row) + "\n")
    if kind == daily.CONFIG:
        _write(path.with_name("active.json"), dict(row, events_end=path.stat().st_size))


def _snapshot(shared, kind, files):
    raw = {name: json.dumps(value).encode() for name, value in files.items()}
    hashes = {name: hashlib.sha256(value).hexdigest() for name, value in raw.items()}
    key = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
    root = shared / kind / key
    for name, value in raw.items():
        path = root / "files" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value)
    _write(root / "manifest.json", hashes)
    return key


def _config(shared, label):
    # 默认北京历史快照没有纯平台实例标识，空对象属于损坏的显式配置。
    files = {name: {} for name in config_store.FILES if name != config_store.INSTANCE}
    files["lib/floating_value.json"] = []
    files["lib/road_info.json"] = {label: {}}
    files[config_store.CONTROLLER] = {"roads": {}}
    files[config_store.SCHEDULE + "/time_schedule_manifest.json"] = {"schema_version": 1, "items": {}}
    return _snapshot(shared, daily.CONFIG, files)


def _experience(shared, label):
    table = {}
    name = f"experience_versions/experience_{label}.json"
    active = {"release_id": label, "version_path": name, "active_sha256": hashlib.sha256(b"{}").hexdigest()}
    return _snapshot(shared, daily.EXPERIENCE, {daily.TABLE: table, daily.MANIFEST: active, name: table})


def seed_sources(shared: Path, day: str):
    start = int(datetime.fromisoformat(day).replace(tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()) * 10**9
    before = start - 60 * 10**9
    config_id = _config(shared, "A")
    experience_id = _experience(shared, "E1")
    _event(shared, daily.CONFIG, at_ns=before, id=config_id, previous=None, deleted=[])
    _event(shared, daily.EXPERIENCE, at_ns=before, id=experience_id, boot_id="boot-1")
    run = dict(boot_id="boot-1", release=dict(version="3.0.1221.0", commit="a" * 40),
               started_ns=before, stopped_ns=start + daily.DAY_NS + 60 * 10**9, pool=".",
               flags={}, config_id=config_id, experience_id=experience_id)
    _write(shared / "server_logs/boot-1/run.json", run)
    day = str(datetime.fromisoformat(day).date() - timedelta(days=1))
    _write(shared / "experience_pool/runs" / f"{day}.json", dict(
        source_date=day, status="completed_pool_updated_no_table_change", pool_committed=True))
    for key in ("online_experience_samples", "online_experience_rolling"):
        _write(shared / "experience_pool" / f"{key}.json", {})
    for name in ("observations", "normalization_report", "near_capacity_candidates", "pool_update_report"):
        _write(shared / "logs_data/experience_pool/daily" / day / f"{name}.json", [] if name == "observations" else {})
    return run


class DailySourcesTests(TestCase):
    def setUp(self):
        self.shared = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.day = "2026-12-24"
        self.run = seed_sources(self.shared, self.day)
        self.start = self.run["started_ns"] + 60 * 10**9
        self.hour = daily.DAY_NS // 24
        self.gaps = []
        self.copied = {}

    def collect(self):
        def add(path, relative):
            self.assertNotIn(relative, self.copied)
            self.copied[relative] = path.read_bytes()
        return daily.collect(self.shared, self.day, add, self.gaps.append)

    def test_old_unclosed_boot_does_not_contaminate_later_days(self):
        stale = dict(self.run, started_ns=self.start - daily.DAY_NS, stopped_ns=None, boot_id="stale")
        root = self.shared / "server_logs/stale"
        _write(root / "run.json", stale)
        _write(root / "stop_bound.json", {"not_running_by_ns": self.start})
        self.assertEqual(self.collect()["boot_ids"], ["boot-1"])
        self.assertFalse(self.gaps)
        _write(root / "stop_bound.json", {"not_running_by_ns": self.start+1})
        self.copied.clear()
        self.assertIn("stale", self.collect()["boot_ids"])
        self.assertTrue(any("停止上界" in gap for gap in self.gaps))

    def test_unchanged_day_is_self_contained(self):
        result = self.collect()
        self.assertFalse(self.gaps)
        self.assertEqual(len(result["timeline"]), 1)
        self.assertEqual(result["timeline"][0]["at_ns"], self.start)
        self.assertIn(f'config_versions/{self.run["config_id"]}/files/lib/road_info.json', self.copied)
        self.assertIn(f'experience_history/{self.run["experience_id"]}/files/{daily.TABLE}', self.copied)
        self.assertIn("experience_pool/runs/2026-12-23.json", self.copied)
        self.assertIn("experience_pool/online_experience_samples.json", self.copied)

    def test_boot_change_pool_switch_and_midnight_boundary(self):
        e2 = _experience(self.shared, "E2")
        b = _config(self.shared, "B")
        at = self.start + self.hour * 16
        self.run["stopped_ns"] = at
        _write(self.shared / "server_logs/boot-1/run.json", self.run)
        next_run = dict(self.run, boot_id="boot-2", started_ns=at, stopped_ns=None, config_id=b, experience_id=e2,
                        release=dict(version="3.0.1224.0", commit="b" * 40))
        _write(self.shared / "server_logs/boot-2/run.json", next_run)
        _event(self.shared, daily.EXPERIENCE, at_ns=self.start + 12 * self.hour, id=e2, boot_id="boot-1")
        _event(self.shared, daily.CONFIG, at_ns=self.start + 15 * self.hour, id=b, previous=self.run["config_id"])
        _event(self.shared, daily.CONFIG, at_ns=self.start + daily.DAY_NS, id="c" * 64, previous=b)
        rows = self.collect()["timeline"]
        self.assertFalse(self.gaps)
        self.assertEqual([r["config_id"] for r in rows], [self.run["config_id"]] * 2 + [b, b])
        self.assertEqual([r["experience_id"] for r in rows], [self.run["experience_id"]] + [e2] * 3)
        self.assertEqual(rows[-1]["commit"], "b" * 40)
        self.assertIn("releases/boot-2/run.json", self.copied)

    def test_wrong_source_day_and_corruption_are_not_filled_from_today(self):
        report = self.shared / "experience_pool/runs" / "2026-12-23.json"
        _write(report, {"source_date": "2026-12-24", "status": "completed_table_updated"})
        _write(self.shared / daily.CONFIG / self.run["config_id"] / "files/lib/road_info.json", {"bad": 0})
        _write(self.shared / "config/lib/road_info.json", {"current": 1})
        result = self.collect()
        self.assertIsNone(result["timeline"][0]["config_id"])
        self.assertFalse(result["learning"])
        self.assertFalse(any(k.endswith("road_info.json") for k in self.copied))
        self.assertTrue(any("来源日" in gap for gap in self.gaps))

    def test_uncommitted_tail_and_unavailable_pool_are_explicit(self):
        with (self.shared / daily.CONFIG / "events.jsonl").open("ab") as stream:
            stream.write(b'{"at_ns":0}')
        _event(self.shared, daily.EXPERIENCE, at_ns=self.start + 1, id=None, boot_id="boot-1")
        result = self.collect()
        self.assertIsNone(result["timeline"][-1]["experience_id"])
        self.assertTrue(any("未闭合" in gap for gap in self.gaps))

    def test_ignore_same_day_report_and_next_day_pool(self):
        next_run = dict(self.run, started_ns=self.start + daily.DAY_NS + 60 * 10**9,
                        stopped_ns=None, boot_id="boot-later", pool="experience_reviews/job-2/candidate")
        _write(self.shared / "server_logs/boot-later/run.json", next_run)
        _write(self.shared / "experience_pool/runs/2026-12-24.json", {"source_date": self.day})
        result = self.collect()
        self.assertFalse(self.gaps)
        self.assertEqual(result["boot_ids"], ["boot-1"])
        self.assertEqual(result["learning"][0]["run"], "experience_pool/runs/2026-12-23.json")
        self.assertNotIn("experience_pool/runs/2026-12-24.json", self.copied)
        self.assertNotIn("releases/boot-later/run.json", self.copied)

    def test_missing_source_data_does_not_include_leftover_learning_files(self):
        for status in ("skipped_missing_source_data", "waiting_complete_source_pair"):
            with self.subTest(status):
                self.copied.clear()
                _write(self.shared / "experience_pool/runs/2026-12-23.json",
                       dict(source_date="2026-12-23", status=status))
                result = self.collect()
                self.assertEqual([], self.gaps)
                self.assertEqual(result["learning"][0]["status"], status)
                self.assertIn("未产出", result["warnings"][0])
                self.assertFalse(any("observations.json" in k for k in self.copied))

    def test_pending_samples_block_complete_export(self):
        _write(self.shared / "experience_pool/online_experience_samples.json",
               {"state": {"pending_publication": True}})
        self.collect()
        self.assertTrue(any("待发布" in gap for gap in self.gaps))

    def test_reject_sensitive_keys_and_symlink(self):
        value = dict(self.run, flags={"NACOS_PASSWORD": "not-a-real-value"})
        _write(self.shared / "server_logs/boot-1/run.json", value)
        table = self.shared / daily.EXPERIENCE / self.run["experience_id"] / "files" / daily.TABLE
        table.unlink()
        table.symlink_to(self.shared / "server_logs/boot-1/run.json")
        self.collect()
        self.assertTrue(self.gaps)
        self.assertFalse(any(b"not-a-real-value" in data for data in self.copied.values()))
