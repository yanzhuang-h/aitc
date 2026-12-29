"""整包的旧版数据查询沿用原工具名、范围和回包，Core 只读取宿主注入的数据。"""

from pathlib import Path
import subprocess
import sys
from unittest import TestCase
from unittest.mock import Mock

from agents.tools import DataQueryTools
from contracts.observation import TOOLS
from contracts.read_scope import ROUND_TOOLS
from core.queries.store import StoreQueries


NAMES = [
    "query_recent_runtime_data", "query_runtime_history", "query_latest_results",
    "query_config", "query_config_pool", "query_experience_pool",
]
TIMING = "generate_single_intersection_signal_timing"


class StoreQueryTests(TestCase):
    def test_core_reads_without_application_or_agent(self):
        probe = """
import sys
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
from core.queries.store import StoreQueries
reader = StoreQueries(SimpleNamespace(get_latest_results=lambda: [{"CrossId": "1999991"}]))
assert reader.query_latest_results(cross_id="1999991", detail="full")["data"] == [{"CrossId": "1999991"}]
assert not hasattr(reader, "generate_single_intersection_signal_timing")
blocked = {"app", "agent", "agents", "control", "datahub", "runtime", "models", "model",
           "mcp", "lib", "safety", "core.signal_timing", "core.queries.diagnostics"}
assert not blocked & sys.modules.keys(), blocked & sys.modules.keys()
"""
        run = subprocess.run([sys.executable, "-I", "-B", "-c", probe, str(Path(__file__).resolve().parents[1])],
                             text=True, capture_output=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_legacy_order_schema_and_read_only_boundary(self):
        service, trial = Mock(), Mock()
        legacy = DataQueryTools(service, trial, read_only=True)
        combined = DataQueryTools(service, trial)
        expected = [*TOOLS, *ROUND_TOOLS, *NAMES]
        self.assertEqual(legacy.registry.names(), expected)
        self.assertEqual(combined.registry.names(), [*expected, TIMING])
        self.assertEqual(DataQueryTools.READ_QUERIES, frozenset(NAMES))
        self.assertEqual(legacy.actions(), dict(zip(
            ("runtime.recent", "runtime.history", "results.latest", "config.get"), NAMES[:4],
        )))
        schemas = legacy.tool_schemas()
        self.assertEqual(schemas, combined.tool_schemas()[:-1])
        reads = schemas[-len(NAMES):]
        self.assertEqual(reads, [{k: v for k, v in item.items() if k != "action"}
                                 for item in StoreQueries.READ_SCHEMAS])
        reads[0]["parameters"]["properties"]["limit"]["maximum"] = 1
        self.assertEqual(legacy.tool_schemas()[-6]["parameters"]["properties"]["limit"]["maximum"], 100)
        self.assertEqual(legacy.invoke(TIMING)["status"], "error")
        self.assertEqual(trial.mock_calls, [])
        trial.generate.return_value = {"trial": "fixture"}
        reply = combined.invoke(TIMING, {"cross_id": "1999991", "traffic_vector": [1]})
        trial.generate.assert_called_once_with(cross_id="1999991", traffic_vector=[1])
        self.assertEqual(reply["data"], {"trial": "fixture"})
        self.assertEqual(service.mock_calls, [])

    def test_all_reads_share_the_injected_source(self):
        source = Mock()
        source.get_runtime_data.return_value = [{"payload": {"CrossId": "1999991", "raw": [8]}}]
        source.get_runtime_history.return_value = [{"kind": "queue"}]
        source.get_latest_results.return_value = [{"Cross_id": 1999991}]
        source.get_config_snapshot.return_value = {"b": 0, "a": 1}
        source.get_config_pool.return_value = [{"key": "setup", "value": {"flag": 1}}]
        source.get_experience.return_value = [{"key": "older"}, {"key": "new", "value": {"time": 3}}]
        tools = DataQueryTools(source, read_only=True)
        direct = StoreQueries(source)
        history = dict(kind="queue", intersection_id="1999991", start_at="08:00", end_at="08:01", limit=100)
        cases = [
            (dict(kind="flow"), "runtime_cache"),
            (dict(**history, detail="full"), "runtime_repository"),
            (dict(cross_id="1999991", detail="full"), "result_warehouse"),
            (dict(resource="road", cross_id="1999991"), "config_service"),
            (dict(namespace="signal"), "config_pool"),
            (dict(category="peak", limit=1), "experience_pool"),
        ]
        results = []
        for name, (args, origin) in zip(NAMES, cases, strict=True):
            reply = tools.invoke(name, args)
            self.assertEqual(reply, getattr(direct, name)(**args))
            self.assertEqual(reply["status"], "ok")
            self.assertEqual(reply["meta"]["source"], origin)
            results.append(reply["data"])
        source.get_runtime_data.assert_called_with("flow", limit=20)
        source.get_runtime_history.assert_called_with(
            "queue", intersection_id="1999991", start_at="08:00", end_at="08:01", limit=100,
        )
        source.get_config_snapshot.assert_called_with("road", cross_id="1999991")
        source.get_config_pool.assert_called_with(key=None, namespace="signal")
        source.get_experience.assert_called_with(key=None, category="peak")
        self.assertEqual(results[0]["items"][0]["identifiers"], {"CrossId": "1999991"})
        self.assertNotIn("payload", results[0]["items"][0])
        self.assertEqual(results[1], [{"kind": "queue"}])
        self.assertEqual(results[2], [{"Cross_id": 1999991}])
        self.assertEqual(results[3]["keys"], ["a", "b"])
        self.assertEqual(results[4]["items"][0]["value_fields"], ["flag"])
        self.assertEqual([r["key"] for r in results[5]["items"]], ["new"])

    def test_conflicting_ids_and_invalid_limits_do_not_widen_results(self):
        source = Mock()
        frame = {"additional": {"tlLogic": {"id": "1999991"}}}
        source.get_latest_results.return_value = [
            {"cross_id": "1999991"}, frame, {**frame, "CrossId": "1999992"}, {"intersection_id": "1999992"},
        ]
        reader = StoreQueries(source)
        reply = reader.query_latest_results(limit=1, detail="full", cross_id="1999991")
        self.assertEqual(reply["data"], [frame])
        reply["data"][0]["additional"]["tlLogic"]["id"] = "other"
        self.assertEqual(frame["additional"]["tlLogic"]["id"], "1999991")
        for value, message in ((False, "limit must be an integer"), (0, "limit must be between 1 and 100"),
                               (101, "limit must be between 1 and 100")):
            self.assertEqual(reader.query_recent_runtime_data("flow", limit=value),
                             {"status": "error", "summary": message, "data": None, "meta": {}})
        source.get_runtime_data.assert_not_called()
        self.assertEqual(reader.query_latest_results(detail="raw")["summary"], "detail must be summary or full")
        source.get_experience.side_effect = RuntimeError("unavailable")
        self.assertEqual(reader.query_experience_pool(), {
            "status": "error", "summary": "unavailable", "data": None, "meta": {},
        })

    def test_only_full_installation_ships_the_legacy_queries(self):
        from tools import release

        root = release.REPO
        entries = [("agents.tools", "agents/tools.py"), ("core.queries.store", "core/queries/store.py")]
        self.assertTrue({name for name, _ in entries} <= set(release.CRITICAL_IMPORTS))
        if (root / "release-info.json").is_file() and not (root / "requirements.txt").exists():
            release._check_extensions(root, entries)
            return
        for manifest in ("agent-files", "core-files", "core-mcp-files"):
            files = (root / f"requirements/{manifest}.txt").read_text().splitlines()
            self.assertFalse({path for _, path in entries}.intersection(files), manifest)
