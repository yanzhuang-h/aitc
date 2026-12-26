"""指定已导入日包时，总控只读取包内证据，不回退到在线服务。"""
from datetime import date, timedelta
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from agents.observation_queries import ObservationQueries
from agents.ops_backend import ReadScope
from agents.ops_plan import Ask, roads_for
from agents.round_replay import replay_batch
from datahub import archive
from datahub.learning_evidence import learning_evidence
from test.test_daily_logs import DAY, seed_logs
from test.test_daily_sources import seed_sources
from tools import daily_export


class DayDiagnosisTests(TestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        shared = base / "shared"
        seed_sources(shared, DAY)
        seed_logs(shared, DAY)
        self.root = base / DAY
        self.root.mkdir()
        manifest, _ = daily_export.collect(shared, DAY, self.root)
        daily_export._write_manifest(self.root, manifest)
        self.enterContext(patch.dict(os.environ, AITC_DIAGNOSTIC_LOG_DIR=str(self.root)))
        self.previous = str(date.fromisoformat(DAY) - timedelta(days=1))

    def test_selected_backend_takes_priority_over_imported_day_without_local_retry(self):
        host = Mock(roads={"999": "宿主"})
        host.backend.scope.return_value = ReadScope("demo", "r1", {"888": "业务端"}, set())
        self.assertEqual(roads_for(host), {"888": "业务端"})
        host.backend.scope.side_effect = TimeoutError()
        with self.assertRaises(Ask):
            roads_for(host)

    def test_no_host_service_config_or_replay(self):
        service = Mock(roads={"999": "宿主"}, backend=None)
        ObservationQueries(service).generated("9000001")
        service.result_snapshot.assert_not_called()
        self.assertNotIn("999", roads_for(service))
        self.assertEqual("unavailable", replay_batch(self.root, {}, "9000001")["status"])

    def test_log_scope_and_recheck(self):
        files = archive.daily_files(DAY)
        self.assertEqual(self.root / f"{DAY}_flow.txt", files["flow"])
        self.assertIn(b"aitc.config_batch", next(archive._full_scan(files["trace"]))[1])
        with self.assertRaises(ValueError):
            archive.diagnostic_root(self.previous)
        files["flow"].write_bytes(b"tampered")
        with self.assertRaises(ValueError):
            archive.daily_files(DAY)

    def test_previous_learning_day_is_not_a_log_day(self):
        prior = learning_evidence(self.root, road=None, day=self.previous)
        self.assertEqual("completed_pool_updated_no_table_change", prior["run_status"])
        self.assertEqual("missing", learning_evidence(self.root, road=None, day=DAY)["status"])
        result = learning_evidence(self.root, road="9000001", day=self.previous, batch_id="old")
        self.assertEqual("missing", result["status"])
        self.assertEqual([], result["sources"])
