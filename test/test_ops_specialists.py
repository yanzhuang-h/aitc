"""只读 Core 注册表与可选专家复核，均不启用真实控制、模型或网络。"""

import asyncio
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
import unittest
from unittest.mock import patch

from agents.harness import AgentHarness
from agents.mcp_server import create_mcp_server
from agents.observation_queries import GENERATED
from agents.ops_agent import OpsAgent
from agents.ops_backend import authorized_diagnostics
from agents.ops_memory import OpsMemory
from agents.ops_plan import build
from agents.ops_routing import QueryTurn, SEND, WAVE
from agents.ops_specialists import Specialists
from agents.ops_trace import query_trace
from datahub import ConfigService, MemoryQueryLayer, ResultWarehouse, ShortTermMemory
from models import ModelGateway
from models.providers import MockProvider
from models.schemas import ModelResponse
from runtime.http_server import HttpRuntimeServer


ROAD = {"cross_id": "1700035"}
SINGLE = "SingleIntersectionAgent"


class ReviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {"LANGFUSE_SECRET_KEY": "", "LANGFUSE_PUBLIC_KEY": "",
                                                    "AITC_OPS_FALLBACK_MODEL": ""}))
        self.warehouse = ResultWarehouse()
        self.core = MemoryQueryLayer(ShortTermMemory(), self.warehouse, ConfigService())
        self.registry = authorized_diagnostics(self.core, allowed_tools=[GENERATED, WAVE])
        self.supervisor = OpsAgent(registry=self.registry, roads={ROAD["cross_id"]: "新华东街与滨河中路"})
        self.specialists = Specialists(self.registry)
        self.calls = []

    def publish(self):
        frame = {"id": ROAD["cross_id"], "programID": "3", "phase": [{"duration": 28}, {"duration": 53}]}
        self.warehouse.replace([{"additional": {"tlLogic": frame}}], batch_id="b1")

    def query(self):
        plan = build(self.supervisor, dict(goals=[GENERATED], arguments=ROAD, excluded=[], conditional=[]))
        turn = QueryTurn(confirmed=plan, approved_until=monotonic() + 60)
        return turn, self.supervisor.run({}, turn=turn)

    async def reviewer(self, task):
        self.calls.append(task)
        return "consistent"

    def register(self, handler=None):
        self.specialists.register(SINGLE, tools=[GENERATED], model="local-8b", handler=handler or self.reviewer)

    async def review(self, turn, reply, *, seconds=1, budget=64):
        return await self.specialists.review(SINGLE, turn, reply, deadline=monotonic() + seconds, token_budget=budget)

    async def test_authorized_mcp_subset_preserves_core_warehouse_and_schema(self):
        from mcp.server.mcpserver.exceptions import ToolError

        server = create_mcp_server(self.registry)
        self.publish()
        tools = await server.list_tools()
        self.assertCountEqual([t.name for t in tools], [GENERATED, WAVE])
        self.assertEqual(next(t for t in tools if t.name == GENERATED).input_schema["required"], ["cross_id"])
        result = await server.call_tool(GENERATED, ROAD)
        self.assertEqual(json.loads(result.content[0].text)["data"]["plan"]["greens"], [28, 53])
        for name in ("process_all_intersections", SEND):
            with self.assertRaises(ToolError):
                await server.call_tool(name, ROAD)
        with self.assertRaises(ValueError):
            authorized_diagnostics(self.core, allowed_tools=[GENERATED, "process_all_intersections"])

    async def test_no_specialist_is_required_or_auto_registered(self):
        turn, reply = self.query()
        self.assertEqual(reply["status"], "ok")
        self.assertEqual((await self.review(turn, reply)).meta["error"], "unavailable")
        self.assertFalse(self.calls)
        self.assertEqual(reply["meta"]["trace"]["model_usage"]["calls"], 0)

    async def test_review_after_real_session_approval_does_not_repeat_or_change_the_query(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        store = OpsMemory(root / "sessions.sqlite3", ttl_seconds=600)
        self.addCleanup(store.close)
        proposal = ModelResponse(content=json.dumps({"goals": [GENERATED]}))
        harness = AgentHarness(ops_gateway=ModelGateway(MockProvider([proposal])),
                               ops_backend=self.registry, ops_roads=self.supervisor.roads)
        server = HttpRuntimeServer(host="127.0.0.1", port=0, ingestor=None, config_service=None,
                                   query_service=None, agent_harness=harness, ops_memory=store,
                                   session_scope=lambda headers: "operator")
        # 调用 HTTP 请求处理函数，不监听端口。仅观察宿主为本次确认生成的 QueryTurn。
        query = self.enterContext(patch.object(harness, "handle_query", wraps=harness.handle_query))
        invoke = self.enterContext(patch.object(self.registry, "invoke", wraps=self.registry.invoke))
        pending = server._generate_ops_query({"request_text": "1700035 最近一次生成的配时是什么"}, {})
        self.assertEqual(pending["data"]["status"], "confirmation_required")
        invoke.assert_not_called()
        ref = pending["meta"]["memory"]
        confirmation = {
            "memory": {"conversation_id": ref["conversation_id"], "after_turn": ref["turn"]},
            "approval": dict(pending["data"]["approval"], action="confirm"),
        }
        self.publish()
        reply = server._generate_ops_query(confirmation, {})
        turn = query.call_args.kwargs["turn"]
        self.assertEqual(reply["data"]["plan"]["greens"], [28, 53])
        self.assertEqual(turn.confirmed, pending["data"]["plan"])
        self.assertGreater(turn.approved_until, monotonic())
        before = deepcopy(reply)
        self.assertEqual((await self.review(turn, reply)).meta["error"], "unavailable")
        self.register()
        result = await self.review(turn, reply)
        self.assertEqual(result.data["verdict"], "consistent")
        task, = self.calls
        self.assertEqual(task.result_status, "published")
        self.assertEqual(task.facts, {"program": 3, "greens": (28, 53)})
        self.assertEqual(task.claim, task.facts)
        self.assertEqual(task.source, "result_warehouse")
        with self.assertRaises(TypeError):
            task.facts["program"] = 7
        self.assertLessEqual(self.calls[0].deadline, turn.approved_until)
        with patch("agents.ops_specialists.monotonic", return_value=turn.approved_until):
            self.assertEqual((await self.review(turn, reply)).meta["error"], "timeout")
        repeated = server._generate_ops_query(confirmation, {})
        self.assertEqual(repeated["meta"]["memory"]["state"], "conflict")
        self.assertEqual(len(self.calls), 1)
        invoke.assert_called_once_with(GENERATED, ROAD)
        self.assertEqual(reply, before)

    async def test_registered_callback_receives_only_approved_context_and_reference(self):
        self.register()
        turn, reply = self.query()
        before = deepcopy(reply)
        with query_trace() as trace:
            result = await self.review(turn, reply)
        self.assertEqual(reply, before)
        task, = self.calls
        self.assertEqual(task.arguments, ROAD)
        with self.assertRaises(TypeError):
            task.arguments["cross_id"] = "1700125"
        self.assertEqual((task.token_budget, task.model), (64, "local-8b"))
        self.assertFalse(hasattr(task, "registry"))
        event, = trace["steps"]
        ref = next(e["tool_call_id"] for e in reply["meta"]["trace"]["steps"] if e["name"] == "tool")
        self.assertEqual(event["evidence_ref"], f"{turn.trace_id}/{ref}")
        self.assertEqual(result.data["evidence_ref"], event["evidence_ref"])
        self.assertEqual(result.data["verdict"], "consistent")

    async def test_role_and_confirmed_scope_cannot_expand(self):
        for role, tool in (("MainAgent", GENERATED), (SINGLE, SEND), (SINGLE, WAVE),
                           ("GreenWaveAgent", GENERATED), ("RegionalCoordinationAgent", WAVE)):
            with self.assertRaises(ValueError):
                self.specialists.register(role, tools=[tool], model="local-8b", handler=self.reviewer)
        self.register()
        turn, reply = self.query()
        other, _ = self.query()
        self.assertEqual((await self.review(other, reply)).meta["error"], "scope")
        turn.arguments["batch_id"] = "B2"
        self.assertEqual((await self.review(turn, reply)).meta["error"], "scope")
        turn.arguments = {"cross_id": "1700125"}
        self.assertEqual((await self.review(turn, reply)).meta["error"], "scope")
        turn.arguments = dict(ROAD)
        turn.approved_until = monotonic() - 1
        self.assertEqual((await self.review(turn, reply)).meta["error"], "timeout")
        turn.approved_until = monotonic() + 1
        turn.confirmed = None
        self.assertEqual((await self.review(turn, reply)).meta["error"], "scope")
        self.assertFalse(self.calls)

    async def test_trace_and_turn_cannot_rewrite_the_original_call_together(self):
        self.register()
        for field in ("query_trace_id", "tool_call_id", "batch_id", "scope_ref"):
            with self.subTest(field=field):
                turn, reply = self.query()
                trace = reply["meta"]["trace"]
                event, = [s for s in trace["steps"] if s["name"] == "tool"]
                if field == "query_trace_id":
                    turn.trace_id = trace[field] = "a" * 32
                elif field == "tool_call_id":
                    turn.tool_call_id = event[field] = "b" * 32
                elif field == "batch_id":
                    reply["data"][field] = event[field] = "other"
                else:
                    turn.scope_ref = turn.confirmed["request"][field] = "c" * 64
                self.assertEqual((await self.review(turn, reply)).meta["error"], "scope")
        self.publish()
        turn, reply = self.query()
        event, = [s for s in reply["meta"]["trace"]["steps"] if s["name"] == "tool"]
        reply["data"]["batch_id"] = event["batch_id"] = "different"
        self.assertEqual((await self.review(turn, reply)).meta["error"], "scope")
        self.assertFalse(self.calls)

    async def test_deadline_and_bad_output_never_change_main_result(self):
        async def handler(task):
            self.calls.append(task)
            if len(self.calls) == 1:
                await asyncio.sleep(2)
            if len(self.calls) == 2:
                raise ValueError("private")
            return {"evidence_ref": "made-up", "action": "write"}

        self.register(handler)
        turn, reply = self.query()
        before = deepcopy(reply)
        self.assertEqual((await self.review(turn, reply, seconds=-1)).meta["error"], "timeout")
        self.assertEqual((await self.review(turn, reply, budget=0)).meta["error"], "failed")
        self.assertFalse(self.calls)
        self.assertEqual((await self.review(turn, reply, seconds=.01)).meta["error"], "timeout")
        for _ in range(2):
            result = await self.review(turn, reply)
            self.assertEqual(result.meta["error"], "failed")
            self.assertNotIn("private", str(result))
            self.assertNotIn("made-up", str(result))
        self.assertEqual(reply, before)
