"""控制回归器的隔离夹具，只运行下面临时创建的 unittest 方法。"""
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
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

    def test_one_new_link_cannot_hide_second_control_change(self):
        old, new = catalog(), catalog()
        new["review"] = dict(ids=["QA03"], base=BASE, reason="两项改动已写进本轮说明")
        one, two = TARGET + "_send", TARGET + "_expire"
        required = new["scenarios"]["QA03"]["required"]
        required["QA03.02"] = dict(test=one, kind="synthetic")
        files = ["runtime/sender.py", "lib/platform_flow_coverage.py", FILE]
        after = {one: ("send", "checks1", False), two: ("expire", "checks2", False)}
        for guard, before in (("new", {}), ("changed", {two: ("old", "old", False)})):
            with self.subTest(guard=guard):
                audit = gate._audit(old, new, BASE, files, before, after)
                self.assertEqual(audit["methods"]["linked"], {one: ["QA03.02"]})
                self.assertEqual(audit["methods"]["unlinked_control"], [two])
                self.assertIn("unlinked_control", audit["violations"])
        required["QA03.03"] = dict(test=two, kind="synthetic")
        self.assertFalse(gate._audit(old, new, BASE, files, {}, after)["violations"])

    def test_reuse_requires_unchanged_case_and_method_specific_evidence(self):
        old, new = catalog(), catalog()
        method = TARGET + "_alias"
        files = ["runtime/sender.py", FILE]
        new["review"] = dict(ids=["QA03"], base=BASE, reason="复用同一输入和最终发送断言",
                             reuse={method: dict(case=KEY, reason="同样的报文和许可已由旧例核对")})
        before = definitions("self.assertEqual(42, 42)")
        after = {**before, method: ("alias", "checks", False)}
        audit = gate._audit(old, new, BASE, files, before, after)
        self.assertEqual(audit["methods"]["reuse"], {method: KEY})
        self.assertFalse(audit["violations"])
        for guard, change in (("baseline", {"base": HEAD}), ("wrong_case", {"case": "QA03.02"}),
                              ("no_detail", {"reason": ""}), ("weak_test", {})):
            with self.subTest(guard=guard):
                doc, actual = deepcopy(new), after.copy()
                if guard == "baseline":
                    doc["review"].update(change)
                elif guard == "weak_test":
                    actual.update(definitions("self.assertTrue(True)"))
                else:
                    doc["review"]["reuse"][method].update(change)
                result = gate._audit(old, doc, BASE, files, before, actual)
                self.assertIn("unlinked_control", result["violations"])

    def test_unclassified_test_needs_a_decision_but_agent_has_no_fake_scope(self):
        file = "test/test_ops_query.py"
        target = file + ":Query.test_result"
        body = "class Query:\n    def test_result(self):\n        self.assertTrue(True)"
        old = catalog()

        def audit(imports, doc):
            source = gate._definitions(file, imports + "\n" + body)
            return gate._audit(old, doc, BASE, [file], {}, source)

        independent = audit("from agents import ops_agent", old)
        self.assertEqual(independent["methods"]["non_control"], [target])
        self.assertFalse(independent["violations"])
        unknown = audit("import new_package", old)
        self.assertEqual(unknown["methods"]["unclassified"], [target])
        self.assertIn("unclassified", unknown["violations"])
        doc = catalog()
        doc["review"] = dict(base=BASE, non_control={target: SECRET})
        reviewed = audit("import new_package", doc)
        self.assertFalse(reviewed["violations"])
        self.assertNotIn(SECRET, json.dumps(reviewed))
        self.assertIn("unlinked_control", audit("from safety import guard", doc)["violations"])
        http = "from runtime.http_server import HttpRuntimeServer"
        self.assertIn("unclassified", audit(http, old)["violations"])
        self.assertEqual(audit(http, doc)["methods"]["non_control"], [target])
        self.assertIn("unlinked_control", audit(http + "\nimport phase_check", doc)["violations"])
        doc["review"]["base"] = HEAD
        self.assertIn("unclassified", audit("import new_package", doc)["violations"])

    def test_reg02_isolated_assertions_do_not_close_field_evidence(self):
        def exercise(t):
            for guard in ("dynamic", "reference"):
                with t.subTest(guard=guard):
                    t.assertTrue(True)

        doc = gate._catalog(Path(__file__).with_name("tongzhou_regression.json").read_bytes())
        group = doc["scenarios"]["REG02"]
        key = "REG02.08"
        case = group["required"][key]
        self.assertEqual(case["kind"], "isolated_tcp")
        self.assertEqual(case["subtests"], {"dynamic": 1, "reference": 1})
        selected = {**group, "required": {key: case}, "needs": {key: group["needs"][key]}}
        report = gate._initial(BASE, HEAD, {"scenarios": {"REG02": selected}})
        report.update(catalog_sha256="data", audit={"enrolled": [], "violations": []})
        measured = trial(exercise, subtests=case["subtests"])
        for k in ("status", "observed", "assertions", "reached"):
            report["cases"][key][k] = measured[k]
        for suite in report["suites"].values():
            suite.update(status="passed", ran=1)
        self.assertTrue(gate._finish(report, BASE, HEAD, "data"))
        self.assertEqual(report["scenarios"]["REG02"]["status"], "passed")
        self.assertEqual(report["scenarios"]["REG02"]["pending_evidence"][key], ["field"])
        self.assertFalse(gate._initial(BASE, HEAD, catalog())["scenarios"]["QA03"]["pending"])

    def test_legacy_counterexample_and_evidence_contract(self):
        old = gate._catalog(json.dumps(catalog()))
        self.assertEqual(old["scenarios"]["QA03"]["counterexample"], "联验")
        doc = deepcopy(old)
        doc["scenarios"]["QA03"]["needs"] = {KEY: {"history": SECRET}}
        pending = gate._catalog(json.dumps(doc))
        result = gate._initial(BASE, HEAD, pending)
        self.assertEqual(result["scenarios"]["QA03"]["pending_evidence"], {KEY: ["history"]})
        self.assertNotIn(SECRET, json.dumps(result))
        audit = gate._audit(pending, old, BASE, [gate.CATALOG], {}, {})
        self.assertIn("review_required", audit["violations"])
        for needs in ({"QA03.02": {"field": "未知入口"}}, {KEY: {"field": ""}}, {KEY: {"passed": "仅声明"}}):
            doc["scenarios"]["QA03"]["needs"] = needs
            with self.assertRaises(ValueError):
                gate._catalog(json.dumps(doc))

    def test_discovery_prefix_skip_and_fixture_review(self):
        old = catalog()
        first = "class Probe:\n    def check(self): self.assertEqual(1, 2)\n    def test_probe(self): self.check()"
        extra = "\n    def testSecond(self): self.assertEqual(status, 'skipped')"
        before = gate._definitions(FILE, first)
        after = gate._definitions(FILE, first + extra)
        key = FILE + ":Probe.testSecond"
        audit = gate._audit(old, old, BASE, [FILE], before, after)
        self.assertEqual(audit["methods"]["unlinked_control"], [key])
        self.assertFalse(after[key][2])
        self.assertNotIn("fixture", audit["review"])
        self.assertTrue(gate._definitions(FILE, first + extra.replace(
            "def testSecond", "@unittest.skipIf(condition, 'offline')\n    def testSecond"))[key][2])
        self.assertTrue(definitions("self.skipTest('no data')")[TARGET][2])
        weaker = gate._definitions(FILE, first.replace("self.assertEqual(1, 2)", "pass"))
        result = gate._audit(old, old, BASE, [FILE], before, weaker)
        self.assertIn("fixture", result["review"])
        self.assertIn("review_required", result["violations"])

    def test_source_roots_compile_on_first_file(self):
        from contextlib import redirect_stderr, redirect_stdout
        from tempfile import TemporaryDirectory
        from tools.compile_sources import compile_sources

        with TemporaryDirectory() as temp, redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            root = Path(temp)
            for name in ("app", "datahub", "control", "agents", "models", "safety", "runtime", "infra"):
                (root / name).mkdir()
            self.assertTrue(compile_sources(root))
            for name in ("core", "agent", "qwen", "model", "contracts", "evaluation", "deployment"):
                with self.subTest(guard=name):
                    module = root / name / "nested" / "first.py"
                    module.parent.mkdir(parents=True)
                    module.write_text("def broken(")
                    self.assertFalse(compile_sources(root))
                    module.write_text("value = 1")
                    self.assertTrue(compile_sources(root))
            (root / "runtime").rmdir()
            self.assertFalse(compile_sources(root))

    def test_migration_domains_require_individual_evidence(self):
        file = "test/test_migrating.py"
        method = file + ":Query.test_result"
        body = "\nclass Query:\n    def test_result(self): self.assertTrue(True)"
        for guard, statement, domain, bucket in (
            ("pure", "import agents.ops_agent, agent.harness", "non_control", "non_control"),
            ("qwen_smoke", "from qwen import main", "unknown", "unclassified"),
            ("model_smoke", "import model.qwen.main", "unknown", "unclassified"),
            ("model_client", "from models import gateway", "non_control", "non_control"),
            ("model_http", "import model, runtime.http_server", "unknown", "unclassified"),
            ("model_relative", "from .model import service", "unknown", "unclassified"),
            ("model_control", "import model.qwen, control", "control", "unlinked_control"),
            ("qwen_control", "import qwen, core", "control", "unlinked_control"),
            ("client_control", "import models, core", "mixed", "unlinked_control"),
            ("model_unknown", "import models, model, new_dependency", "unknown", "unclassified"),
            ("core", "from core.queries import flow", "control", "unlinked_control"),
            ("replay", "from evaluation import core", "control", "unlinked_control"),
            ("legacy", "from agents import control_agent", "control", "unlinked_control"),
            ("mixed", "import agent.harness, safety", "mixed", "unlinked_control"),
            ("reverse", "import agents.ops_agent, core.queries", "mixed", "unlinked_control"),
            ("http", "import agent, runtime.http_server", "unknown", "unclassified"),
            ("alias", "from runtime import http_server as shared", "unknown", "unclassified"),
            ("relative", "from .agents import ops_agent", "unknown", "unclassified"),
            ("parent", "import agent\nfrom .. import helper", "unknown", "unclassified"),
            ("contract", "import agent, contracts", "unknown", "unclassified"),
            ("unknown", "import agent, new_dependency", "unknown", "unclassified"),
        ):
            with self.subTest(guard=guard):
                after = gate._definitions(file, statement + body)
                self.assertEqual(after[method][3], domain)
                audit = gate._audit(catalog(), catalog(), BASE, [file], {}, after)
                self.assertEqual(audit["methods"][bucket], [method])
                self.assertEqual(audit["violations"], [] if bucket == "non_control" else [bucket])

    def test_migration_roots_have_no_path_exemption(self):
        for name in ("core", "agent", "qwen", "model", "contracts", "evaluation", "deployment"):
            with self.subTest(guard=name):
                audit = gate._audit(catalog(), catalog(), BASE, [name + "/first.py"], {}, {})
                self.assertTrue(audit["critical"])
                self.assertIn("review_required", audit["violations"])
        for entry in ("tools/compile_sources.py", "tools/verify_control.sh"):
            audit = gate._audit(catalog(), catalog(), BASE, [entry], {}, {})
            self.assertIn("gate", audit["review"])
            self.assertIn("review_required", audit["violations"])

    def test_import_drift_and_direct_control_in_mixed_file(self):
        body = "\nclass Probe:\n    def test_probe(self): self.assertTrue(check())"
        before = gate._definitions(FILE, "from control import check" + body)
        after = gate._definitions(FILE, "from core import check" + body)
        audit = gate._audit(catalog(), catalog(), BASE, [FILE], before, after)
        self.assertIn("fixture", audit["review"])
        self.assertIn("review_required", audit["violations"])

        file = "test/test_both.py"
        method = file + ":Probe.testSecond"
        after = gate._definitions(file, "import agent" + body +
                                  "\n    def testSecond(self): import core.queries")
        doc = catalog()
        doc["review"] = dict(base=BASE, non_control={method: SECRET})
        audit = gate._audit(catalog(), doc, BASE, [file], {}, after)
        self.assertIn(method, audit["methods"]["unlinked_control"])
        self.assertNotIn(SECRET, json.dumps(audit))
