"""回放仅登记启动快照，实际命中仍查批次证据。"""
import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app import paths
from importlib import import_module
from runtime.replay import ReplayError, run_worker
from tools.compare_release_replays import _conditions

_configuration_at_start = import_module(run_worker.__module__)._configuration_at_start


class ReplaySourcesTest(unittest.TestCase):
    experience = 'lib/experience_pool/online_experience.json'
    timetable = 'datahub/runtime/controller_timetable.json'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.settings = SimpleNamespace(green_wave_shadow_path=None)
        self.published = self.root / 'private-published.json'
        self.shadow = self.root / 'private-shadow.json'
        self.schedule = self.root / 'private-timetable.json'
        self.enterContext(patch.dict(os.environ, AITC_EXPERIENCE_RUNTIME_TABLE=str(self.published),
                                     AITC_FLOW_ALLOCATOR_SHADOW_TABLE=''))
        self.enterContext(patch.object(paths, 'CONTROLLER_TIMETABLE_PATH', self.schedule))

    def test_real_lookup_precedence_and_logical_keys(self):
        self.published.write_bytes(b'{}')
        self.shadow.write_bytes(b'{"shadow":1}')
        self.schedule.write_bytes(b'{"roads":{}}')
        with patch.object(paths, 'ROAD_INFO_PATH', self.published):
            files, missing = _configuration_at_start(self.settings)
        published = hashlib.sha256(self.published.read_bytes()).hexdigest()
        self.assertEqual(files['lib/road_info.json'], published)
        self.assertEqual(files[self.experience], published)
        self.assertEqual(files[self.timetable], hashlib.sha256(self.schedule.read_bytes()).hexdigest())
        self.assertNotIn(str(self.root), json.dumps([files, missing]))
        with patch.dict(os.environ, AITC_FLOW_ALLOCATOR_SHADOW_TABLE=str(self.shadow)):
            changed, _ = _configuration_at_start(self.settings)
        self.assertEqual(changed[self.experience], hashlib.sha256(self.shadow.read_bytes()).hexdigest())

    def test_absent_inputs_cannot_compare_equal_to_empty_files(self):
        absent, missing = _configuration_at_start(self.settings)
        for name in (self.experience, self.timetable):
            self.assertIn(name, missing)
            self.assertNotIn(name, absent)
        self.schedule.write_bytes(b'{}')
        present, _ = _configuration_at_start(self.settings)
        summary = dict(seed=37, round_interval_seconds=50, model_enabled=False, prediction_dir=None,
                       ingested_records=1, records_after_last_round=0,
                       rounds=[dict(round=1, result_count=1, decision_time=5, ingested_total=1)],
                       sources=[dict(sha256='0'*64, loaded_records=1, limit_per_file=10, truncated=False,
                                     invalid_lines=0, timestamp_bases={'received_at': 1})])
        self.assertNotEqual(_conditions(dict(summary, configuration_files_at_start=absent)),
                            _conditions(dict(summary, configuration_files_at_start=present)))

    def test_same_table_different_published_lane_coverage_is_not_the_same_input(self):
        from lib.data_ANS.experience_release import _canonical_hash
        table = {"1700036": {"D": {"50": [0, 0, 60]+[0]*7}}}
        self.published.write_text(json.dumps(table))
        manifest = self.root / "manifest.json"
        os.environ["AITC_EXPERIENCE_MANIFEST"] = str(manifest)
        def snapshot(digest, lanes):
            manifest.write_text(json.dumps({"active_sha256": digest,
                                            "seeded_point_lane_masks": {"1700036/D/50": lanes}}))
            return _configuration_at_start(self.settings)[0]

        unknown = snapshot("stale", [1, 2])
        partial = snapshot(_canonical_hash(table), [2])
        complete = snapshot(_canonical_hash(table), [1, 2])
        self.assertEqual(unknown[self.experience], complete[self.experience])
        self.assertNotEqual(partial, unknown)
        self.assertNotEqual(partial, complete)

    def test_unreadable_input_reports_only_logical_name(self):
        self.schedule.mkdir()
        with self.assertRaises(ReplayError) as failure:
            _configuration_at_start(self.settings)
        self.assertIn(self.timetable, str(failure.exception))
        self.assertNotIn(str(self.root), str(failure.exception))
