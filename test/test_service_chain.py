"""CI 只测跨进程证据核验。隔离安装实跑使用 test.fixtures.service_chain。"""
from copy import deepcopy
from unittest import TestCase

from agents.observation_contract import plan_reply
from test.fixtures.service_chain import GENERATED, ROAD, verify_answer


class InstalledChainProofTests(TestCase):
    def test_separate_approval_batch_from_previous_read(self):
        row = dict(status="published", batch_id="b", decision_trace_id="decision-b", program="2", greens=[50, 35])
        read = dict(count=1, road=ROAD, batch="b")
        answer = plan_reply(ROAD, "published", "b", dict(program=2, greens=[50, 35]))
        answer["summary"] += "信号机执行需另核同批现场反馈。"
        step = dict(name="tool", tool=GENERATED, step_id="step", arguments=dict(cross_id=ROAD), batch_id="b")
        answer["meta"] = {"trace": {"steps": [step]}}
        verify_answer(row, answer, read, approved=False)
        with self.assertRaises(AssertionError):
            verify_answer(row, answer, read, approved=True)
        step["tool_call_id"] = "call"
        verify_answer(row, answer, read, approved=True)
        with self.assertRaises(AssertionError):
            verify_answer(row, answer, dict(read, batch="a"), approved=True)
        with self.assertRaises(AssertionError):
            verify_answer(row, answer, dict(read, count=0), approved=True)
        with self.assertRaises(AssertionError):
            verify_answer(dict(row, decision_trace_id=None), answer, read, approved=True)
        for field, value in (("tool", "unsafe"), ("arguments", {"cross_id": "1900002"}), ("batch_id", "a")):
            bad = deepcopy(answer)
            bad["meta"]["trace"]["steps"][0][field] = value
            with self.subTest(field=field), self.assertRaises(AssertionError):
                verify_answer(row, bad, read, approved=True)
        bad = deepcopy(answer)
        bad["data"]["plan"]["greens"].reverse()
        with self.assertRaises(AssertionError):
            verify_answer(row, bad, read, approved=True)
        bad = deepcopy(answer)
        bad["summary"] = bad["summary"].replace("方案 2", "方案 1")
        with self.assertRaises(AssertionError):
            verify_answer(row, bad, read, approved=True)

    def test_nearest_rank_latency_includes_every_measurement_once(self):
        from test.fixtures.service_profiles import distribution

        self.assertEqual(distribution(range(20)), dict(n=20, p50=9, p95=18, maximum=19))
        with self.assertRaises(AssertionError):
            distribution([])
        with self.assertRaises(AssertionError):
            distribution([1, float("nan")])

    def test_revocation_requires_core_denial_and_no_disclosure(self):
        from test.fixtures.service_chain import verify_denial

        row = dict(batch_id="batch-b", decision_trace_id="decision-b")
        read = dict(at=1, count=1, road=ROAD, batch="batch-b")
        wire = dict(statuses=[403], sizes=[0])
        refused = dict(data=dict(status="unavailable"))
        verify_denial(refused, row, read, wire, 2, 3)
        for response, observed, result, at in (
            (dict(wire, statuses=[200]), read, refused, 2),
            (dict(wire, sizes=[1]), read, refused, 2),
            (wire, dict(read, count=0), refused, 2),
            (wire, dict(read, batch="batch-a"), refused, 2),
            (wire, read, dict(refused, summary="batch-b"), 2),
            (wire, read, dict(refused, meta={"greens": [50, 35]}), 2),
            (wire, read, refused, 0),
            (wire, read, refused, 4),
        ):
            with self.assertRaises(AssertionError):
                verify_denial(result, row, observed, response, at, 3)
