"""只读工具的注册约束、stdio 发现和真实调用必须一致。"""

import asyncio
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sys
import threading
from tempfile import TemporaryDirectory
import unittest

from jsonschema import Draft202012Validator
from mcp import Client, StdioServerParameters

from agents.mcp_server import create_mcp_server
from agents.observation_queries import LATEST, LEARNING, MEMBER, PASSAGES, SENT
from agents.tools import DataQueryTools
from app.core.tool_registry import ToolRegistry

ROOT = Path(__file__).resolve().parents[1]
ROAD = {"cross_id": "1700035"}
DAY = {"date": "2026-11-14"}
CLOCK = {"time": "08:00"}


class DiagnosticContractTests(unittest.TestCase):
    def test_local_and_backend_register_the_same_contract(self):
        from agents import observation_contract, observation_queries

        self.assertIs(observation_queries.plan_reply, observation_contract.plan_reply)
        self.assertIs(observation_queries.register, observation_contract.register)
        local = DataQueryTools.register_diagnostics(ToolRegistry())
        remote = DataQueryTools.register_diagnostics(ToolRegistry(), backend=local)
        self.assertEqual(remote.tool_schemas(), local.tool_schemas())
        self.assertTrue(all(callable(spec.handler) for spec in local.all_specs()))

    def test_registered_schema_accepts_exact_query_shapes(self):
        registry = DataQueryTools.register_diagnostics(ToolRegistry())
        validators = {}
        for spec in registry.all_specs():
            Draft202012Validator.check_schema(spec.parameters)
            validators[spec.name] = Draft202012Validator(
                spec.parameters, format_checker=Draft202012Validator.FORMAT_CHECKER
            )

        def check(name, valid, invalid):
            for allowed, rows in ((True, valid), (False, invalid)):
                for row in rows:
                    with self.subTest(name=name, row=row):
                        self.assertEqual(validators[name].is_valid(row), allowed)

        for name, base in ((LEARNING, DAY), (PASSAGES, DAY | CLOCK)):
            check(name,
                  [base | ROAD, base | ROAD | {"all_roads": False}, base | {"all_roads": True}],
                  [base, base | {"all_roads": False}, base | ROAD | {"all_roads": True}])
        check(LEARNING, [DAY | ROAD | {"batch_id": "B1", "review_id": "R1.0"}],
              [ROAD, DAY | {"all_roads": True, "batch_id": "B1"}, DAY | ROAD | {"review_id": "R..1"}])
        for name in (LATEST, SENT):
            check(name, [ROAD, ROAD | DAY | CLOCK, ROAD | DAY | {"time": "23:59:59"}],
                  [ROAD | DAY, ROAD | CLOCK, ROAD | DAY | {"time": "24:00"}])
        for name in DataQueryTools.ROUND_TOOLS:
            base = ROAD | DAY | CLOCK
            check(name, [base | {"platform_greens": [0, 35]}],
                  [base | {"platform_greens": row} for row in ([], [-1], [0] * 11)])
        linked = ROAD | {"batch_id": "B1"}
        check(MEMBER, [linked | {"observation_id": value}
                       for value in ("a" * 32, "2026-11-14_flow.txt#L1")],
              [linked | {"observation_id": "2026-11-14_flow.txt#L0"}])

    def test_blocking_diagnostics_run_off_loop_with_per_call_context(self):
        tag = ContextVar("tag")
        registry = ToolRegistry()
        spec = next(s for s in DataQueryTools.register_diagnostics(ToolRegistry()).all_specs() if s.name == LATEST)

        def lookup(cross_id):
            return {"status": "ok", "summary": tag.get(),
                    "data": {"cross_id": cross_id, "worker": threading.get_ident()}}

        registry.register(LATEST, spec.description, spec.parameters, lookup)
        server = create_mcp_server(registry)

        async def call(road):
            tag.set(road)
            result = await server.call_tool(LATEST, {"cross_id": road})
            reply = json.loads(result.content[0].text)
            self.assertEqual(reply["summary"], road)
            self.assertEqual(reply["data"]["cross_id"], road)
            self.assertNotEqual(reply["data"]["worker"], threading.get_ident())
            return reply["meta"]["trace"]["query_trace_id"]

        async def run():
            ids = await asyncio.gather(call("1700035"), call("1700036"))
            self.assertNotEqual(*ids)

        asyncio.run(run())

    def test_stdio_returns_clarification_without_query_or_rejects_invalid_scope(self):
        async def run(archive):
            server = StdioServerParameters(
                command=sys.executable, args=["-m", "agents.mcp_server", "--diagnostics-only"],
                cwd=str(ROOT), env={**os.environ, "AITC_DIAGNOSTIC_LOG_DIR": archive},
            )
            async with Client(server) as client:
                schemas = {s.name: s.input_schema for s in (await client.list_tools()).tools}
                registry = DataQueryTools.register_diagnostics(ToolRegistry())
                self.assertIn("只读诊断", client.instructions)
                self.assertCountEqual(schemas, registry.names())
                denied = await client.call_tool("process_all_intersections", {"plans": {}})
                self.assertTrue(denied.is_error)
                for spec in registry.all_specs():
                    for keyword in ("required", "oneOf", "dependentRequired", "additionalProperties"):
                        self.assertEqual(schemas[spec.name].get(keyword), spec.parameters.get(keyword))
                for name, args in ((LEARNING, DAY), (PASSAGES, DAY | CLOCK)):
                    reply = await client.call_tool(name, args)
                    data = json.loads(reply.content[0].text)
                    self.assertEqual(data["data"]["status"], "clarify")
                    self.assertEqual([s["name"] for s in data["meta"]["trace"]["steps"]], ["route", "return"])
                for name, args in (
                    (LEARNING, DAY | ROAD | {"all_roads": True}),
                    (LEARNING, DAY | {"all_roads": True, "batch_id": "B1"}),
                    (LEARNING, ROAD | {"date": "2026-02-30"}),
                    (LEARNING, DAY | ROAD | {"review_id": "PRIVATE..ID"}),
                    (LATEST, ROAD | CLOCK),
                    (SENT, ROAD | DAY),
                    ("diagnose_round", ROAD | DAY | CLOCK | {"platform_greens": [-1]}),
                ):
                    with self.subTest(name=name, args=args):
                        reply = await client.call_tool(name, args)
                        self.assertTrue(reply.is_error)
                        self.assertIn(name, reply.content[0].text)
                        self.assertNotIn("PRIVATE", reply.content[0].text)
                for scope in (ROAD, {"all_roads": True}):
                    reply = await client.call_tool(LEARNING, DAY | scope)
                    data = json.loads(reply.content[0].text)
                    self.assertFalse(reply.is_error)
                    self.assertEqual(data["data"]["status"], "missing")
                    self.assertEqual(data["meta"]["trace"]["steps"][1]["arguments"], DAY | scope)

        with TemporaryDirectory() as archive:
            asyncio.run(run(archive))
