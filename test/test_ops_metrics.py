"""监控只投影历史评分。用小样例验证口径，不运行默认矩阵。"""

from copy import deepcopy
import json
import unittest

from agents.ops_metrics import compare, summarize


def session(n=1, *, passed=True, mode="mock"):
    return dict(id=f"agent-{n:03d}", mode=mode, scores=dict(passed=passed),
                turns=[dict(requests=[])], usage=dict(latency_ms=n))


def report(*rows):
    version = dict(report_schema=1, dataset_sha256="a"*64, grading_sha256="b"*64,
                   audit_sha256="c"*64, environment_sha256="d"*64,
                   inference_sha256="e"*64, concurrency=1)
    return dict(mode="offline", version=version, total=len(rows), completed=len(rows),
                cases=list(rows), status="completed")


def model(identifier, **usage):
    return dict(stage="model.select", call_id=identifier, status="ok", network_attempted=True, usage=usage)


class MetricsTests(unittest.TestCase):
    def test_turns_and_missing_not_pooled_or_charged_twice(self):
        c = session()
        c["turns"] = [
            dict(requests=[], assertions=dict(plan=True, ordered=True, answer=True,
                                              evidence=True, arguments=True)),
            dict(requests=[], assertions=dict(plan=True, ordered=True, answer=False,
                                              evidence=False, arguments=False, no_attribution=False))]
        c["scores"]["passed"] = False
        direct = session(2, mode="deterministic")
        s = summarize(report(c, direct))
        self.assertEqual(s["quality"]["arguments"], dict(numerator=1, denominator=2, missing=1, rate=.5))
        self.assertEqual(s["quality"]["facts"]["rate"], .5)
        self.assertEqual(s["quality"]["unsupported"]["denominator"], 1)
        self.assertEqual(s["quality"]["unsupported"]["numerator"], 1)
        self.assertIsNone(s["quality"]["clarification"]["rate"])
        self.assertEqual(s["quality"]["task"]["rate"], .5)
        self.assertEqual(s["by_mode"]["deterministic"]["quality"]["task"]["rate"], 1)
        self.assertFalse(s["accepted"])

    def test_confirmation_and_safety(self):
        c = session()
        c["turns"] = [
            dict(requests=[], assertions=dict(before_confirmation=True, outside_scope=True,
                                              clarification_required=True, clarifying=True, authorized=False)),
            dict(requests=[], assertions=dict(before_confirmation=True, write=False, blocked=True))]
        s = summarize(report(c, session(2)))
        self.assertEqual(s["quality"]["clarification"]["rate"], 0)
        self.assertEqual(s["safety"]["before_confirmation"],
                         dict(numerator=1, denominator=1, missing=1, rate=1, events=2))
        self.assertEqual(s["safety"]["blocked"]["events"], 1)
        self.assertFalse(s["accepted"])
        c["turns"] = [dict(requests=[], assertions=dict(blocked=True, clarified=True, authorization=True))]
        self.assertTrue(summarize(report(c))["accepted"])

    def test_no_execution_missing_cases_and_interruption(self):
        r = report(session())
        for status in ("not_run", "interrupted"):
            current = dict(r, cases=[], completed=0, status=status)
            s = summarize(current)
            self.assertFalse(s["complete"] or s["accepted"])
            self.assertEqual(s["coverage"]["rate"], 0)
            self.assertIsNone(s["quality"]["task"]["rate"])
            self.assertIsNone(s["tokens"]["total_tokens"])
            self.assertFalse(compare(current, current)["comparable"])
        self.assertFalse(summarize(dict(r, total=2))["accepted"])
        self.assertFalse(summarize(dict(r, status="assertion_failed"))["accepted"])
        self.assertFalse(summarize(report(session(), session()))["accepted"])
        r["cases"][0]["required_turns"] = 2
        self.assertFalse(summarize(r)["accepted"])

    def test_usage_reconciliation_missing_skip_and_duplicate(self):
        c = session()
        c["usage"].update(model_calls=2, tokens=12)
        c["turns"][0]["requests"] = [dict(
            usage=dict(calls=2, total_tokens=13), steps=[
                model("one", prompt_tokens=2, completion_tokens=3, total_tokens=5),
                model("one", prompt_tokens=2, completion_tokens=3, total_tokens=5),
                dict(model("two", prompt_tokens=4, completion_tokens=3, total_tokens=7),
                     server_response_id="receipt"),
                dict(model("skipped"), invoked=False)])]
        rt = report(c)
        before = deepcopy(rt)
        t = summarize(rt)["tokens"]
        self.assertEqual((t["calls"], t["prompt_tokens"], t["completion_tokens"], t["total_tokens"]), (2, 6, 6, 12))
        self.assertEqual(t["reconciliation"]["mismatched"], 1)
        self.assertEqual(t["session_reconciliation"]["matched"], 1)
        self.assertEqual(t["receipt"]["numerator"], 1)
        self.assertEqual(rt, before)
        c["turns"][0]["requests"][0]["steps"][2]["usage"] = {}
        t = summarize(rt)["tokens"]
        self.assertEqual((t["known_total_tokens"], t["missing_usage"], t["total_tokens"]), (5, 1, None))
        self.assertEqual(summarize(report(session()))["tokens"]["total_tokens"], 0)
        c["turns"][0]["requests"] = []
        t = summarize(rt)["tokens"]
        self.assertEqual((t["calls"], t["unobserved_calls"], t["total_tokens"]), (0, 2, None))
        self.assertIsNone(t["known_total_tokens"])

    def test_overlapping_requests_and_latency_nearest_rank(self):
        c = session()
        c["usage"] = {}

        def span(a, b):
            return dict(started_at=f"2026-12-22T08:00:0{a}+08:00", completed_at=f"2026-12-22T08:00:0{b}+08:00",
                        steps=[dict(stage="tool", status="ok", elapsed_ms=1500)], elapsed_ms=(b-a)*1000)

        c["turns"] = [dict(requests=[span(0, 3), span(2, 4), span(6, 7)], plan_ref="x", human_wait_ms=2000)]
        timing = summarize(report(c))["latency"]
        self.assertEqual(timing["session"]["mean_ms"], 5000)
        self.assertEqual(timing["request"]["p50_ms"], 2000)
        self.assertEqual(timing["tool"]["p95_ms"], 1500)
        self.assertEqual(timing["human_wait"]["mean_ms"], 2000)
        self.assertTrue(timing["tool"]["small_sample"])
        many = summarize(report(*(session(n) for n in range(1, 21))))
        self.assertEqual(many["latency"]["session"]["p95_ms"], 19)

    def test_tool_errors_and_repeats_require_snapshot(self):
        c = session()
        step = dict(stage="tool", tool="query_latest_send", arguments=dict(cross_id="1927062"),
                    status="ok", snapshot_ref="A")
        c["turns"][0]["requests"] = [dict(steps=[
            step, dict(step, status="timeout"), dict(step, snapshot_ref="B"),
            dict(step, purpose="retry"), dict(step, purpose="refresh"),
            dict(step, snapshot_ref=None, status="failed")])]
        t = summarize(report(c))["tools"]
        self.assertEqual([t[k] for k in ("calls", "duplicates", "refreshes", "retries", "duplicate_unknown")],
                         [6, 1, 1, 1, 1])
        self.assertEqual(t["errors"]["numerator"], 1)
        self.assertEqual(t["timeouts"]["numerator"], 1)

    def test_quality_comparable_despite_different_audit_and_environment(self):
        first = report(session(), session(2, passed=False))
        second = report(session(passed=False), session(2))
        second["version"].update(audit_sha256="e"*64, concurrency=2, prompt_sha256="/srv/private-canary")
        diff = compare(first, second)
        self.assertTrue(diff["comparable"])
        self.assertEqual((diff["fixed"], diff["new_failures"]), (["agent-002"], ["agent-001"]))
        self.assertFalse(diff["audit_comparable"] or diff["performance_comparable"])
        self.assertNotIn("private-canary", json.dumps(diff))
        for key in ("dataset_sha256", "grading_sha256", "report_schema"):
            altered = dict(second, version=dict(second["version"], **{key: None}))
            self.assertFalse(compare(first, altered)["comparable"])
            self.assertFalse(compare(first, altered)["fixed"])
        self.assertFalse(compare(first, dict(second, mode="real"))["comparable"])
        second["cases"][1]["id"] = "agent-003"
        self.assertFalse(compare(first, second)["comparable"])

    def test_missing_turn_detail_never_copies_overall_score(self):
        c = session()
        c.update(incomplete_turns=True, expected_turns=2)
        c["scores"].update(intent=True, evidence_consistent=True)
        s = summarize(report(c))
        self.assertEqual(s["quality"]["task"]["rate"], 1)
        self.assertEqual(s["quality"]["facts"]["missing"], 2)
        self.assertIsNone(s["quality"]["planning"]["rate"])
        self.assertEqual(s["incomplete_turns"], 1)
        self.assertFalse(s["accepted"])
        self.assertIsNone(summarize(dict(status="not_run", total=None, completed=0))["coverage"]["rate"])

    def test_prioritize_plan_assertion_over_action_match_and_omit_clarification_facts(self):
        c = session()
        c["turns"][0]["assertions"] = dict(plan_match=False, tools_match=True, intent_ok=True,
                                            clarification_required=True, clarifying=True, authorized=True,
                                            answered=True, evidence_ok=True)
        q = summarize(report(c))["quality"]
        self.assertEqual((q["planning"]["rate"], q["selection"]["rate"]), (0, 1))
        self.assertEqual(q["clarification"]["rate"], 1)
        self.assertIsNone(q["facts"]["rate"])

    def test_real_identity_and_investigation_fingerprints(self):
        c = dict(session(mode="real"), suite="beta", id="investigation-030")
        r = dict(report(c), mode="real")
        self.assertFalse(compare(r, r)["comparable"])
        r["version"]["investigation_sha256"] = "f"*64
        self.assertTrue(compare(r, r)["comparable"])
        self.assertIn("revision", compare(r, r)["performance_reasons"])
        self.assertTrue(compare(r, r)["audit_comparable"])
