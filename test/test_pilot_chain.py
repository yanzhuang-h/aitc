"""轻量反例覆盖演练验收条件。完整启动与回环实测单独在测试机执行。"""
from copy import deepcopy
from unittest import TestCase

from test.fixtures.pilot_chain import verify


def example():
    cycles = []
    for i, program in enumerate(("1", "2", "2", None, "1")):
        cycles.append(dict(program=program, greens={"1": [42, 35], "2": [50, 35], None: None}[program],
                           batch_id=f"b{i}", decision_trace_id=f"d{i}", broadcast_id=f"s{i}",
                           reason="no_matching_controller_reference" if i == 3 else None,
                           withdrawn_batch="b2" if i == 3 else None, status="withheld" if i == 3 else "published",
                           frames=4 if i == 3 else 5, sent=4 if i == 3 else 5, writes=i+1,
                           ingress_ms=10*i, inputs_observed_ms=10*i+1, cycle_finished_ms=10*i+2, received_ms=10*i+3))
    queries = []
    for kind, start, end, status, count in (
        ("planning", 4, 6, "confirmation_required", 0), ("approval", 14, 16, "published", 1),
        ("direct", 16, 18, "published", 2), ("timeout", 18, 25, "clarify", 2), ("withdrawn", 34, 36, "no_match", 3)
    ):
        step = dict(name="tool", tool="query_latest_plan", step_id="step", batch_id="b1" if count < 3 else None)
        if kind == "approval":
            step["tool_call_id"] = "call"
        trace = dict(query_trace_id=kind, steps=[] if kind in ("planning", "timeout") else [step])
        queries.append(dict(kind=kind, start=start, end=end, reads=count, status=status, trace=trace))
    queries[3].update(stub_entered_ms=19, release_ms=26)
    reads = [dict(road="x", at=t, batch=batch, count=count) for t, batch, count in
             [(15, "b1", 1), (17, "b1", 1), (35, "b3", 0)]]
    return dict(cycles=cycles, cross_id="x", mode="enabled", queries=queries, reads=reads, agent_stopped_ms=39)


class ChainProofTests(TestCase):
    def test_detect_bad_join_early_reads_missing_fault_and_stale_result(self):
        baseline = example()
        verify(baseline)
        for key, index, patch in (
            ("reads", 0, {"batch": "b0"}), ("queries", 0, {"reads": 1}),
            ("cycles", 1, {"decision_trace_id": "d0"}), ("queries", 3, {"stub_entered_ms": 22}),
            ("queries", 3, {"release_ms": 21}), ("queries", 3, {"end": 22}),
            ("cycles", 3, {"sent": 5}), ("cycles", 3, {"withdrawn_batch": None}),
            ("reads", 2, {"count": 1}), ("cycles", 4, {"ingress_ms": 38}),
        ):
            with self.subTest(key=key, index=index, patch=patch):
                case = deepcopy(baseline)
                case[key][index].update(patch)
                with self.assertRaises(AssertionError):
                    verify(case)
