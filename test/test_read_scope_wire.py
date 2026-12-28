"""独立安装的 Core、Agent 和旧宿主共用同一份 read-scope 报文定义。"""
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from agent import ops_mcp
from agents.ops_backend import ReadScope, current_scope
from contracts import read_scope
from contracts.observation import GENERATED


class ReadScopeWireTests(TestCase):
    def test_contract_imports_in_either_order(self):
        script = """
import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
if sys.argv[1] == "old":
    from agents import ops_backend
from contracts import read_scope as wire
wire.ReadScope("source", "revision", {"1900001": "A"}, {"query_latest_plan"})
if sys.argv[1] == "new":
    assert not {"agent", "agents", "app", "core", "datahub", "mcp", "models", "runtime"} & sys.modules.keys()
from agents import ops_backend, ops_routing, tools
assert ops_backend.ReadScope is wire.ReadScope
assert ops_routing.DIAGNOSTICS is wire.DIAGNOSTICS
assert tools.DataQueryTools.ROUND_PARAMS is wire.ROUND_PARAMS
assert tools.DataQueryTools.ROUND_TOOLS is wire.ROUND_TOOLS
assert "datahub" not in sys.modules
"""
        for side in ("old", "new"):
            with self.subTest(guard=side):
                result = subprocess.run([sys.executable, "-I", "-B", "-c", script, side],
                                        cwd=Path(__file__).resolve().parents[1], timeout=30,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_exact_type_ref_and_roundtrip(self):
        fields = dict(source="fixture", revision="v1", roads={"1900001": "甲"}, tools=[GENERATED], all_roads=False)
        resource = SimpleNamespace(uri="aitc://core/read-scope", text=json.dumps(fields))
        scope = ops_mcp.parse_scope(SimpleNamespace(contents=[resource]))
        self.assertIs(type(scope), ReadScope)
        self.assertIs(ops_mcp.ReadScope, read_scope.ReadScope)
        self.assertEqual(ops_mcp.SCOPE_META, "aitc/scope-ref")
        payload = ["fixture", "v1", {"1900001": "甲"}, ["query_latest_plan"], False]
        self.assertEqual(scope.ref, sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest())
        with self.assertRaises(TypeError):
            scope.roads["1900002"] = "乙"
        subclass = type("Foreign", (ReadScope,), {})
        with self.assertRaises(ValueError):
            current_scope(SimpleNamespace(scope=lambda: subclass("f", "v1", scope.roads, scope.tools)))
        for case, invalid, error in (
            ("all", dict(all_roads=True), PermissionError),
            ("two", dict(roads={"1900001": "甲", "1900002": "乙"}), PermissionError),
            ("road", dict(roads={"invalid": "甲"}), ValueError),
            ("write", dict(tools=["write"]), PermissionError),
        ):
            with self.subTest(guard=case):
                resource.text = json.dumps(fields | invalid)
                with self.assertRaises(error):
                    ops_mcp.parse_scope(SimpleNamespace(contents=[resource]))

    def test_distribution_limits_new_contract_and_keeps_legacy_manifest(self):
        from tools import release

        root = release.REPO
        entry = ("contracts.read_scope", "contracts/read_scope.py")
        self.assertIn(entry[0], release.CRITICAL_IMPORTS)
        if (root / "release-info.json").is_file() and not (root / "requirements.txt").exists():
            self.assertFalse((root / entry[1]).exists())
            release._check_extensions(root, [entry])
            return
        from requirements import install_agent

        files = (root / "requirements/agent-files.txt").read_text().splitlines()
        self.assertIn(entry[1], files)
        old = [name for name in files if name != entry[1]]
        with TemporaryDirectory() as tmp, patch.object(install_agent, "_prepare") as prepare:
            src = Path(tmp)
            (src / "contracts").mkdir()
            (src / "contracts/observation.py").touch()
            (src / "agent").mkdir()
            (src / "agent/ops_prompts.py").touch()
            manifest = src / "requirements/agent-files.txt"
            manifest.parent.mkdir()
            manifest.write_text("\n".join(old))
            install_agent.install(src / "out", src, "a" * 40, None)
            self.assertEqual(prepare.call_args.args[-1], old)
            (src / entry[1]).touch()
            for invalid in (old, files + ["contracts/other.py"], files + ["datahub/archive.py"]):
                manifest.write_text("\n".join(invalid))
                with self.assertRaisesRegex(ValueError, "独立清单"):
                    install_agent.install(src / "out", src, "b" * 40, None)
            prepare.assert_called_once()
            manifest.write_text("\n".join(files))
            install_agent.install(src / "out", src, "b" * 40, None)
            self.assertEqual(prepare.call_args.args[-1], files)
