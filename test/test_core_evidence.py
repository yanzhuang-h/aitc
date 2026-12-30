"""完整诊断目录与单口入口共用证据，授权子集和追踪互不污染。"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
from unittest import TestCase
from unittest.mock import Mock, patch

from contracts.observation import GENERATED, TOOLS
from contracts.read_scope import DIAGNOSTICS, ROUND_TOOLS, SEND
from core.queries import diagnostics
from infra.evidence_trace import step
from infra.tool_registry import ToolRegistry


class CoreEvidenceTests(TestCase):
    def test_full_core_and_remote_agent_are_independent(self):
        probe = """
import sys
sys.path.insert(0, sys.argv[1])
from contracts.read_scope import DIAGNOSTICS, ROUND_TOOLS
from contracts.observation import TOOLS
if sys.argv[2] == 'server':
    from core.queries.diagnostics import authorized_diagnostics
    registry = authorized_diagnostics(object(), allowed_tools=DIAGNOSTICS)
    from core.queries import round_diagnosis, round_replay, green_wave_evidence
    from datahub import learning_evidence
    from core.queries import learning
    assert learning_evidence.matched_experience_seconds is round_diagnosis.matched_experience_seconds
    assert learning_evidence.matched_experience_seconds is learning.matched_experience_seconds
    blocked = {'agent', 'agents', 'model', 'models', 'evaluation', 'mcp', 'tools.check_online_learning'}
else:
    from agent.ops_backend import register_diagnostics
    from infra.tool_registry import ToolRegistry
    registry = register_diagnostics(ToolRegistry(), backend=object())
    blocked = {'agents', 'core', 'app', 'runtime', 'datahub', 'models'}
assert registry.names() == [*TOOLS, *ROUND_TOOLS]
assert not blocked & sys.modules.keys(), blocked & sys.modules.keys()
"""
        for side in ("server", "client"):
            result = subprocess.run([sys.executable, "-I", "-B", "-c", probe,
                                     str(Path(__file__).resolve().parents[1]), side],
                                    text=True, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_authorized_subset_matches_legacy_and_archive_does_not_use_live(self):
        from agents.tools import DataQueryTools

        service = Mock()
        legacy = DataQueryTools.register_diagnostics(ToolRegistry(), service)
        full = diagnostics.authorized_diagnostics(service, allowed_tools=DIAGNOSTICS)
        self.assertEqual(full.names(), [*TOOLS, *ROUND_TOOLS])
        self.assertEqual(full.tool_schemas(), legacy.tool_schemas())
        subset = diagnostics.authorized_diagnostics(service, allowed_tools={GENERATED, SEND})
        self.assertEqual(subset.names(), [GENERATED, SEND])
        self.assertEqual(diagnostics.authorized_diagnostics(service, allowed_tools=set()).names(), [])
        with self.assertRaises(ValueError):
            diagnostics.authorized_diagnostics(service, allowed_tools={"query_config"})
        with self.assertRaises(KeyError):
            subset.invoke("diagnose_round", {})
        with patch("agents.observation_queries.verified_day", return_value={"day": "2026-12-29"}):
            reply = subset.invoke(GENERATED, {"cross_id": "1900001"})
            self.assertEqual(reply["data"]["status"], "partial")
            self.assertEqual(legacy.invoke(GENERATED, {"cross_id": "1900001"}), reply)
            service.result_snapshot.assert_not_called()

    def test_trace_bound_to_query_and_restored_on_error(self):
        from agent.ops_trace import query_trace
        from core.queries import observations

        def marker():
            with step("outside") as record:
                return record.get("step_id")

        with patch.object(observations, "verified_day", return_value=True), \
                patch.object(observations, "read_rows", return_value=iter(["hit"])), \
                ThreadPoolExecutor(max_workers=1) as pool:
            with self.assertRaisesRegex(ValueError, "stop"):
                with query_trace(include_nested=True) as trace, step("parent") as parent:
                    self.assertIsNone(pool.submit(marker).result(timeout=5))
                    with query_trace() as nested:
                        self.assertIs(trace, nested)
                        self.assertEqual(list(observations._flow_rows(Path("2026-12-29_flow.txt"), {}, {})), ["hit"])
                    raise ValueError("stop")
        outer, lookup = trace["steps"]
        self.assertIs(outer, parent)
        self.assertEqual(lookup["parent_step_id"], outer["step_id"])
        self.assertEqual((lookup["name"], lookup["mode"]), ("flow_lookup", "scan"))
        self.assertIsNone(marker())
