"""以同四套 discover 的实际结果保护通州用例；清单和审查依据随 Git 版本保留。"""
import argparse
import ast
from collections import Counter
from contextlib import contextmanager
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import unittest

from tools.ops_eval_ci import _write, console

CATALOG = "test/tongzhou_regression.json"
ROOTS = ("test", "lib/data_ANS/tests", "lib/control_functions/tests",
         "lib/control_functions/global_processors/tests")
SCHEMA = "tongzhou-ci-v1"
GATE = ("tools/tongzhou_ci.py", "test/test_tongzhou_ci.py")
# 既保留脚本路径本来的复用审查，又核对它们与受检 Git 对象一致。
GATE_SOURCES = (*GATE, "tools/verify_control.sh", "tools/compile_sources.py")
METHOD = re.compile(r"([\w/]+/test_\w+\.py):(\w+\.test\w*)", re.ASCII)
SID = re.compile(r"[A-Z]{2,5}[0-9]{2,3}")


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _git(*args):
    return subprocess.check_output(["git", *args], stderr=subprocess.DEVNULL)


def _revision(ref):
    return _git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()


def _root(file):
    return next((root for root in ROOTS if file.startswith(root + "/")), None)


def _object(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("重复的清单键")
    return dict(pairs)


def _catalog(data):
    doc = json.loads(data, object_pairs_hook=_object)
    if doc["schema"] != 1 or not doc["scenarios"]:
        raise ValueError("场景清单为空或版本不支持")
    for sid, group in doc["scenarios"].items():
        # 历史索引的 pending 是反例描述，不是对本次验收结果的声明。
        if "pending" in group:
            if "counterexample" in group:
                raise ValueError("反例描述重复")
            group["counterexample"] = group.pop("pending")
        if not SID.fullmatch(sid) or not all(group.get(k) for k in ("title", "expected", "counterexample", "required")):
            raise ValueError("场景缺少范围或预期")
        needs = group.get("needs", {})
        if not isinstance(needs, dict) or needs.keys() - group["required"].keys():
            raise ValueError("待证事项必须关联本组子项")
        for sources in needs.values():
            if (not isinstance(sources, dict) or not sources or sources.keys() - {"isolated", "history", "field"}
                    or not all(isinstance(v, str) and v.strip() for v in sources.values())):
                raise ValueError("待证事项需说明证据来源和缺项")
        for key, case in group["required"].items():
            match = METHOD.fullmatch(case["test"])
            labels = case.get("subtests", {})
            if (not re.fullmatch(sid + r"\.\d{2,3}", key) or not match or not _root(match[1])
                    or case["kind"] not in ("static", "synthetic", "isolated_tcp", "history")
                    or any(type(n) is not int or n < 1 for n in [case.get("count", 1), *labels.values()])
                    or not all(re.fullmatch(r"[a-z][a-z0-9_]{0,31}", k) for k in labels)):
                raise ValueError("子场景、测试入口或正样本期望无效")
    return doc


def _cases(doc):
    return {key: case for g in doc["scenarios"].values() for key, case in g["required"].items()}


def _domain(tree):
    """只用依赖提示分类。跨域或证据不足的方法仍须由本次评审逐项说明。"""
    imports = set()
    relative = False
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            # 测试目录的相对导入不能仅凭同名模块自动认定为独立 Agent。
            relative |= bool(node.level)
            if node.module in {"runtime", "agents", "evaluation"}:
                imports.update(f"{node.module}.{item.name}" for item in node.names)
            else:
                imports.add(node.module or "")
        elif isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names)
    shared = imports & {"runtime.http_server", "runtime.ops_session",
                        "agents.mcp_server", "agents.observation_queries"}
    # 旧 agents 下仍有交通业务，evaluation/core 下的控制对照也要逐项核验。
    control_modules = {"evaluation.core", "agents.control_agent", "agents.control_tools", "agents.experts"}
    direct = {name for name in imports if ".".join(name.split(".")[:2]) in control_modules}
    packages = {name.partition(".")[0] for name in imports - shared - direct} - sys.stdlib_module_names
    control = packages & {"core", "control", "safety", "lib", "phase_check", "datahub", "Lambdas", "runtime"}
    other = packages & {"agent", "agents", "models"}
    # 服务实现单独审查。不可把 model / qwen 当成既有 models 客户端自动豁免。
    if control or direct:
        return "mixed" if other else "control"
    return "non_control" if not relative and not shared and other and packages == other else "unknown"


def _skip_marker(node):
    name = node.func if isinstance(node, ast.Call) else node
    return getattr(name, "attr", getattr(name, "id", None)) in {"skip", "skipIf", "skipUnless", "skipTest"}


def _test_method(node):
    return (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith(unittest.TestLoader.testMethodPrefix))


def _definitions(file, source):
    """仅解析变化的测试源。方法体改动、改名和断言变化单列，避免依赖行号。"""
    result = {}
    tree = ast.parse(source)
    domain = _domain(tree)
    # 同文件的夹具、辅助断言或类级装饰器变化也要复核已关联方法。
    helpers = []
    for item in tree.body:
        if isinstance(item, ast.ClassDef):
            helpers.extend(item.decorator_list)
            helpers.extend(n for n in item.body if not _test_method(n))
        else:  # 同名夹具若换了导入来源，也要审查。
            helpers.append(item)
    fixture = _sha(str(list(map(ast.dump, helpers))).encode())
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef):
            continue
        for node in cls.body:
            if not _test_method(node):
                continue
            key = f"{file}:{cls.name}.{node.name}"
            if key in result:
                raise ValueError("同名方法覆盖")
            node.name = "_"
            checks = [x for x in ast.walk(node) if isinstance(x, ast.Assert)
                      or (isinstance(x, ast.Call) and isinstance(x.func, ast.Attribute)
                          and x.func.attr.startswith(("assert", "skip", "fail", "subTest")))]
            skipped = any(map(_skip_marker, cls.decorator_list + node.decorator_list + checks))
            # 混合文件里直接依赖控制的单个方法也不能用非控制说明豁免。
            scope = domain
            if domain == "mixed" and _domain(node) in ("control", "mixed"):
                scope = "control"
            result[key] = (_sha(ast.dump(node).encode()), _sha(str(list(map(ast.dump, checks))).encode()),
                           skipped, scope, fixture)
    return result


def _classify_tests(prior, current, changed, after, review, fixtures):
    """逐个方法核对，PR 级的 review 或另一个方法的关联不能证明本项。"""
    by_method = {}
    for key, case in current.items():
        by_method.setdefault(case["test"], []).append(key)
    protected = {row["test"].partition(":")[0] for row in [*prior.values(), *current.values()]}
    linked, reused, exempt, unlinked, unknown = {}, {}, [], [], []
    for test in sorted(changed):
        if test in by_method:
            linked[test] = sorted(by_method[test])
            continue
        file = test.partition(":")[0]
        domain = after[test][3] if len(after[test]) > 3 else "unknown"
        control = file in protected or _root(file) != "test" or domain in ("control", "mixed")
        proof = review.get("reuse", {}).get(test, {})
        key = proof.get("case")
        if (key in prior and prior[key] == current.get(key)
                and key.partition(".")[0] in review.get("ids", ())
                and len(proof.get("reason", "").strip()) >= 8
                and prior[key]["test"] not in (changed | fixtures) and not after[test][2]):
            reused[test] = key
        elif (not control and domain == "non_control") or (
                domain != "control" and _root(file) == "test" and file not in GATE
                and len(review.get("non_control", {}).get(test, "").strip()) >= 8):
            exempt.append(test)
        elif control:
            unlinked.append(test)
        else:
            unknown.append(test)
    return dict(linked=linked, reuse=reused, non_control=exempt,
                unlinked_control=unlinked, unclassified=unknown)


def _audit(old, doc, base, files, before, after):
    """相对可信基点做增量核对。清单的删减不能靠同时删除用例消除。"""
    prior, current = _cases(old), _cases(doc)
    old_groups, groups = old["scenarios"], doc["scenarios"]
    causes, changed, approvals = [], set(), set()
    for sid, group in old_groups.items():
        if sid not in groups:
            causes.append("scenario_removed")
        elif any(groups[sid].get(k) != group.get(k)
                 for k in ("expected", "counterexample", "pending", "title", "needs")):
            approvals.add("expectation")
            changed.add(sid)
    fixtures = {k for k in before.keys() & after.keys() if before[k][4:] != after[k][4:]}
    for key, case in prior.items():
        if key not in current:
            causes.append("required_removed")
            continue
        new = current[key]
        if case["test"] != new["test"] and new.get("renamed_from") != case["test"]:
            causes.append("rename_unmapped")
        if case != new:
            changed.add(key.split(".")[0])
            approvals.add("contract")
        if before.get(case["test"], ())[:3] != after.get(new["test"], ())[:3]:
            changed.add(key.split(".")[0])
            approvals.add("test_body")
        if case["test"] in fixtures:
            changed.add(key.split(".")[0])
            approvals.add("fixture")
    added = after.keys() - before.keys()
    removed = before.keys() - after.keys()
    touched = {k for k in before.keys() & after.keys() if before[k][:3] != after[k][:3]}
    assertions = {k for k in touched if before[k][1] != after[k][1]}
    skipped = {k for k in touched | added if after[k][2]}
    renamed = {k for k in added if any(before[r][0] == after[k][0] for r in removed)}
    gate = any(f in GATE_SOURCES for f in files)
    workflow = any(f.startswith(".github/workflows/") for f in files)
    if gate:
        approvals.add("gate")
    if workflow:
        approvals.add("workflow")
    new_cases = sorted(current.keys() - prior.keys())
    linked = {current[k]["test"] for k in new_cases}
    critical = any(not (_root(f) or f == CATALOG or f in GATE or f.endswith((".md", ".rst"))
                       or f.startswith(("agents/", "models/", "web/", "docs/", ".github/")) or f == "runtime/ops_session.py") for f in files)
    if critical and not linked.intersection(added | touched):
        approvals.add("reuse")
    review = doc.get("review", {})
    reviewed = set(review.get("ids", ()))
    justified = (review.get("base") == base and reviewed and reviewed <= groups.keys()
                 and changed <= reviewed and len(review.get("reason", "").strip()) >= 8)
    # 独立模块的非控制说明也要绑定完整基点，但不要求填虚假的通州 ID。
    evidence = review if review.get("base") == base else {}
    methods = _classify_tests(prior, current, added | touched, after, evidence, fixtures)
    if methods["reuse"]:
        approvals.add("reuse")
    if methods["unlinked_control"]:
        causes.append("unlinked_control")
    if methods["unclassified"]:
        causes.append("unclassified")
    if prior and approvals and not justified:
        causes.append("review_required")
    return dict(violations=sorted(set(causes)), critical=critical, changed=sorted(changed),
                review=sorted(approvals), justified=bool(justified),
                methods=methods,
                basis_sha256=_sha(json.dumps(evidence, sort_keys=True).encode()) if evidence else None,
                enrolled=new_cases, added=len(added), removed=len(removed), renamed=len(renamed),
                assertions=len(assertions), skipped=len(skipped), changed_methods=len(touched))


def _initial(base, head, doc):
    rows = {}
    for key, case in _cases(doc).items():
        rows[key] = dict(status="not_run", test=case["test"], evidence=case["kind"],
                         expected=case.get("count", 1), observed=0,
                         required=case.get("subtests", {}), reached={})
    return dict(schema=SCHEMA, base=base, commit=head, status="not_run", stage="audit",
                suites={root: {"status": "not_run"} for root in ROOTS}, cases=rows,
                scenarios={sid: dict(status="not_run", pending=bool(group.get("needs")),
                                     pending_evidence={k: sorted(v) for k, v in group.get("needs", {}).items()})
                           for sid, group in doc["scenarios"].items()})


def _prepare(path, ref):
    head, base = _revision("HEAD"), _revision(ref)
    raw = _git("show", f"{head}:{CATALOG}")
    doc = _catalog(raw)
    report = _initial(base, head, doc)
    report["catalog_sha256"] = _sha(raw)
    report["status"] = "interrupted"
    if path is not None:
        _write(path, report)
    if head == base or _git("merge-base", base, head).decode().strip() != base:
        raise ValueError("基点必须是待测版本之前的提交")
    listed = _git("ls-tree", "--name-only", base, "--", CATALOG)
    old = _catalog(_git("show", f"{base}:{CATALOG}")) if listed else {"scenarios": {}}
    files = _git("diff", "--no-renames", "--name-only", "-z", base, head).decode().split("\0")[:-1]
    before, after = {}, {}
    for file in files:
        if not (_root(file) and Path(file).match("test_*.py")):
            continue
        for sha, target in ((base, before), (head, after)):
            if _git("ls-tree", "--name-only", sha, "--", file):
                target.update(_definitions(file, _git("show", f"{sha}:{file}")))
    audit = _audit(old, doc, base, files, before, after)
    audit["bootstrap"] = not listed
    audit["files"] = [{
        "role": "workflow" if f.startswith(".github/workflows/") else "gate" if f in GATE_SOURCES else "catalog",
        "before": _sha(_git("ls-tree", base, "--", f)),
        "after": _sha(_git("ls-tree", head, "--", f)),
    } for f in files if f in GATE_SOURCES or f == CATALOG or f.startswith(".github/workflows/")]
    report["audit"] = audit
    # 不使用未提交的清单或方法定义。缺失的文件仍要由结果阶段逐项报未发现。
    entries = {case["test"].split(":")[0] for case in _cases(doc).values()}
    inputs = {file: _sha(_git("ls-tree", head, "--", file)) for file in entries}
    for row in report["cases"].values():
        row["test_source_sha256"] = inputs[row["test"].split(":")[0]]
    for file in sorted(entries | {CATALOG, *GATE_SOURCES}):
        if (not Path(file).is_file() or Path(file).is_symlink()
                or Path(file).read_bytes() != _git("show", f"{head}:{file}")):
            audit["violations"].append("source_mismatch")
            break
    report.update(status="not_run", stage="discover")
    if path is not None:
        _write(path, report)
    return report


class ControlResult(unittest.TextTestResult):
    """复用原 TestCase 和 TestResult。仅对命中的方法统计实际到达的断言及子场景。"""

    def __init__(self, *args, root, report, save, **kwargs):
        super().__init__(*args, **kwargs)
        self.rows = {}
        self.save = save
        for row in report["cases"].values():
            file, method = row["test"].split(":")
            if _root(file) == root:
                module = Path(file).relative_to(root).with_suffix("").as_posix().replace("/", ".")
                self.rows.setdefault(f"{module}.{method}", []).append(row)

    def startTest(self, test):
        super().startTest(test)
        self.matches = self.rows.get(test.id(), ())
        if not self.matches:
            return
        self.checks = self.subcases = 0
        self.labels = Counter()
        self.samples = []
        self.counts = [len(values) for values in self._outcomes()]
        for row in self.matches:
            row["status"] = "interrupted" if row["status"] == "not_run" else "duplicate"
        self.save()
        name = test._testMethodName
        bound = getattr(test, name)

        @wraps(bound)
        def measure(*args, **kwargs):
            # setUp 和 tearDown 的通用断言不能代替业务断言。
            saved = {"subTest": test.__dict__.get("subTest")}
            original_subtest = test.subTest

            @contextmanager
            def sample(*a, **kw):
                # 只有本子项内执行的断言有效；嵌套子项不继承外层名称或借用兄弟的断言。
                self.samples.append([kw.get("guard"), False])
                try:
                    with original_subtest(*a, **kw):
                        yield
                finally:
                    self.samples.pop()

            def counted(fn):
                @wraps(fn)
                def checked(*a, **kw):
                    self.checks += 1
                    if self.samples:
                        self.samples[-1][1] = True
                    return fn(*a, **kw)
                return checked
            try:
                test.subTest = sample
                for attr in dir(unittest.TestCase):
                    if attr.startswith("assert"):
                        saved[attr] = test.__dict__.get(attr)
                        setattr(test, attr, counted(getattr(test, attr)))
                return bound(*args, **kwargs)
            finally:
                for attr, original in saved.items():
                    if original is None:
                        test.__dict__.pop(attr, None)
                    else:
                        setattr(test, attr, original)
        setattr(test, name, measure)

    def addSubTest(self, test, subtest, err):
        if self.matches and err is None and self.samples:
            label, checked = self.samples[-1]
            if checked:
                self.subcases += 1
                if isinstance(label, str):
                    self.labels[label] += 1
            else:
                for row in self.matches:
                    if row["expected"] > 1 or (isinstance(label, str) and label in row["required"]):
                        row["status"] = "empty_subtest"
        super().addSubTest(test, subtest, err)

    def _outcomes(self):
        return self.errors, self.failures, self.skipped, self.expectedFailures, self.unexpectedSuccesses

    def addSuccess(self, test):
        for row in self.matches:
            if row["status"] == "interrupted":
                row["status"] = "passed"
        super().addSuccess(test)

    def stopTest(self, test):
        try:
            if not self.matches:
                return
            test.__dict__.pop(test._testMethodName, None)
            statuses = ("error", "failed", "skipped", "expected_failure", "unexpected_success")
            state = next((key for key, values, old in zip(statuses, self._outcomes(), self.counts)
                          if len(values) > old), None)
            for row in self.matches:
                row["assertions"] = self.checks
                row["observed"] = self.subcases if row["expected"] > 1 else int(self.checks > 0)
                row["reached"] = {k: self.labels[k] for k in row["required"]}
                if state:
                    row["status"] = state
                elif row["status"] == "passed":
                    if not self.checks or not row["observed"]:
                        row["status"] = "zero_samples"
                    elif row["observed"] != row["expected"] or row["reached"] != row["required"]:
                        row["status"] = "sample_mismatch"
            self.save()
        finally:
            super().stopTest(test)


def _suite(root, path):
    report = json.loads(path.read_bytes())
    info = report["suites"][root]
    info.update(status="interrupted")
    def save():
        _write(path, report)
    save()
    suite = unittest.TestLoader().discover(root, pattern="test_*.py")
    runner = unittest.TextTestRunner(
        resultclass=lambda *a, **kw: ControlResult(*a, root=root, report=report, save=save, **kw))
    result = runner.run(suite)
    for row in report["cases"].values():
        if _root(row["test"].split(":")[0]) == root and row["status"] == "not_run":
            row.update(status="not_discovered")
    ok = result.wasSuccessful() and result.testsRun > 0 and not result.shouldStop
    info.update(status="passed" if ok else "failed", ran=result.testsRun, skipped=len(result.skipped),
                errors=len(result.errors), failures=len(result.failures))
    save()
    return 0 if ok else 1


def _finish(report, base, head, digest):
    if ((report.get("schema"), report.get("base"), report.get("commit"), report.get("catalog_sha256"))
            != (SCHEMA, base, head, digest)):
        raise ValueError("回归报告与待测版本不符")
    if not report["cases"] or set(report["suites"]) != set(ROOTS):
        raise ValueError("回归报告不完整")
    audit = report["audit"]
    for row in report["cases"].values():
        if row["status"] == "passed" and (
                row["observed"] != row["expected"] or row["observed"] <= 0
                or not row.get("assertions") or row["required"] != row["reached"]):
            row["status"] = "sample_mismatch"
    for sid, scope in report["scenarios"].items():
        entries = {k: r for k, r in report["cases"].items() if k.startswith(sid + ".")}
        first = next((k for k, r in entries.items() if r["status"] != "passed"), None)
        scope.update(required=len(entries), passed=sum(r["status"] == "passed" for r in entries.values()),
                     enrolled=sum(k in audit["enrolled"] for k in entries),
                     status=entries[first]["status"] if first else "passed", first_difference=first)
    failures = [k for k, row in report["cases"].items() if row["status"] != "passed"]
    incomplete = [root for root in ROOTS if report["suites"][root]["status"] != "passed"
                  or not report["suites"][root].get("ran")]
    report.update(stage="finished", status="failed" if failures or incomplete or audit["violations"] else "passed",
                  first_difference=next(iter(audit["violations"] or failures or incomplete), None))
    return report["status"] == "passed"


def _verify_pass(report, expected):
    """从 Git 的基点和受检提交重建契约，只接收实际计数，复核完整通过报告。"""
    for root, suite in expected["suites"].items():
        actual = report["suites"][root]
        ran, skipped = actual["ran"], actual["skipped"]
        if type(ran) is not int or ran < 1 or type(skipped) is not int or skipped < 0:
            return False
        suite.update(status="passed", ran=ran, skipped=skipped, failures=0, errors=0)
    for key, row in expected["cases"].items():
        checks = report["cases"][key]["assertions"]
        if type(checks) is not int or checks < max(row["expected"], sum(row["required"].values())):
            return False
        row.update(status="passed", observed=row["expected"], reached=row["required"], assertions=checks)
    ok = _finish(expected, expected["base"], expected["commit"], expected["catalog_sha256"])
    # 严格比较 JSON 类型、实际方法、来源、必达标签、Git 依据和逐场景汇总，拒绝额外原文。
    return ok and json.dumps(report, sort_keys=True) == json.dumps(expected, sort_keys=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--base", default="HEAD^")
    parser.add_argument("--suite", choices=ROOTS, help=argparse.SUPPRESS)
    parser.add_argument("--init", action="store_true", help="仅初始化，用于依赖安装前保留未运行状态")
    parser.add_argument("--verify", action="store_true", help="重验报告版本和结果，不重复运行测试")
    args = parser.parse_args(argv)
    path = args.output.absolute()
    if args.suite:
        return _suite(args.suite, path)
    head, base = _revision("HEAD"), _revision(args.base)
    if args.verify:
        try:
            report = json.loads(path.read_bytes(), object_pairs_hook=_object)
            if report["status"] == "passed" and _verify_pass(report, _prepare(None, args.base)):
                return 0
        except (OSError, ValueError, KeyError, TypeError):
            pass
        print("通州控制回归未通过、未执行或报告不符", file=sys.stderr)
        return 1
    _write(path, dict(schema=SCHEMA, base=base, commit=head, status="interrupted", stage="catalog"))
    initial = _prepare(path, args.base)
    if args.init:
        return 0
    code = 0
    for root in ROOTS:
        env = os.environ.copy()
        if root != "test":
            env.pop("AITC_OPS_CI_FILE", None)
        cmd = [sys.executable, "-m", "tools.tongzhou_ci", "--suite", root, "--output", str(path)]
        print(root, flush=True)
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, errors="replace", env=env) as proc:
            console(proc.stdout)
        code = code or proc.returncode
    report = json.loads(path.read_bytes())
    if set(report["cases"]) != set(initial["cases"]):
        raise ValueError("部分必测项丢失")
    ok = _finish(report, base, head, initial["catalog_sha256"])
    if code:
        report["status"] = "failed"
    _write(path, report)
    for category in ("unlinked_control", "unclassified"):
        for method in report["audit"]["methods"][category]:
            print(category, method)
    print("通州回归", report["status"], "首个差异", report["first_difference"])
    return code or int(not ok)


if __name__ == "__main__":
    raise SystemExit(main())
