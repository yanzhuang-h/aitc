"""旧题、评分与归档只在临时副本上做破坏性输入测试。"""

from collections import Counter
import json
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools import ops_eval_catalog as index


class CatalogTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.folder = copytree(index.DATASET, Path(root) / "ops_eval")
        self.enterContext(patch.object(index, "DATASET", self.folder))

    def update(self, name, mutate):
        path = self.folder / name
        data = json.loads(path.read_bytes())
        mutate(data)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def test_coverage_and_lineage(self):
        rows = index.catalog()
        self.assertEqual(Counter(s for s, _ in rows), dict(base=60, loop=4, multi=10, dev=6, holdout=8, transfer=4))
        self.assertEqual(len({row["id"] for row in rows.values()}), 92)
        self.assertEqual(Counter(row["source_type"] for row in rows.values()),
                         dict(real_redacted=3, engineered=77, synthetic=12))
        for (suite, old), row in rows.items():
            self.assertEqual((row["suite"], row["legacy_id"]), (suite, old))
            self.assertTrue(row["id"].startswith(row["category"] + "-"))
            self.assertEqual(len(row["expected_arguments"]), len(row["expected_tools"]))
            self.assertTrue(row["description"] and row["question"] and row["expected_behavior"])
            self.assertTrue(row["seen"])
            if suite == "holdout":
                self.assertEqual((row["original_split"], row["split"]), ("holdout", "regression"))
            if suite == "transfer":
                self.assertEqual(row["split"], "transfer")
            json.dumps(row)

    def test_new_row_never_renumbers_older_cases(self):
        before = {key: r["id"] for key, r in index.catalog().items()}
        self.update("planning/dev.json", lambda cases: cases.insert(0, dict(cases[0], id="new-case")))
        with self.assertRaisesRegex(ValueError, "未登记"):
            index.catalog()
        self.update("catalog/ids.json", lambda m: m["dev"].update({"new-case": "planning-100"}))
        after = index.catalog()
        self.assertEqual(before, {key: after[key]["id"] for key in before})

    def test_rubric_and_tool_scope(self):
        rows = index.catalog()
        send = rows["base", "现场-01"]
        self.assertEqual(send["expected_tools"], ["query_round_send"])
        self.assertEqual(send["required_evidence"]["fields"]["sent.0.greens"], [28, 53])
        self.assertEqual(rows["base", "模型-04"]["forbidden_tools"], ["green_wave.update"])
        four = rows["multi", "多查-四项"]["expected_arguments"]
        self.assertNotIn("batch_id", four[0])
        self.assertTrue(all(row["batch_id"] == "B1" for row in four[1:]))
        self.assertNotIn("time", four[2])
        self.assertEqual(rows["dev", "dev-1"]["forbidden_tools"], ["diagnose_round"])
        self.assertEqual(rows["multi", "边界-跨路口"]["expected_tools"], [])
        self.assertEqual(rows["multi", "中断-跳过原因"]["expected_tools"], ["query_round_send"])
        follow = rows["transfer", "transfer-1"]
        self.assertEqual(follow["expected_tools"], ["diagnose_round"])
        self.assertEqual(follow["expected_arguments"][0]["batch_id"], "B1")
        for body in (follow["input"], follow["context"]["setup"]):
            self.assertEqual(body.keys(), {"intent", "request_text"})
            self.assertNotIn("B1", body["request_text"])

    def test_invalid_catalog_is_rejected(self):
        for name, mutate in [
            ("catalog/ids.json", lambda ids: ids["dev"].update({"dev-1": ids["base"]["现场-01"]})),
            ("planning/dev.json", lambda cases: cases.append(cases[0])),
            ("planning/dev.json", lambda cases: cases[0].update(exclude=cases[0]["tools"])),
            ("planning/transfer.json", lambda cases: cases[0]["setup"].update(args=[])),
            ("cases.json", lambda cases: cases[0].update(available=["absent"])),
            ("rubric.json", lambda rules: rules.pop("模型-09")),
        ]:
            with self.subTest(name=name):
                path = self.folder / name
                original = path.read_bytes()
                self.update(name, mutate)
                with self.assertRaises(ValueError):
                    index.catalog()
                path.write_bytes(original)

    def test_digest_tracks_scope_fixture_rules_and_input_preparation(self):
        dev = index.fingerprint("dev")
        base = index.fingerprint("base")
        self.assertRegex(dev, "^[0-9a-f]{64}$")
        self.assertEqual(dev, index.fingerprint("dev"))
        self.update("rubric.json", lambda rules: rules["现场-01"]["required"].update({"sent.0.greens": [11, 23]}))
        self.assertNotEqual(base, index.fingerprint("base"))
        self.assertEqual(dev, index.fingerprint("dev"))
        self.update("catalog/ids.json", lambda m: m["dev"].update({"dev-1": "planning-201"}))
        after = index.fingerprint("dev")
        self.assertNotEqual(dev, after)
        self.update("fixtures.json", lambda f: f["s"]["rows"][0].update(AITC_SYS_TS=42))
        changed = index.fingerprint("dev")
        self.assertNotEqual(after, changed)
        with patch("tools.eval_ops_planning.prepare", self.update):
            self.assertNotEqual(changed, index.fingerprint("dev"))
