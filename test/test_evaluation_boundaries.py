"""离线汇总和在线报告有不同输入、权限及比较口径，禁止互相装配。"""
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from textwrap import dedent
import unittest


ROOT = Path(__file__).resolve().parents[1]


class EvaluationBoundaryTests(unittest.TestCase):
    def test_offline_summary_and_legacy_imports(self):
        from evaluation import ops_metrics
        from tools import eval_ops_planning, ops_eval

        self.assertIs(ops_eval.compare, ops_metrics.compare)
        self.assertIs(ops_eval.summarize, ops_metrics.summarize)
        self.assertIs(eval_ops_planning.metrics, ops_metrics.planning_metrics)
        row = dict(tool_calls=1, model_calls=1, missing_usage=0, confirmations=1,
                   tokens=5, known_tokens=5, models=[], latency_ms=11, clarifications=0,
                   scores=dict.fromkeys(ops_metrics.METRICS, True))
        second = dict(row, scores=dict(row["scores"], passed=False, intent=None),
                      latency_ms=51, tokens=None, known_tokens=None, missing_usage=1)
        stats = ops_eval.summarize([row, second])
        self.assertEqual(stats["intent"], [1, 1])
        self.assertEqual(stats["passed"], [1, 2])
        self.assertEqual((stats["p50_ms"], stats["p95_ms"]), (11, 51))
        self.assertEqual((stats["tokens"], stats["known_tokens"], stats["missing_usage"]), (None, 5, 1))

    def test_authorized_monitor_needs_no_evaluation_or_fixtures(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sample").mkdir()
            entry = dict(key="sample", owner=sha256(b"owner").hexdigest(), format="ci", origin="simulation")
            (root / "index.json").write_text(json.dumps(dict(runs=[entry])))
            (root / "sample/ops-ci.json").write_text(json.dumps(dict(
                schema="ops-ci-v1", mode="offline", status="interrupted", completed=3, total=5,
                error_type="ValueError", error="private-canary",
            )))
            program = dedent("""
                import sys
                from pathlib import Path
                sys.path.insert(0, sys.argv[1])
                blocked = []
                def deny(event, args):
                    if event == 'open' and 'test/fixtures/' in str(args[0]):
                        blocked.append(event)
                        raise AssertionError(event)
                sys.addaudithook(deny)
                class RuntimeOnly:
                    def find_spec(self, name, path=None, target=None):
                        if name.startswith(('evaluation', 'test.fixtures', 'tools.ops_eval', 'tools.eval_ops')):
                            blocked.append(name)
                            raise ImportError(name)
                sys.meta_path.insert(0, RuntimeOnly())
                from agent.ops_monitor import OpsMonitor
                foreign = {'agents', 'models', 'app', 'runtime', 'core', 'datahub', 'control', 'safety'}
                assert not foreign.intersection(sys.modules), foreign.intersection(sys.modules)
                from agents.ops_monitor import OpsMonitor as legacy
                assert legacy is OpsMonitor
                monitor = OpsMonitor(Path.cwd())
                assert not monitor.snapshot('other')['runs']
                result = monitor.inspect('owner', {'run': 'sample', 'against': 'sample'})
                assert result['current']['metrics']['coverage']['missing'] == 2
                assert not result['comparison']['comparable']
                assert 'incomplete' in result['comparison']['reasons']
                assert 'private-canary' not in str(result)
                assert not blocked, blocked
            """)
            env = dict(PATH=os.defpath, HOME=tmp, AITC_CONFIG_ROOT="", AITC_DATA_ROOT=tmp,
                       AITC_RUN_MODE="replay", AITC_LLM_ENABLED="false")
            result = subprocess.run([sys.executable, "-I", "-B", "-c", program, str(ROOT)],
                                    cwd=tmp, env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_offline_drivers_without_command_wrappers(self):
        # 先导入旧名会预热 sys.modules，无法证明实现不再反向依赖兼容入口。
        program = dedent("""
            import sys
            from pathlib import Path
            sys.path.insert(0, sys.argv[1])
            class NoCommands:
                def find_spec(self, name, path=None, target=None):
                    if name.startswith(("tools.eval_ops_", "tools.ops_")):
                        raise AssertionError(name)
            sys.meta_path.insert(0, NoCommands())
            from evaluation import ops_eval, ops_review_pairs, ops_send_fact
            from evaluation.ops_eval_catalog import fingerprint

            assert ops_eval.frozen.ROOT == Path(sys.argv[1])
            assert ops_review_pairs.ask is ops_eval.planning.ask
            assert ops_eval.extra.install_inputs is ops_eval.frozen.install_inputs
            assert ops_send_fact.audit_send_program({})["passed"] is False
            assert len(fingerprint("base")) == len(fingerprint("dev")) == 64
        """)
        with TemporaryDirectory() as tmp:
            env = dict(PATH=os.defpath, HOME=tmp, AITC_CONFIG_ROOT="", AITC_DATA_ROOT=tmp,
                       AITC_RUN_MODE="replay", AITC_LLM_ENABLED="false")
            result = subprocess.run([sys.executable, "-I", "-B", "-c", program, str(ROOT)],
                                    cwd=tmp, env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
