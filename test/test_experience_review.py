"""单包链路只读原池，测试使用临时目录和合成日文件，实际执行日更入口。"""

from contextlib import redirect_stdout
from datetime import datetime, timedelta
import fcntl
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import shutil
import tarfile
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo

from tools import experience_review as review


def fixture(parent):
    version, shared = parent / "AITC-V3.0.test", parent / "shared"
    (version / "tools").mkdir(parents=True)
    for key in review.CONFIG:
        (version / key).parent.mkdir(exist_ok=True)
        shutil.copyfile(review.ROOT / key, version / key)
    (version / ".env").write_text(
        "AITC_DATA_ROOT=../shared\nAITC_EXPERIENCE_VERSIONS_DIR=../shared/experience_versions\n"
        "AITC_MODEL_API_KEY=fixture-only\n"
    )
    # 与源码及编译目录共用同一套库，无需复制应用或生产配置。
    (version / "tools/backfill_experience.py").write_text(
        f"import sys\nsys.path.insert(0, {str(review.ROOT)!r})\n"
        "from tools.backfill_experience import main\nraise SystemExit(main())\n"
    )
    review._save(version / "release-info.json", {"commit": "a" * 40})
    for path in (review.TABLE, review.ROLLING, review.SAMPLES, review.MANIFEST, review.TIMETABLE):
        (shared / path).parent.mkdir(parents=True, exist_ok=True)
        review._save(shared / path, {})
    for path in (review.TABLE, review.SAMPLES):
        Path(str(shared / path) + ".lock").touch()
    review._save(shared / review.TIMETABLE, {"roads": {}})
    active = shared / review.MANIFEST.parent / "experience_v1.json"
    previous = active.with_name("experience_v1_previous.json")
    for path in (active, previous):
        review._save(path, {})
    review._save(shared / review.MANIFEST, {
        "runtime_path": str(shared / review.TABLE),
        "version_path": str(active), "rollback_version_path": str(previous),
        "active_sha256": review._canonical_hash({}), "previous_sha256": review._canonical_hash({}),
    })
    return version, shared


def make_logs(shared, day):
    start = int(datetime.combine(day, datetime.min.time(), ZoneInfo("Asia/Shanghai")).timestamp())
    for kind in ("flow", "extend"):
        path = shared / "logs_data" / kind / f"{day}_{kind}.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps({"AITC_SYS_TS": t, "sensitive": "raw-only"}) + "\n"
                                for t in (start + 1, start + 86399)))


class ExperienceReviewTest(TestCase):
    def setUp(self):
        parent = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.version, self.shared = fixture(parent)
        self.yesterday = review._today() - timedelta(days=1)
        self.stdout = self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch.dict(os.environ, {}, clear=True))

    def prepare(self, expected=0, **kwargs):
        code = review.prepare(self.version, self.shared, self.shared, **kwargs)
        self.assertEqual(code, expected, self.stdout.getvalue())
        work, = (self.shared / "experience_reviews").iterdir()
        return work

    def test_actual_backfill_return_and_explicit_selection_only(self):
        make_logs(self.shared, self.yesterday)
        env = self.version / ".env"
        original = env.read_bytes()
        before = {p: review._sha(p) for p in self.shared.rglob("*") if p.is_file()}
        work = self.prepare()
        self.assertEqual(original, env.read_bytes())
        from lib.road_groups import TONGZHOU
        self.assertIn(f"通州{len(TONGZHOU)}个", self.stdout.getvalue())
        report = review._read(work / review.REPORT)
        self.assertEqual(report["commit"], "a" * 40)
        with tarfile.open(work / (work.name + ".tar.gz")) as archive:
            self.assertEqual(set(archive.getnames()), {review.REPORT, *report["files"]})
            self.assertIn(f"candidate/experience_pool/runs/{self.yesterday}.json", archive.getnames())
            for name, digest in report["files"].items():
                data = archive.extractfile(name).read()
                self.assertEqual(sha256(data).hexdigest(), digest)
                self.assertNotIn(b"raw-only", data)
                self.assertNotIn(b"fixture-only", data)
        candidate = review.check(self.version, self.shared, work)
        self.assertEqual(original, env.read_bytes())
        self.assertEqual(review._read(candidate / review.MANIFEST)["runtime_path"], str(candidate / review.TABLE))
        review._select(self.version, candidate)
        self.assertEqual(review._source(self.version, self.shared, None), candidate)
        newer = self.version.with_name("AITC-Vnext")
        newer.mkdir()
        (newer / ".env").write_bytes(original)
        with self.assertRaisesRegex(ValueError, "在用编号"):
            review._source(newer, self.shared, None)
        self.assertEqual(review._source(newer, self.shared, work.name), candidate)
        self.assertEqual(review._source(newer, self.shared, "shared"), self.shared)
        for key, path in review._paths(candidate).items():
            self.assertIn(f"{key}={path}\n", env.read_text())
        self.assertEqual(before, {p: review._sha(p) for p in before})
        with self.assertRaisesRegex(ValueError, "再次切换"):
            review._select(self.version, candidate)

    def test_collect_only_is_whitelisted_and_cannot_be_selected(self):
        (self.shared / review.TABLE.parent / "unrelated.json").write_text("private")
        with patch.object(review, "_run", side_effect=AssertionError):
            work = self.prepare(collect_only=True)
        self.assertFalse((work / "candidate").exists())
        with tarfile.open(work / (work.name + ".tar.gz")) as archive:
            self.assertNotIn("before/experience_pool/unrelated.json", archive.getnames())
            self.assertIn("before/" + str(review.SAMPLES), archive.getnames())
        with self.assertRaisesRegex(ValueError, "已完成"):
            review.check(self.version, self.shared, work)

    def test_first_publication_only_has_a_prospective_rollback_path(self):
        manifest = review._read(self.shared / review.MANIFEST)
        Path(manifest["rollback_version_path"]).unlink()
        manifest["previous_sha256"] = None
        review._save(self.shared / review.MANIFEST, manifest)
        make_logs(self.shared, self.yesterday)
        work = self.prepare()
        review.check(self.version, self.shared, work)
        self.assertNotIn("previous.json", str(review._read(work / review.REPORT)["files"]))
        manifest["previous_sha256"] = review._canonical_hash({"previous": True})
        review._save(self.shared / review.MANIFEST, manifest)
        with self.assertRaises(FileNotFoundError):
            review.prepare(self.version, self.shared, self.shared)

    def test_missing_history_still_reports_no_activation(self):
        work = self.prepare(1)
        self.assertTrue((work / (work.name + ".tar.gz")).is_file())
        self.assertIn("未找到今天以前", self.stdout.getvalue())
        with self.assertRaisesRegex(ValueError, "已完成"):
            review.check(self.version, self.shared, work)

    def test_inherited_run_without_yesterday_logs_is_not_coverage(self):
        make_logs(self.shared, self.yesterday - timedelta(days=1))
        runs = self.shared / "experience_pool/runs"
        runs.mkdir()
        review._save(runs / f"{self.yesterday}.json", {})
        work = self.prepare(1)
        self.assertIn("缺少昨天", review._read(work / review.REPORT)["blocked"])

    def test_mutation_after_replay_requires_recheck(self):
        make_logs(self.shared, self.yesterday)
        work = self.prepare()
        for path, message in (
            (self.shared / review.SAMPLES, "旧版经验"),
            (self.shared / review.TIMETABLE, "时段快照"),
            (self.version / review.CONFIG[0], "路口配置"),
            (work / "candidate" / review.ROLLING, "候选文件"),
            (next((self.shared / "logs_data/flow").iterdir()), "历史日志"),
        ):
            with self.subTest(path=path):
                data = path.read_bytes()
                path.write_bytes(data + b"\n")
                with self.assertRaisesRegex(ValueError, message):
                    review.check(self.version, self.shared, work)
                path.write_bytes(data)
        with patch.object(review, "_today", return_value=self.yesterday + timedelta(days=2)):
            with self.assertRaisesRegex(ValueError, "跨日"):
                review.check(self.version, self.shared, work)

    def test_writer_busy_and_broken_manifest_are_blocked(self):
        with Path(str(self.shared / review.SAMPLES) + ".lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaisesRegex(ValueError, "正在更新"):
                review.prepare(self.version, self.shared, self.shared)
        review._save(self.shared / review.TABLE, {"unexpected": True})
        with self.assertRaisesRegex(ValueError, "指纹"):
            review.prepare(self.version, self.shared, self.shared)

    def test_reject_unrelated_path_and_ambient_override(self):
        with self.assertRaisesRegex(ValueError, "编号无效"):
            review._review(self.shared, "../other")
        with patch.dict(os.environ, {"AITC_FLOW_ALLOCATOR_SHADOW_TABLE": "/other"}):
            with self.assertRaisesRegex(ValueError, "路径覆盖"):
                review._select(self.version, self.shared)
