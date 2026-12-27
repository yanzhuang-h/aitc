"""只经临时回环连接受限 Core。无模型、无业务下发。"""
import asyncio
from importlib import import_module
import json
from pathlib import Path
from secrets import token_hex
import subprocess
import sys
from unittest import TestCase
from unittest.mock import Mock, patch

from agents.mcp_server import create_mcp_server
from agents.ops_backend import ReadScope
from agents.plan_bridge import PlanBackend, PlanBridge
from agents.ops_mcp import SCOPE_URI
from contracts.observation import GENERATED
from core.mcp import plans
from datahub import MemoryQueryLayer, ResultWarehouse, ShortTermMemory


class CorePlanMcpTests(TestCase):
    def test_scope_resource_reads_each_grant_without_function_decorator(self):
        server = Mock(spec_set=["add_resource"])
        current = Mock(side_effect=[
            ReadScope("test", "v1", {"1900001": "A"}, {GENERATED}),
            ReadScope("test", "v2", {"1900002": "B"}, {GENERATED}),
            PermissionError("revoked"),
        ])
        plans.register_scope(server, SCOPE_URI, current)
        current.assert_not_called()
        server.add_resource.assert_called_once()
        resource, = server.add_resource.call_args.args
        self.assertEqual((resource.uri, resource.name, resource.mime_type),
                         (SCOPE_URI, "read_scope", "application/json"))
        for revision, roads in (("v1", {"1900001": "A"}), ("v2", {"1900002": "B"})):
            with self.subTest(guard=revision):
                self.assertEqual(json.loads(asyncio.run(resource.read())), dict(
                    source="test", revision=revision, roads=roads, tools=[GENERATED], all_roads=False,
                ))
        with self.subTest(guard="revoked"), self.assertRaises(PermissionError):
            asyncio.run(resource.read())

    def test_scoped_bridge_uses_live_warehouse_and_rejects_stale_grant(self):
        token, road = token_hex(32), "1900001"
        batch = "e2-" + token_hex(8)
        scope = ReadScope("e2", "v1", {road: "样例"}, {GENERATED})
        warehouse = ResultWarehouse()
        service = MemoryQueryLayer(ShortTermMemory(), warehouse, Mock())
        # 在编译包中 create_mcp_server 定义在私有入口，不能仅 patch 外层包装。
        server = import_module(create_mcp_server.__module__)
        with patch.object(server, "build_unified_registry", side_effect=AssertionError("新建了空仓")), \
                patch.object(plans, "plan_caller", wraps=plans.plan_caller) as bind:
            bridge = PlanBridge(service, grants={token: scope}).start()
        try:
            bind.assert_called_once()
            backend = PlanBackend(port=bridge.port, token=token)
            ref = backend.scope().ref
            args = {"cross_id": road}
            with self.subTest(guard="empty"):
                reply = backend.invoke_scoped(GENERATED, args, expected_scope=ref)
                self.assertEqual(reply["data"]["status"], "no_match")
            frame = {"id": road, "programID": "7", "phase": [{"duration": 0}, {"duration": 41}]}
            warehouse.replace([{"additional": {"tlLogic": frame}}], batch_id=batch)
            with self.subTest(guard="live"):
                reply = backend.invoke_scoped(GENERATED, args, expected_scope=ref)
                self.assertEqual(reply["data"]["batch_id"], batch)
                self.assertEqual(reply["data"]["plan"], {"program": "7", "greens": [0, 41]})
            with self.subTest(guard="other"), self.assertRaises(ConnectionError):
                backend.invoke_scoped(GENERATED, {"cross_id": "1900002"}, expected_scope=ref)
            bridge.grant(token, scope)
            with self.subTest(guard="stale"), self.assertRaises(ConnectionError):
                backend.invoke_scoped(GENERATED, args, expected_scope=ref)
        finally:
            bridge.stop()
        with self.subTest(guard="offline"), self.assertRaises(ConnectionError):
            backend.invoke_scoped(GENERATED, args, expected_scope=ref)

    def test_optional_adapter_and_client_are_independent(self):
        probe = """
import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
if sys.argv[1] == "client":
    from agents.plan_bridge import PlanBackend
    assert "core" not in sys.modules
else:
    from core.mcp import plans
    assert not {"agents", "agent", "mcp", "models", "datahub"} & sys.modules.keys()
"""
        for side in ("client", "core"):
            with self.subTest(guard=side):
                result = subprocess.run([sys.executable, "-I", "-B", "-c", probe, side],
                                        cwd=Path(__file__).resolve().parents[1], text=True,
                                        capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
