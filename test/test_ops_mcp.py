"""独立 stdio 子进程持有合成结果仓。仅测试夹具可以改变自身授权版本。"""

from functools import partial
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from anyio.from_thread import start_blocking_portal
from mcp import Client, StdioServerParameters

from agents.harness import AgentHarness
from agents.mcp_server import create_mcp_server
from agents.observation_queries import GENERATED
from agents.ops_backend import ReadScope, authorized_diagnostics
from agents.ops_conversation import handle_conversation
from agents.ops_mcp import SCOPE_META, StdioPlanBackend
from agents.ops_memory import OpsMemory
from datahub import ConfigService, MemoryQueryLayer, ResultWarehouse, ShortTermMemory
from models import ModelGateway
from models.providers import MockProvider
from models.schemas import ModelResponse


ROAD = "1900001"
OTHER = "1900002"
ARGS = {"cross_id": ROAD}


def _serve(folder):
    warehouse = ResultWarehouse()
    service = MemoryQueryLayer(ShortTermMemory(), warehouse, ConfigService())
    frame = dict(id=ROAD, programID="3", phase=[{"duration": 0}, {"duration": 53}])
    warehouse.replace([{"additional": {"tlLogic": frame}}], batch_id=f"child-{os.getpid()}")
    revision = folder / "revision"
    snapshot = service.result_snapshot

    def read(cross_id):
        with (folder / "reads").open("a") as stream:
            stream.write("read\n")
        if revision.read_text() == "fail":
            raise ValueError("private-detail")
        if revision.read_text() == "expire":
            revision.write_text("revoked")
        return snapshot(cross_id)

    def scope():
        return ReadScope("test-core", revision.read_text(), {ROAD: "演示路口"}, {GENERATED})

    service.result_snapshot = read
    create_mcp_server(authorized_diagnostics(service, allowed_tools={GENERATED}),
                      plan_scope_provider=scope).run()


class StdioPlanTests(unittest.TestCase):
    def setUp(self):
        self.folder = root = Path(self.enterContext(TemporaryDirectory()))
        self.revision = root / "revision"
        self.revision.write_text("r1")
        self.reads = root / "reads"
        self.reads.touch()
        self.store = OpsMemory(root / "ops.db", ttl_seconds=600)
        self.addCleanup(self.store.close)
        self.local = Mock()
        self.params = StdioServerParameters(
            command=sys.executable, args=["-B", "-m", "test.test_ops_mcp", str(root)],
            cwd=str(Path(__file__).resolve().parents[1]),
            env={"AITC_DIAGNOSTIC_LOG_DIR": str(root), "AITC_DATA_ROOT": str(root)},
        )

    def connect(self, portal, client):
        self.backend = StdioPlanBackend(client, portal)
        provider = MockProvider()
        provider.invoke = Mock(return_value=ModelResponse(content=json.dumps({"goals": [GENERATED]})))
        self.agent = AgentHarness(query_service=self.local, ops_backend=self.backend, ops_gateway=ModelGateway(provider))

    def ask(self):
        return handle_conversation(self.agent, dict(memory={"new": True}, request_text="演示路口最近生成的配时"),
                                   self.store, "operator")

    def confirm(self, plan):
        memory = plan["meta"]["memory"]
        body = dict(memory=dict(conversation_id=memory["conversation_id"], after_turn=memory["turn"]),
                    approval=dict(plan["data"]["approval"], action="confirm"))
        return handle_conversation(self.agent, body, self.store, "operator")

    def test_reject_unscoped_or_extra_tools_at_startup(self):
        registry = authorized_diagnostics(self.local, allowed_tools={GENERATED, "query_latest_send"})
        for invalid in (registry, None):
            with self.assertRaises(ValueError):
                create_mcp_server(invalid, plan_scope_provider=Mock())

    def test_child_warehouse_confirmation_and_disconnect(self):
        with start_blocking_portal() as portal, portal.wrap_async_context_manager(
            Client(self.params, read_timeout_seconds=10)
        ) as client:
            self.connect(portal, client)
            tools = portal.call(client.list_tools).tools
            self.assertEqual([t.name for t in tools], [GENERATED])
            self.assertEqual(list(tools[0].input_schema["properties"]), ["cross_id"])
            plan = self.ask()
            self.assertEqual(plan["data"]["status"], "confirmation_required")
            self.assertEqual(self.reads.read_text(), "")
            found = self.confirm(plan)
            self.assertEqual(found["data"]["status"], "published")
            self.assertEqual(found["data"]["plan"], {"program": "3", "greens": [0, 53]})
            self.assertRegex(found["data"]["batch_id"], r"^child-[0-9]+$")
            self.assertNotEqual(found["data"]["batch_id"], f"child-{os.getpid()}")
            self.assertNotIn("test-core", str(found))
            self.assertEqual(self.reads.read_text(), "read\n")
            stale = self.ask()
            self.revision.write_text("r2")
            self.assertEqual(self.confirm(stale)["data"]["status"], "clarify")
            self.assertEqual(self.reads.read_text(), "read\n")
        failed = self.agent.handle_query(dict(intent=GENERATED, **ARGS))
        self.assertEqual(failed["status"], "error")
        self.local.result_snapshot.assert_not_called()

    def test_recheck_at_core_including_bypassed_client_and_mid_read_revocation(self):
        with start_blocking_portal() as portal, portal.wrap_async_context_manager(
            Client(self.params, read_timeout_seconds=10)
        ) as client:
            self.connect(portal, client)
            ref = self.backend.scope().ref
            for args, expected in ((ARGS, None), (ARGS, "old"), (dict(cross_id=OTHER), ref),
                                   (dict(ARGS, scope_ref=ref), ref), (dict(ARGS, all_roads=True), ref)):
                with self.subTest(args=args, expected=expected):
                    reply = portal.call(partial(client.call_tool, GENERATED, args, meta={SCOPE_META: expected}))
                    self.assertTrue(reply.is_error)
            with self.assertRaises(PermissionError):
                self.backend.invoke_scoped("green_wave.update", ARGS, expected_scope=ref)
            self.assertEqual(self.reads.read_text(), "")
            for value in ("expire", "fail"):
                self.revision.write_text(value)
                result = self.agent.handle_query(dict(intent=GENERATED, **ARGS))
                self.assertEqual(result["status"], "error")
                self.assertNotIn("private-detail", str(result))
                self.assertNotIn("child-", str(result))
            self.assertEqual(self.reads.read_text(), "read\nread\n")
            self.local.result_snapshot.assert_not_called()


if __name__ == "__main__":
    _serve(Path(sys.argv[1]))
