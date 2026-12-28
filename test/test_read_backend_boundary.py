"""整包直查、单口授权和独立客户端的调用边界。"""
from dataclasses import replace
from pathlib import Path
import subprocess
import sys
from unittest import TestCase
from unittest.mock import Mock, patch

from agent import ops_backend as client
from agents import ops_backend as legacy
from app.core.models.tool_response import plan_reply
from contracts.observation import GENERATED, parameters
from contracts.read_scope import ReadScope
from core.queries import diagnostics


class ReadBackendBoundaryTests(TestCase):
    def test_service_and_client_import_in_isolation(self):
        script = """
import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
from contracts.observation import GENERATED, parameters
if sys.argv[1] == "core":
    from core.queries.diagnostics import authorized_diagnostics
    registry = authorized_diagnostics(object(), allowed_tools={GENERATED})
    assert registry.names() == [GENERATED]
    assert registry.all_specs()[0].parameters == parameters(GENERATED)
    blocked = {"agents", "agent", "models", "runtime", "mcp", "datahub"}
else:
    from agents.ops_backend import read_handler
    from agents.plan_bridge import PlanBackend
    assert read_handler(GENERATED, parameters(GENERATED), None, object()) is not None
    blocked = {"core", "datahub", "runtime", "agents.observation_queries"}
assert not blocked & sys.modules.keys(), blocked & sys.modules.keys()
"""
        for side in ("client", "core"):
            with self.subTest(guard=side):
                run = subprocess.run([sys.executable, "-I", "-B", "-c", script, side],
                                     cwd=Path(__file__).resolve().parents[1], text=True,
                                     capture_output=True, timeout=30)
                self.assertEqual(run.returncode, 0, run.stderr)

    def test_shared_binding_rechecks_and_no_fallback(self):
        self.assertIs(legacy, client)
        self.assertIs(legacy.authorized_diagnostics, diagnostics.authorized_diagnostics)
        self.assertIs(legacy.ScopedDiagnostics, diagnostics.ScopedDiagnostics)
        road = "1900001"
        service, local = Mock(), Mock(side_effect=AssertionError("不应读取本地仓"))
        service.result_snapshot.return_value = ([], None)
        registry = legacy.authorized_diagnostics(service, allowed_tools={GENERATED})
        scope = ReadScope("test", "v1", {road: "甲"}, {GENERATED})
        grant = Mock(return_value=scope)
        server = diagnostics.ScopedDiagnostics(registry, grant)
        args = {"cross_id": road}
        direct = client.read_handler(GENERATED, parameters(GENERATED), local, registry)
        remote = client.read_handler(GENERATED, parameters(GENERATED), local, server)
        with patch("datahub.archive.verified_day", return_value=None):
            with self.subTest(guard="direct"):
                self.assertEqual(direct(**args), plan_reply(road, "no_match"))
                service.result_snapshot.assert_called_once_with()
            with self.subTest(guard="binding"), legacy.bind_scope(scope.ref):
                with client.bind_scope("stale"):
                    with self.assertRaises(PermissionError):
                        remote(**args)
                    with self.assertRaises(PermissionError):
                        direct(**args)
                self.assertEqual(remote(**args), plan_reply(road, "no_match"))
                self.assertEqual(service.result_snapshot.call_count, 2)
            with self.subTest(guard="revoked"):
                grant.side_effect = [scope, scope, replace(scope, revision="v2")]
                with self.assertRaises(PermissionError):
                    remote(**args)
                self.assertEqual(service.result_snapshot.call_count, 3)
        with self.subTest(guard="archive"), patch("datahub.archive.verified_day", return_value={"day": "2026-12-24"}):
            self.assertEqual(direct(**args), plan_reply(road, "partial"))
            self.assertEqual(service.result_snapshot.call_count, 3)
        local.assert_not_called()
