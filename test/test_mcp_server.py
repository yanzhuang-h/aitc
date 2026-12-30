"""MCP 服务器（方向A）测试：统一注册中心 + stdio 客户端联通验证。"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import unittest
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYTHON = sys.executable

from agents.mcp_server import build_unified_registry, create_mcp_server

#: MCP 默认保留已有查询，不注册配时生成或控制策略。
EXPECTED_TOOLS = [
    "query_latest_report",
    "query_latest_plan",
    "query_latest_send",
    "query_flow_passages",
    "query_learning_evidence",
    "query_flow_membership",
    "query_round_green_wave",
    "query_round_send",
    "diagnose_round",
    "query_recent_runtime_data",
    "query_runtime_history",
    "query_latest_results",
    "query_config",
    "query_config_pool",
    "query_experience_pool",
]
NOT_EXPOSED = [
    "generate_single_intersection_signal_timing",
    "generate_intersection_plan",
    "get_timetable_plan",
    "process_all_intersections",
]


class TestBuildUnifiedRegistry(unittest.TestCase):
    """统一注册中心装配测试。"""

    def test_stdio_catalogs_without_trial_assembly(self):
        """新进程屏蔽试算装配，走两个真实 stdio 入口，仅替换阻塞读写循环。"""
        probe = """
import asyncio
import sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
for module in ("agents.tools", "app.core.tools.signal_timing", "core.signal_timing", "tools"):
    sys.modules[module] = None
from agents.mcp_server import build_unified_registry, main
from contracts.read_scope import DIAGNOSTICS
from mcp.server.mcpserver import MCPServer

registry = build_unified_registry()
assert len(registry) == 15 and len(DIAGNOSTICS) == 9
servers = []
with patch.object(MCPServer, "run", lambda server: servers.append(server)):
    sys.argv = ["agents/mcp_server.py"]
    main()
    sys.argv.append("--diagnostics-only")
    main()
full, restricted = servers
for server, allowed in ((full, set(registry.names())), (restricted, DIAGNOSTICS)):
    tools = asyncio.run(server.list_tools())
    expected = [s for s in registry.all_specs() if s.name in allowed]
    assert [(t.name, t.description, t.input_schema) for t in tools] == [
        (s.name, s.description, s.parameters) for s in expected
    ]
assert "generate_single_intersection_signal_timing" not in registry
assert registry.invoke("query_latest_results", {"limit": 1})["status"] == "ok"

# 命中决策会走延迟导入。缺少复算材料时，应当保留历史记录和明确的缺项。
import json, os
from pathlib import Path
from tempfile import TemporaryDirectory
with TemporaryDirectory() as root:
    os.environ["AITC_DIAGNOSTIC_LOG_DIR"] = root
    args = dict(cross_id="1700035", date="2026-11-25")
    row = dict(event="aitc.decision", intersection_id=args["cross_id"], batch_id="one",
               input_timestamp="2026-11-25T08:00:00+08:00", status="withheld")
    Path(root, "server.log").write_text(json.dumps(row), encoding="utf-8")
    assert registry.invoke("query_learning_evidence", args)["data"]["status"] == "missing"
    answer = registry.invoke("diagnose_round", dict(args, time="08:00"))["data"]
    assert answer["status"] == "located" and answer["batch_id"] == "one"
    assert answer["replay"]["status"] == "unavailable" and answer["replay"]["needed"]
    assert "runtime.replay" not in sys.modules
    from runtime.replay import load_capture
    assert "runtime.application" not in sys.modules
    sample = Path(root, "capture.jsonl")
    sample.write_text(json.dumps({"AITC_SYS_TS": 1764000000}), encoding="utf-8")
    records, _ = load_capture(sample, "tcp")
    assert len(records) == 1 and records[0].timestamp_basis == "AITC_SYS_TS"
"""
        result = subprocess.run([PYTHON, "-I", "-B", "-c", probe, str(ROOT)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_registry_contains_all_tools(self) -> None:
        registry = build_unified_registry()
        names = registry.names()
        self.assertEqual(names, EXPECTED_TOOLS)

    def test_read_tools_ignore_invalid_model_settings_but_not_invalid_core_settings(self):
        with patch.dict("os.environ", {"AITC_LLM_TIMEOUT_SECONDS": "bad"}):
            self.assertCountEqual(build_unified_registry().names(), EXPECTED_TOOLS)
            with patch.dict("os.environ", {"AITC_TCP_PORT": "0"}):
                with self.assertRaisesRegex(ValueError, "tcp_port"):
                    build_unified_registry()

    def test_read_actions_and_legacy_trial_are_distinct(self):
        from agents.tools import DataQueryTools
        from core.queries.diagnostics import authorized_diagnostics

        trial = "generate_single_intersection_signal_timing"
        actions = {"runtime.recent": "query_recent_runtime_data", "runtime.history": "query_runtime_history",
                   "results.latest": "query_latest_results", "config.get": "query_config"}
        registry = build_unified_registry()
        queries = object()
        readonly = DataQueryTools(queries, read_only=True)
        legacy = DataQueryTools(queries)
        self.assertEqual(registry.actions(), actions)
        self.assertEqual(readonly.actions(), actions)
        self.assertEqual(legacy.actions(), {**actions, "signal.timing.single": trial})
        self.assertEqual(readonly.tool_schemas(), registry.tool_schemas())
        self.assertEqual(legacy.tool_schemas()[:-1], registry.tool_schemas())
        self.assertEqual(legacy.registry.names(), [*EXPECTED_TOOLS, trial])
        with self.assertRaises(ValueError):
            create_mcp_server(legacy.registry)
        with self.assertRaises(ValueError):
            create_mcp_server(registry, plan_scope_provider=lambda: None)
        generated = authorized_diagnostics(queries, allowed_tools={"query_latest_plan"})
        plan = create_mcp_server(generated, plan_scope_provider=lambda: None)
        self.assertEqual([t.name for t in asyncio.run(plan.list_tools())], ["query_latest_plan"])

    def test_mixed_registry_rejected_before_publication(self):
        registry = build_unified_registry()
        registry.register("green_wave.update", "不允许暴露", {}, self.fail)
        with self.assertRaisesRegex(ValueError, "只读"):
            create_mcp_server(registry)

    def test_invoke_lightweight_tool(self) -> None:
        """直接调用一个无必填参数的工具。"""
        registry = build_unified_registry()
        result = registry.invoke("query_latest_results", {"limit": 3})
        self.assertIsInstance(result, dict)
        self.assertIn("status", result)
        self.assertEqual(result["status"], "ok")

    def test_schemas_valid(self) -> None:
        """每个工具都带合法的 JSON Schema 参数定义。"""
        registry = build_unified_registry()
        for spec in registry.all_specs():
            self.assertEqual(spec.parameters.get("type"), "object")
            self.assertIsInstance(spec.parameters.get("properties"), dict)


class TestMcpServerOverStdio(unittest.TestCase):
    """通过 stdio 客户端真实启动子进程验证 list_tools / call_tool。"""

    def test_list_and_call_tools(self) -> None:
        async def run() -> None:
            from mcp import Client, StdioServerParameters

            params = StdioServerParameters(
                command=PYTHON,
                args=[str(ROOT / "agents" / "mcp_server.py")],
                cwd=str(ROOT),
            )
            async with Client(params) as client:
                tools = await client.list_tools()
                self.assertEqual([tool.name for tool in tools.tools], EXPECTED_TOOLS)
                for name in NOT_EXPOSED:
                    denied = await client.call_tool(name, {})
                    self.assertTrue(denied.is_error, name)
                for spec in build_unified_registry().all_specs():
                    exposed = next(t.input_schema for t in tools.tools if t.name == spec.name)
                    for key in ("required", "additionalProperties"):
                        self.assertEqual(exposed.get(key), spec.parameters.get(key), spec.name)
                    self.assertCountEqual(exposed["properties"], spec.parameters["properties"])
                    for param, constraints in spec.parameters["properties"].items():
                        for key, value in constraints.items():
                            self.assertEqual(
                                exposed["properties"][param][key], value, (spec.name, param)
                            )
                flow = "query_flow_passages"
                args = {"date": "2026-11-25", "time": "08:00"}
                ask = await client.call_tool(flow, args)
                self.assertIn("clarify", str(ask.content))
                self.assertIn("query_trace_id", str(ask.content))
                for bad in ({"date": "SYNTHETIC_FIELD"}, {"cross_id": "SYNTHETIC_FIELD"}):
                    invalid = await client.call_tool(flow, dict(args, **bad))
                    self.assertNotIn("SYNTHETIC_FIELD", str(invalid.content))
                    self.assertTrue(invalid.is_error or "error" in str(invalid.content))
                history = "query_runtime_history"
                valid = await client.call_tool(
                    history, {"kind": "flow", "detail": "summary", "limit": 1}
                )
                self.assertFalse(valid.is_error)
                self.assertEqual(json.loads(valid.content[0].text)["status"], "ok")
                for args, field in [
                    ({"kind": "flow", "limit": 101}, "limit"),
                    ({"kind": "flow", "detail": "compact"}, "detail"),
                    ({"limit": 1}, "kind"),
                ]:
                    rejected = await client.call_tool(history, args)
                    self.assertTrue(rejected.is_error)
                    self.assertIn(field, rejected.content[0].text)
                query = next(tool for tool in tools.tools if tool.name == "query_latest_results")
                self.assertIn("limit", query.input_schema["properties"])
                result = await client.call_tool("query_latest_results", {"limit": 3})
                self.assertFalse(result.is_error)
                text = "".join(item.text for item in result.content if item.type == "text")
                self.assertIn("最新决策结果", text)

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
