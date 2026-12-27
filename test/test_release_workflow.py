"""只核对部署脚本与交付元数据，不运行部署或生成发布包。"""

import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.request import proxy_bypass_environment

from tools import release


class ReleaseWorkflowTest(TestCase):
    scripts = (
        "deploy.sh", "backfill.sh", "export_experience.sh", "start.sh",
        "update_env.sh", "backfill_experience.py", "experience_review.py", "config_upgrade.py",
        "export_daily.sh", "daily_export.py", "daily_sources.py", "daily_logs.py",
    )

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root / "tools").mkdir()
        for name in self.scripts:
            shutil.copyfile(release.REPO / "tools" / name, self.root / "tools" / name)

        for resource in release.RUNTIME_MARKDOWN:
            dest = self.root / resource
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(release.REPO / resource, dest)

    def test_split_install_lists_stay_in_source_and_cli_modules_remain_runnable(self):
        (self.root / "requirements").mkdir()
        (self.root / "requirements/core.txt").write_text("-c ../requirements.txt\n")
        (self.root / "requirements/agent-files.txt").touch()
        (self.root / "requirements/install_agent.py").touch()
        (self.root / "requirements.txt").touch()
        probe = self.root / "tools" / "phase5_probe.py"
        probe.touch()
        entries = ["runtime.replay", "agents.mcp_server", "runtime.plan_core", "agents.plan_cli"]
        for public in entries:
            path = self.root / (public.replace(".", "/") + ".py")
            path.parent.mkdir(exist_ok=True)
            path.touch()

        agent_modules = ("observation_contract", "observation_queries", "ops_agent", "ops_runtime", "ops_specialists")
        for name in agent_modules:
            (self.root / "agents" / (name + ".py")).touch()
        release.prune(self.root)
        self.assertFalse(probe.exists())
        self.assertFalse((self.root / "requirements").exists())
        self.assertFalse((self.root / "requirements.txt").exists())
        modules, _ = release.collect_modules(self.root)
        for name in agent_modules:
            self.assertIn((f"agents.{name}", f"agents/{name}.py"), modules)
        for public in entries:
            rel = public.replace(".", "/") + ".py"
            impl = public.replace(".", "._")
            self.assertEqual(release.ENTRY_WRAPPERS[rel], (public, impl))
            self.assertIn((impl, rel), modules)
            self.assertIn(public, release.CRITICAL_IMPORTS)

    def test_only_runtime_markdown_is_kept_under_agents(self):
        docs = ("agents/notes.md", "agents/skills/experimental/SKILL.md")
        for name in docs:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        release.prune(self.root)
        self.assertEqual({p.relative_to(self.root).as_posix() for p in self.root.rglob("*.md")}, {
            "agents/ops_prompts.md", "agents/skills/aitc-timing-evidence/SKILL.md",
        })
        for name in release.RUNTIME_MARKDOWN:
            with self.subTest(name=name):
                (self.root / name).unlink()
                with self.assertRaisesRegex(release.ReleaseError, name):
                    release.prepare_delivery(self.root, "3.0.1218.1", "a" * 40)
                shutil.copyfile(release.REPO / name, self.root / name)

    def test_gate_bypasses_proxy_only_for_local_tests_and_keeps_existing_exclusions(self):
        for key, value in (("NO_PROXY", "127.*,internal.test"), ("no_proxy", "*")):
            original = {key: value, "http_proxy": "http://proxy.test"}
            with self.subTest(key=key), patch.dict(os.environ, original, clear=True):
                env = release._test_environment(self.root)
                self.assertEqual(os.environ[key], value)
                self.assertEqual(env["http_proxy"], os.environ["http_proxy"])
                self.assertEqual(env["no_proxy"], env["NO_PROXY"])
                self.assertEqual(env["no_proxy"], "*" if value == "*" else value + ",localhost,127.0.0.1")
                for host in ("127.0.0.1:18200", "localhost", "internal.test", "external.test"):
                    bypass = proxy_bypass_environment(host, {"no": env["no_proxy"]})
                    self.assertEqual(bypass, host != "external.test" or value == "*")

    def test_deployment_scripts_survive_pruning_and_stay_outside_compilation(self):
        release.prune(self.root)
        release.prepare_delivery(self.root, "3.0.1218.1", "a" * 40)
        modules, _ = release.collect_modules(self.root)
        self.assertEqual(modules, [])
        self.assertEqual(
            json.loads((self.root / "release-info.json").read_text(encoding="utf-8")),
            {"version": "3.0.1218.1", "commit": "a" * 40},
        )

    def test_missing_archived_script_cannot_fall_back_to_working_tree(self):
        for name in self.scripts:
            with self.subTest(name=name):
                path = self.root / "tools" / name
                path.unlink()
                with self.assertRaisesRegex(release.ReleaseError, f"tools/{name}"):
                    release.prepare_delivery(self.root, "3.0.1218.1", "b" * 40)
                shutil.copyfile(release.REPO / "tools" / name, path)

    def test_syntax_check_covers_all_shell_scripts_without_executing_them(self):
        for name in self.scripts:
            if not name.endswith(".sh"):
                continue
            with self.subTest(name=name):
                path = self.root / "tools" / name
                path.write_text("touch unexpected\nif true; then\n", encoding="utf-8")
                with self.assertRaisesRegex(release.ReleaseError, f"bash -n tools/{name}"):
                    release.prepare_delivery(self.root, "3.0.1218.1", "c" * 40)
                self.assertFalse((self.root / "unexpected").exists())
                shutil.copyfile(release.REPO / "tools" / name, path)
