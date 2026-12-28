"""单口 MCP 工厂的权限、目录和业务读取边界。"""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from mcp.server.mcpserver.exceptions import ToolError

from app.core.tool_registry import ToolRegistry
from contracts.observation import GENERATED, parameters
from contracts.read_scope import ReadScope, SCOPE_META
from core.mcp.plan_server import create_plan_server
from core.queries.diagnostics import authorized_diagnostics


class PlanServerBoundaryTests(TestCase):
    def test_selects_single_tool_without_full_assembly(self):
        script = """
import asyncio
from pathlib import Path
import sys
sys.path.insert(0, str(Path.cwd()))
from contracts.observation import GENERATED, parameters
from core.queries.diagnostics import authorized_diagnostics
if sys.argv[1] == "old":
    from agents.mcp_server import create_mcp_server as create
else:
    from core.mcp.plan_server import create_plan_server as create
    assert "agents" not in sys.modules
def no_grant():
    raise AssertionError("发现工具不能取用户目录或触发业务读取")
registry = authorized_diagnostics(object(), allowed_tools={GENERATED})
server = create(registry, plan_scope_provider=no_grant)
tool, = asyncio.run(server.list_tools())
assert tool.name == GENERATED and tool.input_schema == parameters(GENERATED)
blocked = {"agent", "agents.ops_agent", "agents.tools", "agents.observation_queries", "datahub", "models", "runtime"}
assert not blocked & sys.modules.keys(), blocked & sys.modules.keys()
"""
        for side in ("old", "core"):
            with self.subTest(guard=side):
                result = subprocess.run([sys.executable, "-I", "-B", "-c", script, side],
                                        cwd=Path(__file__).resolve().parents[1], text=True,
                                        capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_only_valid_scope_reaches_host_handler(self):
        road, service = "1900001", Mock()
        service.result_snapshot.return_value = ([], None)
        scope = ReadScope("fixture", "v1", {road: "甲"}, {GENERATED})
        registry = authorized_diagnostics(service, allowed_tools={GENERATED})
        grant = Mock(return_value=scope)
        server = create_plan_server(registry, plan_scope_provider=grant)
        args = {"cross_id": road}
        ctx = SimpleNamespace(request_context=SimpleNamespace(meta={SCOPE_META: scope.ref}))
        bad = ToolRegistry()
        bad.register(GENERATED, "wrong", dict(parameters(GENERATED), additionalProperties=True), self.fail)
        with self.assertRaises(ValueError):
            create_plan_server(bad, plan_scope_provider=grant)
        for label, name, values, current in (
            ("unknown", "query_latest_send", args, scope),
            ("extra", GENERATED, dict(args, all_roads=True), scope),
            ("road", GENERATED, {"cross_id": "1900002"}, scope),
            ("all", GENERATED, args, replace(scope, all_roads=True)),
            ("many", GENERATED, args, replace(scope, roads={road: "甲", "1900002": "乙"})),
            ("renewed", GENERATED, args, replace(scope, revision="v2")),
        ):
            with self.subTest(guard=label):
                grant.return_value = current
                with self.assertRaises(ToolError):
                    asyncio.run(server.call_tool(name, values, ctx))
                service.result_snapshot.assert_not_called()
        with patch("datahub.archive.verified_day", return_value=None):
            with self.subTest(guard="during"):
                grant.side_effect = [scope, replace(scope, revision="v2")]
                with self.assertRaises(ToolError):
                    asyncio.run(server.call_tool(GENERATED, args, ctx))
                service.result_snapshot.assert_called_once_with()
            with self.subTest(guard="valid"):
                grant.side_effect = None
                grant.return_value = scope
                result = asyncio.run(server.call_tool(GENERATED, args, ctx))
                item, = result.content
                self.assertEqual(json.loads(item.text)["data"]["status"], "no_match")
                self.assertEqual(service.result_snapshot.call_count, 2)
