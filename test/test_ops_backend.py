"""只读工具能切到 Core 所在进程的查询边界，且不扩大工具清单。"""

import asyncio
import json
import unittest
from unittest.mock import Mock

from agents.harness import AgentHarness
from agents.mcp_server import create_mcp_server
from agents.observation_queries import GENERATED, LATEST, LEARNING, MEMBER, PASSAGES, SENT
from agents.ops_routing import DIAGNOSTICS, SEND, WAVE, WHY
from agents.tools import DataQueryTools
from app.core.models import ToolResponse
from app.core.tool_registry import ToolRegistry
from datahub import ConfigService, MemoryQueryLayer, ResultWarehouse, ShortTermMemory


ROAD = {"cross_id": "1700035"}
ROUND = dict(ROAD, date="2026-11-25", time="08:00")


class OpsBackendTests(unittest.TestCase):
    def test_read_backend_receives_only_registered_diagnostic_calls(self):
        backend = Mock(spec=ToolRegistry)
        backend.invoke.return_value = ToolResponse.ok(
            "无匹配", dict(ROAD, status="no_match"), meta={"approval": "not_trusted"},
        ).to_dict()
        registry = DataQueryTools.register_diagnostics(ToolRegistry(), backend=backend)
        self.assertEqual(registry.tool_schemas(), DataQueryTools.register_diagnostics(ToolRegistry()).tool_schemas())
        cases = {
            GENERATED: ROAD, LATEST: ROAD, SENT: ROAD, SEND: ROUND, WAVE: ROUND, WHY: ROUND,
            LEARNING: {"all_roads": True, "date": ROUND["date"]}, PASSAGES: ROUND,
            MEMBER: dict(ROAD, batch_id="b1", observation_id="a" * 32),
        }
        self.assertEqual(set(cases), DIAGNOSTICS)
        for name, args in cases.items():
            with self.subTest(name=name):
                reply = registry.invoke(name, args)
                backend.invoke.assert_called_with(name, args)
                self.assertNotIn("approval", reply["meta"])
                self.assertEqual(reply["data"]["status"], "no_match")
        with self.assertRaises(KeyError):
            registry.invoke("green_wave.delete", {})
        for args in (dict(ROUND, all_roads=True), dict(ROUND, date="2026-02-30"), dict(ROUND, path="/")):
            with self.assertRaises(ValueError):
                registry.invoke(PASSAGES, args)
        self.assertEqual(backend.invoke.call_count, len(cases))

    def test_warehouse_is_read_from_core_for_both_harness_and_mcp(self):
        warehouse = ResultWarehouse()
        service = MemoryQueryLayer(ShortTermMemory(), warehouse, ConfigService())
        core = DataQueryTools.register_diagnostics(ToolRegistry(), service)
        agent = AgentHarness(ops_backend=core)
        mcp = create_mcp_server(agent.ops_agent.registry)
        frame = {"id": ROAD["cross_id"], "programID": "3", "phase": [{"duration": 28}, {"duration": 53}]}
        # 在 Agent 初始化之后入仓，确保没有读取构造时拷贝的旧结果或独立的空仓。
        warehouse.replace([{"additional": {"tlLogic": frame}}], batch_id="b1")
        reply = agent.handle_query(dict(ROAD, intent=GENERATED))
        self.assertEqual(reply["data"]["batch_id"], "b1")
        self.assertEqual(reply["data"]["plan"]["greens"], [28, 53])
        self.assertEqual(reply["meta"]["trace"]["model_usage"]["calls"], 0)
        result = asyncio.run(mcp.call_tool(GENERATED, ROAD))
        self.assertEqual(json.loads(result.content[0].text)["data"], reply["data"])

    def test_backend_failure_never_falls_back_to_local_files_or_warehouse(self):
        backend, local = Mock(spec=ToolRegistry), Mock()
        agent = AgentHarness(query_service=local, ops_backend=backend)
        backend.invoke.side_effect = [TimeoutError("secret"), {}, {"status": "ok", "summary": "secret"}]
        for _ in range(3):
            result = agent.handle_query(dict(ROAD, intent=GENERATED))
            self.assertEqual(result["status"], "error")
            self.assertNotIn("secret", str(result))
        local.result_snapshot.assert_not_called()
        self.assertEqual(backend.invoke.call_count, 3)
