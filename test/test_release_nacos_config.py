"""发布配置只将目标服务器的命名空间写入两张信号机时段表的同步配置。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tools import release


class ReleaseNacosConfigTest(TestCase):
    def test_namespace_is_bound_to_the_release_target(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            profile = root / ".nacos-namespaces.json"
            profile.write_text(json.dumps({"http://target.test": "configured-id"}), encoding="utf-8")
            cases = [
                ("http://target.test/", None, "configured-id"),
                ("http://target.test", "explicit-id", "explicit-id"),
                ("http://another.test", None, None),
                (None, "explicit-id", None),
            ]
            with patch.object(release, "RELEASES", root):
                for url, override, expected in cases:
                    with self.subTest(url=url, override=override):
                        report = release.write_env_file(
                            root, "production", "127.0.0.1", url, "test",
                            nacos_controller_namespace=override,
                        )
                        values = dict(
                            line.split("=", 1) for line in (root / ".env").read_text().splitlines()
                            if line and not line.startswith("#")
                        )
                        self.assertEqual(values.get("NACOS_CONTROLLER_NAMESPACE"), expected)
                        self.assertEqual(report["nacos_controller_namespace"], expected)
                        self.assertNotIn("NACOS_NAMESPACE", values)
                        self.assertEqual(values["AITC_DATA_ROOT"], "../shared")

    def test_invalid_namespace_keeps_the_previous_environment(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            env_file = root / ".env"
            env_file.write_text("previous", encoding="utf-8")
            with patch.object(release, "RELEASES", root):
                for value in ("first\nsecond", "value\r", "", 123):
                    with self.subTest(value=value), self.assertRaises(release.ReleaseError):
                        release.write_env_file(root, "production", "127.0.0.1", "http://target.test", "test",
                                               nacos_controller_namespace=value)
                    self.assertEqual(env_file.read_text(), "previous")
