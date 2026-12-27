"""验证历史命令与版本根，不触发模型或重跑矩阵。"""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]


class EvaluationCliTests(unittest.TestCase):
    def test_commands_without_running_cases(self):
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "ops-ci.json"
            env = dict(PATH=os.defpath, HOME=tmp, AITC_DATA_ROOT=tmp,
                       AITC_CONFIG_ROOT="", AITC_RUN_MODE="replay", AITC_LLM_ENABLED="false")
            for entry, option in (("ops_eval", "--compare"), ("eval_ops_agent", "--multi"),
                                  ("eval_ops_planning", "--port"), ("ops_eval_ci", None)):
                with self.subTest(guard=entry):
                    result = subprocess.run(
                        [sys.executable, "-B", "-E", "-s", "-m", "tools." + entry,
                         "--help" if option else str(output)],
                        cwd=ROOT, env=env, capture_output=True, text=True, timeout=30,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    if option:
                        self.assertIn(option, result.stdout)
                    else:
                        self.assertEqual(json.loads(output.read_bytes()), dict(
                            schema="ops-ci-v1", mode="offline", status="not_run", completed=0, commit=None,
                        ))

    def test_version_local_paths_and_old_bindings(self):
        from evaluation import ops_eval, ops_eval_catalog, ops_investigations
        from tools import eval_ops_agent, ops_eval as old

        expected = ROOT / "test/fixtures/ops_eval"
        self.assertIs(old, ops_eval)
        self.assertIs(old.catalog, ops_eval_catalog.catalog)
        self.assertIs(old.extra, ops_investigations)
        self.assertEqual(ops_eval_catalog.DATASET, expected)
        self.assertEqual(ops_investigations.DATASET, expected)
        self.assertEqual(eval_ops_agent.DATASET, expected)
        self.assertEqual(eval_ops_agent.ROOT, ROOT)
