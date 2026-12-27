"""控制入口、预检与回放的模型依赖边界。所有输出位于临时目录。"""
from importlib import import_module
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from textwrap import dedent
from unittest import TestCase
from unittest.mock import patch

from app.config import RuntimeSettings
from tools.experience_review import main as review


class CoreStartupBoundaryTests(TestCase):
    def test_core_preflight_ignores_bad_model_settings_but_rejects_bad_port(self):
        # 与发布包的 -m 包装器兼容，桩绑定实际函数所在模块。
        module = import_module(review.__module__)
        with TemporaryDirectory() as tmp:
            version, shared = Path(tmp) / "version", Path(tmp) / "shared"
            shared.mkdir()
            version.mkdir()
            (version / "Server_AITC.py").touch()
            env = {
                "AITC_DATA_ROOT": str(shared), "AITC_LLM_TIMEOUT_SECONDS": "bad",
                "AITC_LLM_REQUIRED": "true", "AITC_RUN_MODE": "production",
            }
            with patch.dict(os.environ, env, clear=True), patch("app.config._load_dotenv"), \
                    patch.object(module, "ROOT", version), patch("os.umask"), patch.object(module, "_launch") as launch:
                with self.assertRaises(ValueError):
                    RuntimeSettings.from_environment()
                self.assertEqual(review(["preflight"]), 0)
                launch.assert_not_called()
                self.assertEqual(review(["start"]), 0)
                settings = launch.call_args.args[3]
                self.assertTrue(settings.core_only)
                self.assertFalse(settings.llm_enabled)
                with patch.dict(os.environ, AITC_TCP_PORT="0"), self.assertRaisesRegex(ValueError, "tcp_port"):
                    review(["preflight"])

    def test_cold_core_import_and_composition_without_optional_packages(self):
        # 测试进程可能已导入 models 和 agents，必须在新解释器中拦截首次导入。
        program = dedent("""
            import sys
            attempted = []

            class BlockOptional:
                def find_spec(self, fullname, path=None, target=None):
                    if fullname.split('.')[0] in {
                        'models', 'agents', 'agent', 'mcp', 'langchain', 'langchain_core', 'langgraph',
                        'langfuse', 'qwen', 'torch', 'transformers', 'vllm', 'evaluation',
                    } or fullname == 'core.mcp':
                        attempted.append(fullname)
                        raise ModuleNotFoundError(fullname)

            sys.meta_path.insert(0, BlockOptional())
            from dataclasses import replace
            from app.config import RuntimeSettings
            from runtime import create_application
            from unittest.mock import patch
            with patch('app.config._load_dotenv'):
                settings = RuntimeSettings.from_environment(core_only=True).validate_core()
            for core_only in (True, False):
                app = create_application(settings=replace(
                    settings, core_only=core_only, llm_required=True, llm_enabled=True, model_provider='qwen',
                ))
                try:
                    assert app.http_server.agent_harness is None
                    assert app.model_gateway is None
                    assert app.decision_pipeline is not None
                    assert app.http_server.query_service is not None
                    assert app.http_server.green_wave_service is not None
                    assert app.http_server.traffic_handlers.signal_timing_tool is not None
                    if core_only:
                        assert not attempted, attempted
                    else:
                        assert 'models' in attempted, attempted
                        app._check_llm_ready(strict=False)
                        try:
                            app._check_llm_ready()
                        except RuntimeError:
                            pass
                        else:
                            raise AssertionError('required model readiness silently passed')
                finally:
                    app.stop()
        """)
        with TemporaryDirectory() as tmp:
            env = {k: v for k, v in os.environ.items() if not k.startswith("AITC_")}
            env.update(AITC_RUN_MODE="replay", AITC_DATA_ROOT=tmp, AITC_RUNTIME_OUTPUT_DIR=tmp,
                       AITC_PREDICTION_DATA_DIR=tmp, AITC_EXPERIENCE_POOL_ENABLED="false",
                       AITC_LLM_TIMEOUT_SECONDS="invalid")
            result = subprocess.run([sys.executable, "-c", program], cwd=Path(__file__).resolve().parents[1],
                                    env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
