"""独立登录只绑定单口查询；整包在模型关闭时仍保留本地只读服务。"""
from pathlib import Path
import subprocess
import sys
from unittest import TestCase
from unittest.mock import Mock, patch

from agent.harness import AgentHarness
from app.core.tool_registry import ToolRegistry
from contracts.observation import GENERATED
from contracts.read_scope import DIAGNOSTICS


class AgentShellBoundaryTests(TestCase):
    def test_single_login_imports_no_traffic_implementation(self):
        probe = """
from pathlib import Path
import sys
from unittest.mock import Mock
sys.path.insert(0, str(Path.cwd()))
from agents.plan_cli import main
from agent.plan_service import _Login
from contracts.tool_response import plan_reply
from contracts.observation import GENERATED
from contracts.read_scope import ReadScope
scope = ReadScope("core", "v1", {"1900001": "甲"}, {GENERATED})
backend = Mock()
backend.scope.return_value = scope
backend.invoke_scoped.return_value = plan_reply("1900001", "no_match")
login = _Login(backend, None)
assert login.harness.intent_registry.names() == ["ops_query", GENERATED]
assert login.harness.ops_agent.registry.names() == [GENERATED]
assert login.harness.traffic_handlers is None
status, reply = login.query(dict(intent=GENERATED, cross_id="1900001"), None)
assert status == 200 and reply["data"]["status"] == "no_match"
backend.invoke_scoped.assert_called_once_with(GENERATED, {"cross_id": "1900001"}, expected_scope=scope.ref)
blocked = {"agents.observation_contract", "agents.ops_backend", "agents.round_diagnosis",
           "app", "app.core.traffic_handlers", "agents.tools", "agents.qwen_agent", "agents.observation_queries",
           "core", "control", "datahub", "runtime", "safety"}
assert not blocked & sys.modules.keys(), blocked & sys.modules.keys()
"""
        run = subprocess.run([sys.executable, "-I", "-B", "-c", probe], cwd=Path(__file__).resolve().parents[1],
                             text=True, capture_output=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_cannot_mix_plan_login_with_legacy_capabilities(self):
        for guard, settings in (
            ("unbound", dict(ops_backend=None)), ("unscoped", dict(ops_backend=ToolRegistry())),
            ("control", dict(signal_timing_tool=Mock())), ("fallback", dict(ops_fallback=True)),
            ("legacy", dict(ops_planning=False)), ("local", dict(query_service=Mock())),
        ):
            with self.subTest(guard=guard), self.assertRaises(ValueError):
                AgentHarness(**(dict(ops_backend=Mock(), ops_plan_only=True, ops_fallback=False) | settings))

    def test_full_host_retains_queries_and_parser_without_model(self):
        from agents import qwen_agent
        from agent.models import answer_json

        self.assertIs(qwen_agent._parse_json_response, answer_json._parse_json_response)
        self.assertIsNone(qwen_agent._parse_json_response('{"tool":"A","tool":"B"}'))
        service, timing = Mock(), Mock()
        service.result_snapshot.return_value = ([], None)
        harness = AgentHarness(query_service=service, signal_timing_tool=timing)
        self.assertIs(harness.signal_timing_tool, timing)
        self.assertEqual(set(harness.ops_agent.registry.names()), DIAGNOSTICS)
        self.assertTrue({"signal_timing", "green_wave.update"} <= set(harness.intent_registry.names()))
        with self.assertRaises(ValueError):
            harness.handle_query({"intent": "signal_timing", "cross_id": "1900001"})
        with patch("agents.observation_queries.verified_day", return_value=None):
            reply = harness.handle_query({"intent": GENERATED, "cross_id": "1900001"})
        self.assertEqual(reply["data"]["status"], "no_match")
        service.result_snapshot.assert_called_once_with()
        timing.generate.assert_not_called()
