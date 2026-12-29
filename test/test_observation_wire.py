"""只读观测的双端契约。使用临时目录与合成回执，禁止依赖用户日志。"""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from agents.ops_backend import ReadScope, ScopedDiagnostics
from agents.tools import DataQueryTools
from app.core.models import ToolResponse
from app.core.tool_registry import ToolRegistry
from contracts import observation as wire
from tools import release


class ObservationWireTests(unittest.TestCase):
    def test_import_order_and_service_boundary(self):
        probe = """
import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
if sys.argv[1] == "old_first":
    from agents import observation_contract as old
    from contracts import observation as wire
else:
    from contracts import observation as wire
    assert not {"app", "runtime", "datahub", "agents", "agent", "models", "core", "control", "mcp"} & sys.modules.keys()
    from agents import observation_contract as old
from agent.ops_time import BJ, observation_moment
from agent.ops_backend import register_observations
assert old.BJ is BJ and old._moment is observation_moment
assert old.register_observations is register_observations
assert "datahub" not in sys.modules
from datahub import classifier, flow_index
from agents import observation_queries
assert old.DataKind is classifier.DataKind is wire.DataKind
assert old.FLOW_ID is flow_index.FLOW_ID is wire.FLOW_ID
assert old.FIELDS is observation_queries.FIELDS is wire.FIELDS
assert old.TOOLS is observation_queries.TOOLS is wire.TOOLS
assert classifier.classify_data({"ycsb_xsfx": "U"}).kind is wire.DataKind.FLOW
"""
        for order in ("old_first", "new_first"):
            with self.subTest(guard=order):
                run = subprocess.run([sys.executable, "-I", "-B", "-c", probe, order],
                                     cwd=release.REPO, text=True, capture_output=True, timeout=30)
                self.assertEqual(run.returncode, 0, run.stderr)

    def test_plan_binding_and_beijing_cutoff_do_not_need_local_sources(self):
        from agent.ops_backend import register_observations
        from agent.ops_time import observation_moment
        from agents import observation_contract as legacy

        self.assertIsNone(observation_moment(None, None))
        self.assertEqual(observation_moment("2026-12-31", "23:59").isoformat(),
                         "2026-12-31T23:59:00+08:00")
        self.assertEqual(observation_moment("2027-01-01", "00:00:01").second, 1)
        for day, time in ((None, "08:00"), ("2026-12-29", None), ("2026-12-29", "8:00"),
                          ("2026-02-29", "08:00"), ("2026-12-29", "24:00")):
            with self.assertRaises(ValueError):
                observation_moment(day, time)
        backend = Mock()
        with patch("agents.observation_queries._local_handlers") as load:
            for bind in (legacy.register, register_observations):
                registry = ToolRegistry()
                with self.assertRaisesRegex(ValueError, "缺少查询后端"):
                    bind(registry, backend=None, plan_only=True)
                self.assertEqual(registry.names(), [])
                bind(registry, backend=backend, plan_only=True)
                self.assertEqual(registry.names(), [wire.GENERATED])
            with self.assertRaisesRegex(ValueError, "缺少本地观测处理器"):
                register_observations(ToolRegistry(), backend=None)
            load.assert_not_called()
            backend.scope.assert_not_called()
            backend.invoke_scoped.assert_not_called()

    def test_core_and_agent_shape_scope_and_serialization(self):
        name, road = wire.GENERATED, "1900001"
        args = {"cross_id": road}
        frame = {"id": road, "programID": "3", "phase": [{"duration": 0}, {"duration": 53}]}
        read = Mock(return_value=([{"additional": {"tlLogic": frame}}], "batch1"))
        local = DataQueryTools.register_diagnostics(ToolRegistry(), SimpleNamespace(result_snapshot=read))
        scope = ReadScope("fixture", "v1", {road: "示例"}, {name})
        core = ScopedDiagnostics(local, lambda: scope)
        agent = DataQueryTools.register_diagnostics(ToolRegistry(), backend=core)
        self.assertEqual(tuple(wire.TOOLS), (
            "query_latest_report", "query_latest_plan", "query_latest_send",
            "query_flow_passages", "query_learning_evidence", "query_flow_membership",
        ))
        self.assertEqual(wire.KINDS, (
            "flow", "queue", "stage", "heartbeat", "online", "latest", "extend",
            "overflow_warning", "radar", "radar_event", "boyan",
        ))
        for registry in (local, agent):
            schemas = {spec.name: spec.parameters for spec in registry.all_specs()}
            self.assertEqual({k: schemas[k] for k in wire.TOOLS}, {k: wire.parameters(k) for k in wire.TOOLS})
        for guard, tool, payload, failure in (
            ("type", name, {"cross_id": int(road)}, ValueError),
            ("missing", name, {}, ValueError),
            ("kind", wire.LATEST, dict(args, kind="history"), ValueError),
            ("scope_field", name, dict(args, scope="new"), ValueError),
            ("other_road", name, {"cross_id": "1900002"}, PermissionError),
            ("other_tool", wire.SENT, args, PermissionError),
        ):
            with self.subTest(guard=guard):
                with self.assertRaises(failure):
                    core.invoke_scoped(tool, payload, expected_scope=scope.ref)
                with self.assertRaises(failure):
                    agent.invoke(tool, payload)
        read.assert_not_called()
        with patch("agents.observation_queries.verified_day", return_value=None):
            reply = core.invoke_scoped(name, args, expected_scope=scope.ref)
            self.assertEqual(reply["data"]["plan"], {"program": "3", "greens": [0, 53]})
            self.assertEqual(json.loads(json.dumps(reply)), agent.invoke(name, args))
        with patch.object(local, "invoke", return_value=ToolResponse.error("private").to_dict()):
            failed = agent.invoke(name, args)
            self.assertEqual((failed["status"], failed["data"]), ("error", None))
            self.assertNotIn("private", json.dumps(failed))

    def test_distribution_contains_the_contract(self):
        root = release.REPO
        self.assertIn("contracts.observation", release.CRITICAL_IMPORTS)
        entry = ("contracts.observation", "contracts/observation.py")
        if (root / "release-info.json").is_file() and not (root / "requirements.txt").exists():
            self.assertFalse((root / entry[1]).exists())
            release._check_extensions(root, [entry])
            return
        from requirements import install_agent

        manifest = (root / "requirements/agent-files.txt").read_text().splitlines()
        self.assertIn(entry[1], manifest)
        self.assertFalse(any(path.startswith("datahub/") for path in manifest))
        with TemporaryDirectory() as tmp:
            source = Path(tmp)
            (source / "contracts").mkdir()
            (source / entry[1]).touch()
            self.assertIn(entry, release.collect_modules(source)[0])
            path = source / "requirements/agent-files.txt"
            path.parent.mkdir()
            for invalid in (set(manifest) - {entry[1]}, manifest + ["datahub/classifier.py"]):
                path.write_text("\n".join(invalid))
                with self.assertRaisesRegex(ValueError, "独立清单"):
                    install_agent.install(source / "target", source, "a" * 40, None)
