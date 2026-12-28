"""干净解释器在最小发布副本上校验根目录。所有配置均由夹具生成。"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from textwrap import dedent
from unittest import TestCase
from unittest.mock import patch

from app import config_store
from test.test_config_upgrade import OLD, ROAD, release
from tools import config_upgrade as upgrade


_PROBE = """
import sys, json
from pathlib import Path
version = Path(sys.argv[1])
sys.path.insert(0, str(version))
from app import paths
assert Path(paths.__file__).resolve().parent == version / "app"
print(json.dumps([str(paths.DATA_ROOT), str(paths.CROSS_INFO_PATH),
                  str(paths.EXPERIENCE_POOL_DIR), paths.PLATFORM_INSTALL]))
"""


class ReleaseRootTests(TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.version, self.shared = self.parent / "version", self.parent / "shared"
        self.cwd = self.parent / "elsewhere" / "work"
        self.cwd.mkdir(parents=True)
        (self.cwd / ".env").write_text("AITC_DATA_ROOT=/decoy\n")
        release(self.version, "a" * 40)
        # 仓库和编译回归共用，不能通过开发树补齐缺件。
        for module in ("app/__init__", "app/config", "app/config_store", "app/paths", "lib/__init__",
                       "lib/data_ANS/__init__", "lib/data_ANS/experience_release", "lib/data_ANS/lane_policy"):
            for path in (upgrade.ROOT / module).parent.glob(Path(module).name + ".*"):
                if path.suffix in (".py", ".so"):
                    dest = self.version / path.relative_to(upgrade.ROOT)
                    dest.parent.mkdir(exist_ok=True, parents=True)
                    shutil.copyfile(path, dest)

    def child(self, *args, cwd=None, **env):
        return subprocess.run([sys.executable, "-I", "-B", *args], cwd=cwd or self.cwd,
                              env={"PATH": os.defpath, "HOME": str(self.parent), **env},
                              text=True, capture_output=True, timeout=30)

    def probe(self, data, config, *, cwd=None, platform=False, **env):
        proc = self.child("-c", _PROBE, str(self.version), cwd=cwd, **env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        pool = data / "experience_pool" if data != self.version else data / "lib/experience_pool"
        self.assertEqual(json.loads(proc.stdout), [str(data), str(config / "lib/cross_info.json"),
                                                  str(pool), platform])

    def test_dotenv_from_version_and_environment_precedence(self):
        for guard, cwd in (("version", self.version), ("other", self.cwd)):
            with self.subTest(guard=guard):
                self.probe(self.shared, self.version, cwd=cwd)
        with self.subTest(guard="absolute"):
            own = self.parent / "dev"
            self.probe(own, own / "config", AITC_DATA_ROOT=str(own), AITC_CONFIG_ROOT=str(own / "config"))
        with self.subTest(guard="legacy"):
            self.probe(self.version, self.version, AITC_DATA_ROOT="")
        self.assertFalse(self.shared.exists())

    def test_replay_child_uses_only_segment_roots(self):
        from tools import replay_day

        code = self.parent / "private-code"
        data = self.parent / "segment"
        config = data / "config"
        config.mkdir(parents=True)
        # 复用最小解压副本，仅用探针代替业务任务。代码筛选、子进程和路径解析均走原实现。
        tools = self.version / "tools"
        tools.mkdir(exist_ok=True)
        (tools / "__init__.py").touch()
        (tools / "replay_day.py").write_text(dedent("""
            def inspect(job):
                from pathlib import Path
                import sys, os
                from app import paths
                root, data, config = map(Path, job)
                assert sys.flags.isolated and Path.cwd() != root
                assert Path(paths.__file__).resolve().parent == root / 'app'
                assert paths.PROJECT_ROOT == root and paths.DATA_ROOT == data
                assert paths.CROSS_INFO_PATH == config / 'lib/cross_info.json'
                assert paths.EXPERIENCE_POOL_DIR == data / 'experience_pool'
                assert 'AITC_ROAD_INFO_PATH' not in os.environ
                assert paths.ROAD_INFO_PATH == config / 'lib/road_info.json'
        """), encoding="utf-8")
        with patch.object(replay_day, "ROOT", self.version):
            replay_day._private_code(code)
        self.assertFalse((code / ".env").exists())
        with patch.dict(os.environ, {"AITC_ROAD_INFO_PATH": "/decoy", "PYTHONPATH": str(self.version)}):
            replay_day._process(code, "inspect", [str(code), str(data), str(config)], self.cwd,
                                AITC_CONFIG_ROOT=str(config), AITC_DATA_ROOT=str(data))

    def test_platform_identity_is_not_silently_dropped(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(upgrade, "running", return_value=None):
            upgrade.init_platform(self.version, self.shared)
        config = self.shared / "config"
        self.probe(self.shared, config, platform=True, AITC_CONFIG_ROOT=str(config))
        missing = self.child("-c", _PROBE, str(self.version))
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("实例标识", missing.stderr)

    def test_link_escape_and_overlapping_roots_are_rejected(self):
        outside = self.cwd.parent
        self.shared.symlink_to(outside, target_is_directory=True)
        for guard, env, message in (
            ("linked", {}, "链接"),
            ("linked_external", {"AITC_CONFIG_ROOT": str(outside / "config")}, "链接"),
            ("parent", {"AITC_DATA_ROOT": "../../other"}, "AITC_DATA_ROOT"),
            ("same", {"AITC_DATA_ROOT": str(outside), "AITC_CONFIG_ROOT": str(outside)}, "独立"),
            ("data_in_code", {"AITC_DATA_ROOT": str(self.version), "AITC_CONFIG_ROOT": str(outside)}, "独立"),
            ("config_in_code", {"AITC_DATA_ROOT": str(outside), "AITC_CONFIG_ROOT": str(self.version)}, "独立"),
        ):
            with self.subTest(guard=guard):
                proc = self.child("-c", _PROBE, str(self.version), **env)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(message, proc.stderr)
        self.assertEqual(list(outside.iterdir()), [self.cwd])

    def test_upgrade_binds_one_instance_and_checks_links_before_normalization(self):
        (self.shared / "real").mkdir(parents=True)
        link = self.shared / "alias"
        link.symlink_to(self.shared / "real", target_is_directory=True)
        data_alias = self.version / "data"
        data_alias.symlink_to(self.shared, target_is_directory=True)
        env = {"AITC_DATA_ROOT": "../shared", "AITC_CONFIG_ROOT": str(self.shared / "config")}
        with self.subTest(guard="direct"):
            self.assertEqual(upgrade._root(self.version, env, self.shared), self.shared / "config")
        for guard, key, path in (
            ("data_link", "AITC_DATA_ROOT", data_alias),
            ("other_data", "AITC_DATA_ROOT", self.cwd),
            ("other_config", "AITC_CONFIG_ROOT", self.cwd),
            ("hidden_link", "AITC_CONFIG_ROOT", link / "../config"),
        ):
            with self.subTest(guard=guard), self.assertRaises(ValueError):
                upgrade._root(self.version, {**env, key: str(path)}, self.shared)
        with self.subTest(guard="platform_link"), self.assertRaisesRegex(ValueError, "链接"):
            config_store.validate_platform_paths(self.shared, {"AITC_RUNTIME_OUTPUT_DIR": str(link / "../logs")})

    def test_rollback_preflight_from_version_and_foreign_cwd(self):
        self.shared.mkdir()
        with patch.dict(os.environ, {"AITC_DATA_ROOT": str(self.shared),
                                    "AITC_CONFIG_ROOT": str(self.shared / "config")}, clear=True), \
                patch.object(upgrade, "running", return_value=None):
            upgrade.preflight(self.version, self.shared)
            event = upgrade.handover(self.version, self.shared)
            upgrade.finish(self.version, self.shared, event, 123, self.shared)
        old = self.parent / "old"
        release(old, OLD)
        commands = (str(self.version / "tools/config_upgrade.py"), "prepare-rollback", "--legacy")
        lock = self.shared / ".aitc-start.lock"
        marker = self.version / "guard-marker"
        marker.write_bytes(b"original")
        lock.symlink_to(marker)
        denied = self.child(*commands, "../old", cwd=self.version)
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("链接", denied.stderr)
        self.assertEqual(marker.read_bytes(), b"original")
        self.assertFalse((self.shared / upgrade.STATE / "legacy.json").exists())
        lock.unlink()
        for guard, cwd, path in (("relative", self.version, "../old"), ("absolute", self.cwd, str(old))):
            with self.subTest(guard=guard):
                result = self.child(*commands, path, cwd=cwd)
                self.assertEqual(result.returncode, 0, result.stderr)
                state = json.loads((self.shared / upgrade.STATE / "legacy.json").read_bytes())
                compat = self.parent / state["directory"]
                self.assertNotIn(compat, (old, self.version))
                self.assertEqual((compat / ROAD).read_bytes(), (self.shared / "config" / ROAD).read_bytes())
        status = self.shared / upgrade.STATE / "legacy.json"
        before = status.read_bytes()
        (self.parent / "alias").symlink_to(old, target_is_directory=True)
        for guard, path in (("link", "../alias"), ("traversal", "../elsewhere/../old")):
            with self.subTest(guard=guard):
                result = self.child(*commands, path, cwd=self.version)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(status.read_bytes(), before)
