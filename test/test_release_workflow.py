"""只核对部署脚本与交付元数据，不运行部署或生成发布包。"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.request import proxy_bypass_environment

from tools import release


class ReleaseWorkflowTest(TestCase):
    scripts = (
        "deploy.sh", "backfill.sh", "export_experience.sh", "start.sh",
        "update_env.sh", "backfill_experience.py", "experience_review.py", "config_upgrade.py", "deployment_guard.py",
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
            "agent/ops_prompts.md", "agent/skills/aitc-timing-evidence/SKILL.md",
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


class DistributionContractTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()

    def put(self, rel, value=""):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value, encoding="utf-8")
        return path

    def test_compile_plan_requires_exact_entries_and_root_modules(self):
        entries = {"runtime.plan_core", "agents.plan_cli", "runtime.replay",
                   "runtime.capture", "runtime.safety_audit", "agents.mcp_server"}
        roots = {"Flow_predict", "Queue_predict", "Lambdas", "phase_check"}
        self.assertTrue(entries <= set(release.CRITICAL_IMPORTS))
        self.assertTrue(entries <= {name for name, _ in release.ENTRY_WRAPPERS.values()})
        self.assertTrue(roots <= {Path(rel).stem for rel in release.PROTECT_ROOT_MODULES})
        server = self.put("Server_AITC.py")
        for rel in (*release.ENTRY_WRAPPERS, *release.PROTECT_ROOT_MODULES):
            self.put(rel)
        modules, _ = release.collect_modules(self.root)
        release._check_compile_plan(self.root, modules)
        self.assertNotIn("Server_AITC.py", dict(modules).values())
        self.assertEqual(len(modules), len(release.ENTRY_WRAPPERS) + len(release.PROTECT_ROOT_MODULES))
        for name, rel in modules:
            with self.subTest(guard="missing", rel=rel):
                with self.assertRaisesRegex(release.ReleaseError, rel):
                    release._check_compile_plan(self.root, sorted(set(modules) - {(name, rel)}))
        with self.subTest(guard="wrong_name"):
            with patch.dict(release.ENTRY_WRAPPERS, {"runtime/replay.py": ("runtime.replay", "runtime._wrong")}):
                with self.assertRaisesRegex(release.ReleaseError, "runtime/replay.py"):
                    release._check_compile_plan(self.root, release.collect_modules(self.root)[0])
        with self.subTest(guard="collision"):
            self.put("runtime/_replay.py")
            with self.assertRaisesRegex(release.ReleaseError, "模块名重复"):
                release._check_compile_plan(self.root, release.collect_modules(self.root)[0])
        with self.subTest(guard="server"):
            server.unlink()
            with self.assertRaisesRegex(release.ReleaseError, "Server_AITC.py"):
                release._check_compile_plan(self.root, modules)

    def test_extension_count_cannot_hide_a_different_module(self):
        modules = [("runtime._replay", "runtime/replay.py")]
        other = self.put("runtime/replay.so")
        with self.assertRaisesRegex(release.ReleaseError, "runtime._replay"):
            release._check_extensions(self.root, modules)
        other.rename(self.root / "runtime/_replay.so")
        release._check_extensions(self.root, modules)
        shadow = self.put("runtime/replay.so")
        with self.assertRaisesRegex(release.ReleaseError, "遮蔽源码入口 runtime.replay"):
            release._check_extensions(self.root, modules)
        shadow.unlink()
        self.put("runtime/_replay.abi3.so")
        with self.assertRaisesRegex(release.ReleaseError, "runtime._replay"):
            release._check_extensions(self.root, modules)

    def test_prune_does_not_leave_a_second_copy_of_runtime_resources(self):
        for rel in release.RUNTIME_MARKDOWN:
            self.put(rel, "sample")
        copies = [self.put("tools/" + rel, "stale") for rel in sorted(release.RUNTIME_MARKDOWN)]
        sample = self.put("test/fixtures/ops_eval/synthetic.json", "{}")
        release.prune(self.root)
        self.assertFalse(sample.exists())
        for duplicate in copies:
            with self.subTest(guard="duplicate", resource=duplicate.name):
                with self.assertRaisesRegex(release.ReleaseError, "重复资源.*" + duplicate.name):
                    release.prepare_delivery(self.root, "3.0.1218.1", "d" * 40)
                duplicate.unlink()

    def test_smoke_rejects_import_available_only_in_source_tree(self):
        source = self.put("source/agents/demo.py").parents[1]
        self.put("source/agents/__init__.py")
        delivery = self.root / "unpacked"
        delivery.mkdir()
        script = f"import sys; sys.path.insert(0, {str(source)!r})\n"
        script += release.SMOKE_SCRIPT.format(mods=["agents", "agents.demo"])
        run = subprocess.run([sys.executable, "-B", "-I", "-c", script], cwd=delivery,
                             text=True, capture_output=True, timeout=10)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("IMPORT-FAIL agents.demo: ImportError: 模块来源不属于交付目录", run.stdout)

    def test_independent_manifest_or_compiled_layout(self):
        root = release.REPO
        # 编译包的同一测试只检查交付内容，不从开发机回捞已裁剪的安装器。
        if (root / "release-info.json").is_file() and not (root / "requirements.txt").exists():
            self.assertFalse((root / "requirements").exists())
            for rel, (public, impl) in release.ENTRY_WRAPPERS.items():
                self.assertTrue((root / rel).is_file())
                release._check_extensions(root, [(impl, rel)])
            self.assertTrue(all((root / rel).is_file() for rel in release.RUNTIME_MARKDOWN))
            return

        from requirements import install_agent

        manifest = (root / "requirements/agent-files.txt").read_text().splitlines()
        hashes = install_agent._fingerprints(root, manifest)
        self.assertEqual({name for name in hashes if name.endswith(".md")}, release.RUNTIME_MARKDOWN)
        with self.assertRaisesRegex(ValueError, "入口"):
            install_agent._fingerprints(root, [rel for rel in manifest if rel != "agents/plan_cli.py"])
        with self.assertRaisesRegex(ValueError, "普通文件"):
            install_agent._fingerprints(root, ["agents/plan_cli.py", "agents/absent.py"])
        with self.assertRaisesRegex(ValueError, "重复"):
            install_agent._fingerprints(root, ["agents/plan_cli.py", "agents/./plan_cli.py"])

        resource = min(release.RUNTIME_MARKDOWN)
        for bad in ([rel for rel in manifest if rel != resource], manifest + ["agents/stale/ops_prompts.md"]):
            self.put("requirements/agent-files.txt", "\n".join(bad))
            with self.assertRaisesRegex(ValueError, "两份资源"):
                install_agent.install(self.root / "out", self.root, "a" * 40, None)

        # 模拟独立目录里缺 ops_runtime，另有源码树可以兜底导入。
        from venv import EnvBuilder

        dst = self.root / "installed"
        EnvBuilder(symlinks=True, with_pip=False).create(dst / ".venv")
        files = ["agents/plan_cli.py", "agents/ops_agent.py", "agents/ops_runtime.py"]
        for rel in files:
            self.put("installed/" + rel)
        cmd = [dst / ".venv/bin/python", "-I", "-B", "-c"]
        subprocess.run([*cmd, install_agent._IMPORT_CHECK, *files], cwd=dst, check=True, timeout=10)
        src = self.put("source/agents/ops_runtime.py").parents[1]
        (dst / "agents/ops_runtime.py").unlink()
        script = f"import sys; sys.path.append({str(src)!r})\n" + install_agent._IMPORT_CHECK
        run = subprocess.run([*cmd, script, *files[:-1]], cwd=dst, capture_output=True, text=True, timeout=10)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("独立安装清单外的模块 agents.ops_runtime", run.stderr)
