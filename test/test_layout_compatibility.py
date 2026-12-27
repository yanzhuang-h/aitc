"""从干净解释器检查对外命令和资源定位，不启动采集、回放或常驻服务。"""
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from textwrap import dedent
import unittest


ROOT = Path(__file__).resolve().parents[1]


class LayoutCompatibilityTests(unittest.TestCase):
    def _python(self, *args, cwd=ROOT, external=False):
        with TemporaryDirectory() as tmp:
            shared = Path(tmp).resolve()
            env = dict(PATH=os.defpath, HOME=tmp, AITC_RUN_MODE="replay",
                       AITC_LLM_ENABLED="false", AITC_DATA_ROOT=str(shared),
                       AITC_CONFIG_ROOT=str(shared / "config") if external else "")
            result = subprocess.run(
                [sys.executable, "-B", "-E", "-s", *args],
                cwd=cwd or tmp, env=env, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

    def test_public_module_commands(self):
        # stdio 的第六个入口由 test_diagnostic_tool_contracts 启动并验证协议。
        for module, flag in (
            ("runtime.plan_core", "--road"),
            ("agents.plan_cli", "--core-port"),
            ("runtime.replay", "--tcp"),
            ("runtime.capture", "--tcp-port"),
            ("runtime.safety_audit", "--decisions"),
        ):
            with self.subTest(guard=module.split(".")[-1]):
                self.assertIn(flag, self._python("-m", module, "--help"))

    def test_core_paths_from_foreign_cwd(self):
        probe = dedent("""
            import os, sys
            from pathlib import Path
            root = Path(sys.argv[1])
            shared = Path.cwd()
            assert root != shared
            sys.path.insert(0, str(root))
            from app import paths
            config = shared / 'config' if os.environ['AITC_CONFIG_ROOT'] else root
            assert paths.PROJECT_ROOT == root
            assert paths.CROSS_INFO_PATH == config / 'lib/cross_info.json'
            assert paths.ROAD_INFO_PATH == config / 'lib/road_info.json'
            assert paths.SCHEDULE_DIR == config / 'time_schedule/schedule_json'
            assert paths.LOGS_DIR == shared / 'logs_data'
            assert paths.EXPERIENCE_POOL_DIR == shared / 'experience_pool'
            assert paths.CONTROLLER_TIMETABLE_PATH == shared / 'datahub/runtime/controller_timetable.json'
        """)
        for external in (False, True):
            with self.subTest(guard="shared" if external else "baseline"):
                self._python("-c", probe, str(ROOT), cwd=None, external=external)

    def test_agent_resources_without_control_or_inference(self):
        self._python("-c", dedent("""
            import sys
            sys.path.insert(0, sys.argv[1])
            from agents.ops_time import normalize_time
            from agents.ops_prompts import selection, prompt, resource_digests
            assert normalize_time('2026 年 11 月 25 日早八点') == '2026-11-25 08:00'
            assert selection(False).strip()
            assert prompt('decision', skill=True).strip()
            from hashlib import sha256
            from pathlib import Path
            root = Path(sys.argv[1])
            hashes = resource_digests()
            assert set(hashes) == {'agents/ops_prompts.md', 'agents/skills/aitc-timing-evidence/SKILL.md'}
            for key, fingerprint in hashes.items():
                resource = root / "agent" / key.split('/', 1)[1]
                assert resource.stat().st_size and sha256(resource.read_bytes()).hexdigest() == fingerprint
                assert not (root / key).exists()
            forbidden = {'app', 'control', 'core', 'runtime', 'datahub', 'Server_AITC',
                         'torch', 'transformers', 'vllm', 'qwen', 'mcp'}
            assert not forbidden.intersection(sys.modules), forbidden.intersection(sys.modules)
        """), str(ROOT), cwd=None)
