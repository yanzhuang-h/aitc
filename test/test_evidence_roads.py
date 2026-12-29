"""本地目录读取服从归档选择，远端计划只使用授权来源。"""

from datetime import date
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from agent.ops_backend import register_observations
from agent.ops_plan import Ask, build, roads_for
from app import paths
from contracts.observation import PASSAGES
from contracts.read_scope import ReadScope
from core.queries import observations
from infra.tool_registry import ToolRegistry


class EvidenceRoadTests(TestCase):
    def test_local_directory_precedence_and_public_errors(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, AITC_DIAGNOSTIC_LOG_DIR=str(root)))
        self.enterContext(patch.object(paths, "CONFIG_BASE", root))
        (root / "lib").mkdir()
        (root / "lib/cross_info.json").write_text('{"1":{"crossName":"configured"}}')
        host = SimpleNamespace(backend=None, roads=None)
        self.assertEqual(roads_for(host), {"1": "configured"})
        current = root / "cross_info.json"
        current.write_text('{"2":{"cross_name":"first","crossName":"second"},"3":{}}')
        self.assertEqual(roads_for(host), {"2": "first", "3": ""})
        current.write_text('["bad record"]')
        with self.assertRaisesRegex(Ask, "无法核验路口目录，请检查当前归档的 cross_info.json。"):
            roads_for(host)
        host.roads = {}
        self.assertIs(roads_for(host), host.roads)

    def test_package_rejects_mixed_directory_and_cross_day_lookup(self):
        host = SimpleNamespace(backend=None, roads={"1": "宿主"})
        day = date(2026, 12, 31)
        package = {"day": day.isoformat(), "timeline": [{"config_id": "a"}, {"config_id": "b"}],
                   "files": {f"config_versions/{key}/files/lib/cross_info.json": {"sha256": key}
                             for key in ("a", "b")}}
        with patch.object(observations, "verified_day", return_value=package):
            with self.assertRaisesRegex(Ask, "日包路口配置缺失或日内有变动，无法核实统一路口目录。"):
                roads_for(host)
            self.assertEqual(observations.archive_limit(day, None), day)
            with self.assertRaisesRegex(ValueError, "日包查询不能跨到其他归档日"):
                observations.archive_limit(day, "2027-01-01")
        with patch.object(observations, "verified_day", return_value=None):
            self.assertEqual(observations.archive_limit(day, None), date(2027, 1, 1))

    def test_remote_plan_checks_span_without_local_archive(self):
        scope = ReadScope("remote", "v1", {"9000001": "远端"}, {PASSAGES})
        backend = SimpleNamespace(scope=lambda: scope)
        registry = ToolRegistry()
        register_observations(registry, backend=backend)
        host = SimpleNamespace(backend=backend, registry=registry, roads={"9000001": "本地"})
        args = dict(cross_id="9000001", date="2026-12-31", time="23:59", archive_end="2027-01-31")
        request = dict(arguments=args, goals=[PASSAGES], excluded=[], conditional=[], scope_ref=scope.ref)
        with patch.object(observations, "verified_day", side_effect=AssertionError("不应读取本地日包")):
            self.assertEqual(roads_for(host), scope.roads)
            plan = build(host, request)
            self.assertEqual(plan["cross_name"], "远端")
            self.assertEqual(plan["steps"][0]["arguments"], args)
            for end in ("2026-12-30", "2027-02-01"):
                args["archive_end"] = end
                with self.assertRaisesRegex(ValueError, "归档截止日期须在查询日起 31 天内"):
                    build(host, request)
