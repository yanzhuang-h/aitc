"""只核对部署脚本与交付元数据，不运行部署或生成发布包。"""

import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from unittest import TestCase

from tools import release


class ReleaseWorkflowTest(TestCase):
    scripts = (
        "deploy.sh", "backfill.sh", "export_experience.sh", "start.sh",
        "update_env.sh", "backfill_experience.py", "experience_review.py",
    )

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root / "tools").mkdir()
        for name in self.scripts:
            shutil.copyfile(release.REPO / "tools" / name, self.root / "tools" / name)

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
