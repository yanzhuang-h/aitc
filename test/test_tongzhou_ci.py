"""控制回归器的隔离夹具，只运行下面临时创建的 unittest 方法。"""
from copy import deepcopy
from io import StringIO
import json
import unittest

from tools import tongzhou_ci as gate

BASE = "a" * 40
HEAD = "b" * 40
KEY = "QA03.01"
FILE = "test/test_probe.py"
TARGET = FILE + ":Probe.test_probe"
SECRET = "secret-do-not-export"


def catalog(**fields):
    case = dict(test=TARGET, kind="synthetic", **fields)
    return {"schema": 1, "scenarios": {"QA03": {
        "title": "保护自检", "expected": "真实到达断言", "pending": "联验", "required": {KEY: case}}}}


def trial(method, **fields):
    report = gate._initial(BASE, HEAD, catalog(**fields))
    sample = type("Probe", (unittest.TestCase,), {"__module__": "test_probe", "test_probe": method})
    runner = unittest.TextTestRunner(
        stream=StringIO(), resultclass=lambda *a, **kw: gate.ControlResult(
            *a, root="test", report=report, save=lambda: None, **kw))
    try:
        runner.run(sample("test_probe"))
    except KeyboardInterrupt:
        pass
    return report["cases"][KEY]


def definitions(text):
    return gate._definitions(FILE, "class Probe:\n    def test_probe(self):\n        " + text)


class GateTests(unittest.TestCase):
    def test_real_outcomes_and_redaction(self):
        def partial(t):
            with t.subTest(note=SECRET):
                t.skipTest(SECRET)
            t.assertTrue(True)

        yes = lambda t: t.assertTrue(True)
        no = lambda t: t.assertEqual(SECRET, "")
        for wanted, method in (
            ("passed", yes), ("skipped", unittest.skip(SECRET)(lambda t: t.fail())),
            ("skipped", partial), ("failed", no), ("error", lambda t: 1/0),
            ("expected_failure", unittest.expectedFailure(lambda t: no(t))),
            ("unexpected_success", unittest.expectedFailure(lambda t: yes(t))),
        ):
            with self.subTest(guard=wanted):
                row = trial(method)
                self.assertEqual(row["status"], wanted)
                self.assertNotIn(SECRET, json.dumps(row))

    def test_missing_samples_and_interruption(self):
        self.assertEqual(trial(lambda t: None)["status"], "zero_samples")

        def stop(t):
            t.assertTrue(True)
            raise KeyboardInterrupt

        self.assertEqual(trial(stop)["status"], "interrupted")
        for fields in ({"count": 0}, {"count": True}, {"subtests": {"phase": 0}}):
            with self.subTest(guard="invalid"), self.assertRaises(ValueError):
                gate._catalog(json.dumps(catalog(**fields)))
        with self.assertRaises(ValueError):
            gate._catalog('{"schema":1,"schema":1,"scenarios":{}}')

    def test_baseline_loss_rename_skip_and_assertion_drift(self):
        old = catalog()
        before = definitions("self.assertEqual(42, 42)")
        new = catalog()
        new["scenarios"]["QA03"]["required"].clear()
        self.assertIn("required_removed", gate._audit(old, new, BASE, [FILE], before, {})["violations"])
        renamed = catalog()
        row = renamed["scenarios"]["QA03"]["required"][KEY]
        row["test"] += "_new"
        after = {row["test"]: before[TARGET]}
        result = gate._audit(old, renamed, BASE, [FILE], before, after)
        self.assertIn("rename_unmapped", result["violations"])
        self.assertEqual(result["renamed"], 1)
        row["renamed_from"] = TARGET
        renamed["review"] = {"ids": ["QA03"], "base": BASE, "reason": "保留相同预期，仅迁移入口"}
        self.assertFalse(gate._audit(old, renamed, BASE, [FILE], before, after)["violations"])
        changed = definitions("self.assertEqual(7, 7)")
        result = gate._audit(old, old, BASE, [FILE], before, changed)
        self.assertEqual(result["assertions"], 1)
        self.assertIn("review_required", result["violations"])
        changed = definitions("self.skipTest('unavailable')")
        self.assertIn("review_required", gate._audit(old, old, BASE, [FILE], before, changed)["violations"])
        doc = catalog()
        doc["scenarios"]["QA03"]["expected"] = "放宽"
        self.assertIn("review_required", gate._audit(old, doc, BASE, [gate.CATALOG], {}, {})["violations"])

    def test_increment_and_evidence_scope(self):
        old = catalog()
        for file, field in (("lib/new_processor.py", "reuse"), ("new_package/feature.py", "reuse"),
                            ("tools/tongzhou_ci.py", "gate"), (".github/workflows/ci.yml", "workflow")):
            with self.subTest(guard="review"):
                result = gate._audit(old, old, BASE, [file], {}, {})
                self.assertIn(field, result["review"])
                self.assertIn("review_required", result["violations"])
        self.assertFalse(gate._audit(old, old, BASE, ["docs/intro.md"], {}, {})["violations"])
        new = deepcopy(old)
        added = TARGET + "_new"
        new["scenarios"]["QA03"]["required"]["QA03.02"] = dict(test=added, kind="synthetic")
        source = {added: ("body", "assert", False)}
        first = gate._audit(old, new, BASE, ["runtime/new.py", FILE], {}, source)
        self.assertFalse(first["violations"])
        self.assertEqual(first["enrolled"], ["QA03.02"])
        again = gate._initial(HEAD, "c" * 40, new)
        self.assertEqual(again["cases"]["QA03.02"]["status"], "not_run")
        self.assertIn("required_removed", gate._audit(new, old, HEAD, [FILE], source, {})["violations"])

    def test_stale_report_rejected(self):
        report = gate._initial(BASE, HEAD, catalog())
        report.update(catalog_sha256="data", audit={"enrolled": [], "violations": []})
        for mutation in ({"commit": BASE}, {"base": HEAD}, {"catalog_sha256": "other"}, {"schema": "old"}):
            with self.subTest(guard="version"), self.assertRaises(ValueError):
                gate._finish(report | mutation, BASE, HEAD, "data")
        self.assertFalse(gate._finish(report, BASE, HEAD, "data"))
        self.assertEqual(report["first_difference"], KEY)
        report["cases"][KEY] = trial(lambda t: t.assertTrue(True))
        self.assertFalse(gate._finish(report, BASE, HEAD, "data"))
        for suite in report["suites"].values():
            suite.update(status="passed", ran=1)
        self.assertTrue(gate._finish(report, BASE, HEAD, "data"))

    def test_required_subcases_and_reuse(self):
        def exercise(t):
            for name in ("reference", "dynamic"):
                with t.subTest(guard=name, note=SECRET):
                    t.assertEqual(1, 1)

        wanted = {"reference": 1, "dynamic": 1}
        row = trial(exercise, subtests=wanted, count=2)
        self.assertEqual(row["status"], "passed")
        self.assertEqual(row["reached"], wanted)
        self.assertNotIn(SECRET, json.dumps(row))
        self.assertEqual(trial(exercise, count=3)["status"], "sample_mismatch")
        self.assertEqual(trial(exercise, subtests={"revoked": 1})["status"], "sample_mismatch")
        with self.subTest(guard="no_dynamic"):
            def reference_only(t):
                with t.subTest(guard="reference"):
                    t.assertTrue(True)
            self.assertEqual(trial(reference_only, subtests=wanted)["status"], "sample_mismatch")

    def test_guard_needs_its_own_assertion(self):
        def exercise(t, mode):
            t.assertTrue(True)
            with t.subTest(guard="reference"):
                t.assertTrue(True)
            with t.subTest(guard="dynamic", note=SECRET):
                if mode == "nested":
                    with t.subTest(guard="other"):
                        t.assertTrue(True)

        for mode in ("empty", "nested", "count_only"):
            with self.subTest(guard="blank", mode=mode):
                fields = {"count": 2} if mode == "count_only" else {"subtests": {"reference": 1, "dynamic": 1}}
                row = trial(lambda t: exercise(t, mode), **fields)
                self.assertEqual(row["status"], "empty_subtest")
                self.assertFalse(row["reached"].get("dynamic"))
                self.assertNotIn(SECRET, json.dumps(row))

    def test_verify_rebuilds_success_from_git_contract(self):
        original = gate._initial(BASE, HEAD, catalog(subtests={"dynamic": 1}))
        original.update(catalog_sha256="data", audit={"enrolled": [], "violations": []})
        report = deepcopy(original)
        report["cases"][KEY].update(status="passed", observed=1, assertions=1, reached={"dynamic": 1})
        for suite in report["suites"].values():
            suite.update(status="passed", ran=1, skipped=0, errors=0, failures=0)
        self.assertTrue(gate._finish(report, BASE, HEAD, "data"))
        self.assertTrue(gate._verify_pass(report, deepcopy(original)))
        for target, fields in (
            ("case", {"test": TARGET + "_other"}),
            ("case", {"required": {}, "reached": {}}),
            ("case", {"observed": True}),
            ("case", {"note": SECRET}),
            ("suite", {"ran": 0}),
            ("suite", {"status": "not_run"}),
            ("report", {"commit": BASE}),
            ("report", {"scenarios": {}}),
            ("report", {"stage": "discover"}),
        ):
            with self.subTest(guard="drift", target=target):
                other = deepcopy(report)
                parts = {"case": other["cases"][KEY], "suite": other["suites"]["test"], "report": other}
                parts[target].update(fields)
                self.assertFalse(gate._verify_pass(other, deepcopy(original)))
