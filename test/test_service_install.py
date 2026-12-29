"""源码核验安装材料，编译布局核验安装工具已裁剪。"""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from tools import release


class ServiceInstallTests(TestCase):
    def test_private_manifests_or_compiled_tree(self):
        root = release.REPO
        if (root / "release-info.json").is_file() and not (root / "requirements.txt").exists():
            self.assertFalse((root / "requirements").exists())
            self.assertTrue((root / "runtime/plan_core.py").is_file())
            release._check_extensions(root, [("runtime._plan_core", "runtime/plan_core.py")])
            return
        from requirements import install_agent, install_service

        def manifest(name):
            return (root / f"requirements/{name}.txt").read_text().splitlines()

        files = manifest("core-files")
        bridge = manifest("core-mcp-files")
        self.assertFalse(set(files) & set(bridge))
        self.assertIn("core/mcp/bridge.py", bridge)
        self.assertIn("runtime/plan_core.py", files)
        self.assertTrue({"core/signal_timing.py", "core/datahub/validation.py",
                         "core/runtime/input_diagnostics.py", "core/datahub/prediction_windows.py"} <= set(files))
        self.assertTrue({"contracts/read_scope.py", "core/mcp/plan_server.py",
                         "core/queries/diagnostics.py"} <= set(bridge))
        self.assertFalse(any(f.startswith("core/") for f in manifest("agent-files")))
        self.assertEqual(set(install_service.MODEL_FILES) - set(install_service.MODEL_PROFILE),
                         {"test/fixtures/openai_stub.py"})
        self.assertFalse(any(f.startswith(("agent/", "agents/", "models/", "model/")) for f in files + bridge))
        for service, paths in (("core", files), ("core-mcp", files + bridge), ("model", install_service.MODEL_FILES)):
            hashes = install_agent._fingerprints(root, paths, entry=install_service.ENTRY[service])
            self.assertEqual(len(hashes), len(paths))

        with TemporaryDirectory() as tmp:
            source = Path(tmp)
            marker = source / "tools/eval_ops_agent.py"
            marker.parent.mkdir()
            marker.write_text('ARCHIVE_COMMIT = "' + "a"*40 + '"')
            install_service._source(source, "a"*40)
            with self.assertRaisesRegex(ValueError, "SHA"):
                install_service._source(source, "b"*40)
            with self.assertRaisesRegex(ValueError, "重复"):
                install_agent._fingerprints(source, ["tools/eval_ops_agent.py"] * 2, entry="tools/eval_ops_agent.py")
            record = source / ".core-install.json"
            record.symlink_to(marker)
            with self.assertRaisesRegex(ValueError, "收据"):
                install_agent._receipt(source, record.name)
            record.unlink()
            names = {"tools/eval_ops_agent.py"}
            install_agent._inventory(source, names, ".core-install.json")
            (source / "unknown.so").touch()
            with self.assertRaisesRegex(ValueError, "收据之外"):
                install_agent._inventory(source, names, ".core-install.json")

    def test_host_monitor_and_local_session_stay_in_full_release(self):
        root = release.REPO
        modules = ("agent.ops_monitor", "agent.ops_metrics", "agent.ops_reports",
                   "agent.local_session", "runtime.local_queries")
        self.assertTrue(set(modules) <= set(release.CRITICAL_IMPORTS))
        legacy = ("agents.ops_monitor", "agents.ops_metrics", "agents.ops_reports", "runtime.ops_session")
        entries = [(name, name.replace(".", "/") + ".py") for name in modules + legacy]
        if (root / "release-info.json").is_file() and not (root / "requirements.txt").exists():
            release._check_extensions(root, entries)
            return
        for _, name in entries:
            self.assertTrue((root / name).is_file(), name)
        for manifest in ("agent-files", "core-files", "core-mcp-files"):
            files = set((root / f"requirements/{manifest}.txt").read_text().splitlines())
            self.assertFalse(files.intersection(name for _, name in entries), manifest)

    def test_shared_tool_modules_are_complete_without_application_files(self):
        from unittest.mock import patch

        root = release.REPO
        modules = ("contracts.tool_response", "infra.tool_registry", "infra.schema_types",
                   "contracts.evidence_time", "infra.evidence_trace")
        entries = [(name, name.replace(".", "/") + ".py") for name in modules]
        self.assertTrue(set(modules) <= set(release.CRITICAL_IMPORTS))
        if (root / "release-info.json").is_file() and not (root / "requirements.txt").exists():
            for _, path in entries:
                self.assertFalse((root / path).exists())
            release._check_extensions(root, entries)
            return
        from requirements import install_agent

        files = set((root / "requirements/agent-files.txt").read_text().splitlines())
        common = {"infra/__init__.py", *(path for _, path in entries)}
        self.assertTrue(common <= files)
        self.assertFalse(any(name.startswith("app/") for name in files))
        self.assertEqual({name for name in files if name.startswith("infra/")},
                         {name for name in common if name.startswith("infra/")})
        old = (files - common) | install_agent._LEGACY_APP
        with TemporaryDirectory() as directory, patch.object(install_agent, "_prepare") as prepare:
            src = Path(directory)
            (src / "agent").mkdir()
            (src / "agent/ops_prompts.py").touch()
            manifest = src / "requirements/agent-files.txt"
            manifest.parent.mkdir()

            def install(selection):
                manifest.write_text("\n".join(sorted(selection)))
                install_agent.install(src / "out", src, "a" * 40, None)

            install(old)
            install(old | {"app/core/traffic_handlers.py"})
            for invalid in (old - {"app/core/tool_registry.py"}, old | {"app/config.py"}):
                with self.assertRaisesRegex(ValueError, "独立清单"):
                    install(invalid)
            (src / "contracts").mkdir()
            (src / "contracts/tool_response.py").touch()
            install(files - install_agent._EVIDENCE_FILES)
            (src / "contracts/evidence_time.py").touch()
            install(files)
            for invalid in (old, files - install_agent._EVIDENCE_FILES, files | {"app/__init__.py"}, files | {"infra/logging.py"},
                            files - common, *(files - {name} for name in common)):
                with self.assertRaisesRegex(ValueError, "独立清单"):
                    install(invalid)
            self.assertEqual(prepare.call_count, 4)

    def test_agent_manifest_removes_store_and_retains_exact_legacy_pair(self):
        from unittest.mock import patch

        root = release.REPO
        if (root / "release-info.json").is_file() and not (root / "requirements.txt").exists():
            self.assertFalse((root / "requirements").exists())
            return
        from requirements import install_agent

        files = (root / "requirements/agent-files.txt").read_text().splitlines()
        self.assertFalse(any(name.startswith("lib/") for name in files))
        self.assertIn("contracts/__init__.py", files)
        pair = ["lib/__init__.py", "lib/_local_json_store.py"]
        with TemporaryDirectory() as directory, patch.object(install_agent, "_prepare") as prepare:
            src = Path(directory)
            (src / "agent").mkdir()
            (src / "agent/ops_prompts.py").touch()
            manifest = src / "requirements/agent-files.txt"
            manifest.parent.mkdir()
            for selection in (files, files + pair):
                manifest.write_text("\n".join(selection))
                install_agent.install(src / "out", src, "a" * 40, None)
                self.assertEqual(prepare.call_args.args[-1], selection)
            for extra in (pair[:1], pair[1:], pair + ["lib/control_functions.py"]):
                manifest.write_text("\n".join(files + extra))
                with self.assertRaisesRegex(ValueError, "独立清单"):
                    install_agent.install(src / "out", src, "a" * 40, None)
            self.assertEqual(prepare.call_count, 2)
