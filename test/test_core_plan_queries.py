"""只读结果查询必须使用宿主提供的仓和同批证据。"""
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from agents import observation_queries as legacy
from agents.ops_backend import authorized_diagnostics
from core.queries import plans
from datahub import MemoryQueryLayer, ResultWarehouse, ShortTermMemory


class CorePlanQueryTests(TestCase):
    def test_injected_warehouse_and_legacy_snapshot(self):
        road = "1900001"
        plan = {"program": "3", "greens": [0, 53]}
        frame = {"id": road, "programID": "3", "phase": [{"duration": 0}, {"duration": 53}]}
        row = {"additional": {"tlLogic": frame}}
        warehouse = ResultWarehouse()
        warehouse.replace([row], batch_id="live-e1")
        live = MemoryQueryLayer(ShortTermMemory(), warehouse, Mock())
        old_read = Mock(return_value=([{"additional": {"tlLogic": {"id": "1900002"}}}, row], "old-e1"))
        old = SimpleNamespace(result_snapshot=old_read)
        with patch("datahub.archive.verified_day", return_value=None) as active_day, \
                patch.object(plans, "latest_plan", wraps=plans.latest_plan) as lookup, \
                patch.object(warehouse, "snapshot_with_batch", side_effect=AssertionError("全仓读取")):
            for guard, service, batch in (("live", live, "live-e1"), ("legacy", old, "old-e1")):
                with self.subTest(guard=guard):
                    lookup.reset_mock()
                    tools = authorized_diagnostics(service, allowed_tools={legacy.GENERATED})
                    result = tools.invoke(legacy.GENERATED, {"cross_id": road})
                    self.assertEqual(result, legacy.plan_reply(road, "published", batch, plan))
                    lookup.assert_called_once_with(service, road, archived=False)
        self.assertEqual(active_day.call_count, 2)
        old_read.assert_called_once_with()

    def test_day_and_unavailable_do_not_report_live_evidence(self):
        service = Mock()
        with patch.object(legacy, "verified_day", return_value={"day": "2026-12-24"}):
            self.assertEqual(legacy.ObservationQueries(service).generated("1900001"),
                             legacy.plan_reply("1900001", "partial"))
        service.result_snapshot.assert_not_called()
        self.assertEqual(plans.latest_plan(None, "1900001", archived=False), ("unavailable", None, None))
        service.result_snapshot.return_value = ([], "not-evidence")
        self.assertEqual(plans.latest_plan(service, "1900001", archived=False), ("no_match", None, None))

    def test_imports_do_not_start_a_service_or_fork_the_frame_projection(self):
        code = """
import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
if sys.argv[1] == "old_first":
    from agents import observation_queries
from core.queries import plans
if sys.argv[1] == "new_first":
    assert not {"agents", "agent", "datahub", "mcp", "models"} & sys.modules.keys()
from agents import observation_queries, round_diagnosis
assert observation_queries._frame is round_diagnosis._frame is plans.project_frame
assert observation_queries.plans is plans
"""
        for order in ("old_first", "new_first"):
            with self.subTest(guard=order):
                result = subprocess.run([sys.executable, "-I", "-B", "-c", code, order],
                                        cwd=Path(__file__).resolve().parents[1], text=True,
                                        capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
