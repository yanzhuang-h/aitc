"""Old imports must share timing functions and mutable state with renamed modules."""

import importlib
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


MODULE_PAIRS = (
    ("agents.observation_queries", "core.queries.observations"),
    ("agents.round_diagnosis", "core.queries.round_diagnosis"),
    ("agents.round_replay", "core.queries.round_replay"),
    ("agents.green_wave_evidence", "core.queries.green_wave_evidence"),
    ("lib.cha", "lib.cycle_experience_timing"),
    ("lib.cha1", "lib.movement_experience_timing"),
    ("lib.lvbotest", "lib.green_wave_coordination"),
    ("agents.ops_time", "agent.ops_time"),
    ("models.errors", "agent.models.errors"),
    ("models.gateway", "agent.models.gateway"),
    ("datahub.validation", "core.datahub.validation"),
    ("datahub.prediction_windows", "core.datahub.prediction_windows"),
    ("models.openai_compatible", "agent.models.openai_compatible"),
    ("models.providers", "agent.models.providers"),
    ("models.schemas", "agent.models.schemas"),
    ("models.usage", "agent.models.usage"),
    ("models.usage_log", "agent.models.usage_log"),
    ("agents.endpoint_breaker", "agent.endpoint_breaker"),
    ("agents.ops_trace", "agent.ops_trace"),
    ("agents.ops_projection", "agent.ops_projection"),
    ("agents.ops_metrics", "agent.ops_metrics"),
    ("agents.ops_reports", "agent.ops_reports"),
    ("agents.ops_monitor", "agent.ops_monitor"),
    ("agents.ops_memory", "agent.ops_memory"),
    ("runtime.input_diagnostics", "core.runtime.input_diagnostics"),
    ("agents.ops_conversation", "agent.ops_conversation"),
    ("agents.harness", "agent.harness"),
    ("agents.registry", "agent.registry"),
    ("agents.ops_agent", "agent.ops_agent"),
    ("agents.ops_runtime", "agent.ops_runtime"),
    ("agents.ops_plan", "agent.ops_plan"),
    ("agents.ops_answer", "agent.ops_answer"),
    ("agents.ops_routing", "agent.ops_routing"),
    ("agents.ops_prompts", "agent.ops_prompts"),
    ("agents.ops_specialists", "agent.ops_specialists"),
    ("agents.ops_coordination_review", "agent.ops_coordination_review"),
    ("agents.ops_legacy", "agent.ops_legacy"),
    ("agents.ops_mcp", "agent.ops_mcp"),
    ("agents.ops_backend", "agent.ops_backend"),
    ("agents.plan_service", "agent.plan_service"),
    ("app.core.tools.signal_timing", "core.signal_timing"),
    ("app.core.models.tool_response", "contracts.tool_response"),
    ("app.core.models.contract_types", "infra.schema_types"),
    ("app.core.tool_registry", "infra.tool_registry"),
    ("tools.eval_ops_agent", "evaluation.eval_ops_agent"),
    ("tools.eval_ops_planning", "evaluation.eval_ops_planning"),
    ("tools.ops_review_pairs", "evaluation.ops_review_pairs"),
    ("tools.ops_send_fact", "evaluation.ops_send_fact"),
    ("tools.ops_eval", "evaluation.ops_eval"),
    ("tools.ops_eval_catalog", "evaluation.ops_eval_catalog"),
    ("tools.ops_investigations", "evaluation.ops_investigations"),
    ("tools.compare_release_replays", "evaluation.core.compare_release_replays"),
)


class ModuleNameCompatibilityTests(unittest.TestCase):
    def test_both_import_orders_share_a_single_module(self):
        # Fresh processes catch order-dependent duplicate module initialization.
        script = """
import importlib
import sys
old, new, legacy_first = sys.argv[1:]
first, second = (old, new) if legacy_first == 'yes' else (new, old)
from pathlib import Path
a = importlib.import_module(first)
if first in ("contracts.tool_response", "infra.schema_types", "infra.tool_registry"):
    assert not {"app", "agent", "agents", "core", "runtime", "datahub"}.intersection(sys.modules)
if first == "core.datahub.validation":
    assert "datahub" not in sys.modules
if first == "core.runtime.input_diagnostics":
    assert "runtime.application" not in sys.modules
if new.startswith(("core.", "evaluation.")):
    path = Path(a.__file__).resolve()
    assert path.parent == Path.cwd().joinpath(*new.split(".")[:-1]), path
    assert path.name.split(".")[0] == new.split(".")[-1], path
b = importlib.import_module(second)
assert a is b, (first, second)
for path in (old, new):
    package, _, name = path.rpartition('.')
    assert sys.modules[path] is b
    assert getattr(importlib.import_module(package), name) is b
if old == "agents.ops_monitor":
    from agents import ops_metrics, ops_reports
    assert a.ops_metrics is ops_metrics and a.ops_reports is ops_reports
    assert a.OpsMonitor.__module__ == new
if old == "datahub.validation":
    assert sys.modules["datahub"].is_millisecond_timestamp is a.is_millisecond_timestamp
    assert a.is_millisecond_timestamp.__module__ == new
if old == "runtime.input_diagnostics":
    assert a.summarize_input_timebases.__module__ == new
    assert sys.modules["runtime.decision_pipeline"].summarize_input_timebases is a.summarize_input_timebases
    assert sys.modules["lib.intersection_strategy"].supports_online_experience_growth is a.supports_online_experience_growth
if old == "app.core.models.tool_response":
    assert sys.modules["app.core.models"].ToolResponse is a.ToolResponse
    assert a.ToolResponse.__module__ == new
if old == "app.core.tool_registry":
    from agent import registry
    assert registry.ToolSpec is a.ToolSpec and registry.ToolRegistry is a.ToolRegistry
if old == "app.core.models.contract_types":
    from agent.models import schemas as client
    assert client.CONTRACT_CONFIG is a.CONTRACT_CONFIG
if old == "app.core.tools.signal_timing":
    assert a.SingleIntersectionSignalTimingTool.__module__ == new
    assert sys.modules["app.core.tools"].SingleIntersectionSignalTimingTool is a.SingleIntersectionSignalTimingTool
probe = object()
a._compatibility_probe = probe
assert b._compatibility_probe is probe
"""
        for old, new in MODULE_PAIRS:
            for legacy_first in ("yes", "no"):
                order = "old_first" if legacy_first == "yes" else "new_first"
                with self.subTest(module=old, guard=order):
                    result = subprocess.run(
                        [sys.executable, "-c", script, old, new, legacy_first],
                        cwd=Path(__file__).resolve().parents[1],
                        capture_output=True, text=True, timeout=30,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_legacy_patch_controls_new_timing_function(self):
        legacy = importlib.import_module("lib.cha1")
        current = importlib.import_module("lib.movement_experience_timing")
        with patch.object(legacy, "jiangyan_biao_get", return_value={"U": {}}), \
             patch("builtins.print"):
            self.assertEqual(current.chuli_shuju3("9900001", {}), [0] * 10)

    def test_green_wave_service_observes_legacy_state(self):
        from control.synergy.green_wave_service import GreenWaveDataService

        legacy = importlib.import_module("lib.lvbotest")
        current = importlib.import_module("lib.green_wave_coordination")
        # The private corridor state must not split from the state used by legacy callers.
        with patch.object(legacy, "cnt", 17), \
             patch.object(legacy, "_ACTIVE_CORRIDOR_ID", "compat-corridor"):
            state = current._capture_active_state()
            self.assertEqual(state["cnt"], 17)
            self.assertEqual(current._ACTIVE_CORRIDOR_ID, "compat-corridor")
            status = GreenWaveDataService().status()
            self.assertEqual(status["round"], 17)
            self.assertEqual(status["corridor_id"], "compat-corridor")


if __name__ == "__main__":
    unittest.main()
