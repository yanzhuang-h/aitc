"""七阶段逐口判据。保留每次真实批次和广播 ID，跨版只忽略跨口排列及运行生成的标识。"""
from collections import Counter, defaultdict
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
from select import select
import sys
import time
from unittest import TestCase
from unittest.mock import patch

import Lambdas
from app import paths
import lib.DQN_Select as selectors
from lib.platform_timetable import compile_timetable
from lib.road_groups import TONGZHOU
from test.fixtures.v2_acceptance import broadcast_results, send_tcp_inputs, source_payloads
from test.fixtures.v2_baseline_controller import FIXED_TIME, ROOT
from tools.phase5_probe import ROAD, isolated_core, fingerprint

PAIR = (ROAD, "1700233")  # 旧静态组、旧启动追加组。以下两表只用于合成回送。


def _install():
    path = paths.CONTROLLER_TIMETABLE_PATH
    assert path.name == "fixture.json" and path.parent == paths.ROAD_INFO_PATH.parent
    states = json.loads(paths.ROAD_INFO_PATH.read_bytes())
    states[PAIR[1]] = deepcopy(states[ROAD])
    paths.ROAD_INFO_PATH.write_text(json.dumps(states))
    plans = {r: {str(p): [dict(seqNo=1, stageNo="3", stageTime=g), dict(seqNo=2, stageNo="5", stageTime=35)]
                 for p, g in ((1, 42), (2, 50))} for r in PAIR}
    table = compile_timetable(plans, {r: {"1": {"00:00": "1_31", "08:31": "2_31"}} for r in PAIR})
    for road in PAIR:
        rows = table["roads"][road]
        rows[1]["end"] = "08:33"
        rows.append({**rows[0], "start": "08:34", "end": "24:00"})
    path.write_text(json.dumps(table))


def _unique(actual, expected):
    counts = Counter(actual)
    assert counts and all(type(r) is str and r for r in counts), 'empty or non-text road set'
    required = Counter(expected)
    assert all(n == 1 for n in required.values())
    assert counts == required, (counts - required, required - counts)


def _id(frame):
    return str(frame["additional"]["tlLogic"]["id"])


def _receipt(app, client, batch, frames):
    writer = app.tcp_server.result_sender.writer
    with patch.object(writer, "write_send_result", wraps=writer.write_send_result) as log:
        raw, received = broadcast_results(app, client, len(frames))
    assert received == frames and not select([client], [], [], 0)[0]
    assert raw == [(json.dumps(f) + "\n").encode() for f in frames]
    records = [call.args[0] for call in log.call_args_list]
    assert len(records) == len(received)
    pair, = {(r["AITC_BROADCAST_ID"], r["AITC_CONNECTION_ID"]) for r in records}
    assert all(pair)
    for record, frame in zip(records, received):
        assert record["AITC_DECISION_BATCH_ID"] == batch
        assert {k: record[k] for k in frame} == frame and record["AITC_SOCKET_SENT_AT_MS"]
    return dict(batch=batch, channel=pair, ids=list(map(_id, received)), raw_sha=fingerprint([b.hex() for b in raw]))


def _capture(app, client, index, previous):
    now = FIXED_TIME + index * 50 + 40
    time.time.return_value = now
    pipeline = app.decision_pipeline
    warehouse = pipeline.result_warehouse
    registry = list(pipeline.lambdas.intersection_list)
    assert len(registry) == 267 and len(TONGZHOU) == 99
    app.logger.reset_mock()
    flow, queue, _ = (x[2] for x in source_payloads(now))
    flow.update(jtll_ddbh="110149", ycsb_xsfx="1B", ycsb_cdbh="1")
    send_tcp_inputs(app, client, [flow, queue])
    with (patch.object(pipeline, "dqn_select", wraps=pipeline.dqn_select) as called,
          patch.object(selectors, "DQN_select_online", wraps=selectors.DQN_select_online) as platform,
          patch.object(selectors, "DQN_select_1300271", wraps=selectors.DQN_select_1300271) as bridge):
        result = pipeline.run_once()
    _unique((c.args[0].cross_id for c in called.call_args_list), registry)
    _unique((c.args[0] for c in platform.call_args_list), TONGZHOU)
    assert bridge.call_count == 1
    traces = [json.loads(c.args[1]) for c in app.logger.info.call_args_list
              if c.args[0] == "%s" and '"aitc.decision"' in c.args[1]]
    _unique((r["intersection_id"] for r in traces), registry)
    frames, batch = warehouse.snapshot_with_batch()
    assert frames == result and batch == app.probe_counts[0].call_args.kwargs["batch_id"]
    app.probe_cycles += 1
    issued = [t["intersection_id"] for t in traces if t["status"] == "published"]
    _unique(map(_id, frames), issued)
    published = {_id(f): f for f in frames}
    expected = ("1", "2", "2", None, "1")[index]
    assert "1300271" in published
    assert set(issued) & TONGZHOU == (set(PAIR) if expected else set())
    for r in PAIR:
        if expected:
            assert str(published[r]["additional"]["tlLogic"]["programID"]) == expected
            assert warehouse.flow_permission(r, batch)["valid_until"] > now
        else:
            assert not warehouse.flow_permission(r, batch)
    inputs = defaultdict(list)
    for detector, (owner, direction) in pipeline.lambdas.location_to_intersection_lambda.items():
        inputs[owner].append((str(detector), direction))
    rows = []
    for t in traces:
        r = t["intersection_id"]
        assert not t["errors"] and t["batch_id"] == batch
        if r in TONGZHOU:
            assert (t["flow_dispatch"]["mode"] == "withheld") == (r not in issued)
            if r in issued:
                assert warehouse.flow_permission(r, batch) == t["flow_dispatch"]
        fields = ("traffic_snapshot", "route", "candidate_legacy", "final_legacy", "fallback_reason",
                  "safety_report", "flow_dispatch", "status")
        rows.append(dict(road=r, batch=t["batch_id"], platform=r in TONGZHOU, inputs=sorted(inputs[r]),
                         frame=published.get(r), withdrawn=r in previous and r not in published,
                         **{k: t.get(k) for k in fields}))
    previous.clear()
    previous.update(issued)
    receipts = [_receipt(app, client, batch, frames)]
    if index == 0:
        receipts.append(_receipt(app, client, batch, frames))
        app.probe_repeats = 1
    return dict(index=index, now=now, batch=batch, rows=rows, receipts=receipts, source=fingerprint([flow, queue]))


def evidence():
    if (ROOT / ".env").exists():
        raise RuntimeError("只在干净的隔离导出中运行")
    with patch.object(Lambdas, "platform_added_roads", ()), isolated_core() as (app, client):
        _install()
        for suffix in ("PILOT_MODE", "PILOT_ROADS", "SHADOW_ENABLED", "SHADOW_ROADS"):
            os.environ.pop("AITC_FLOW_ALLOCATOR_" + suffix, None)
        previous = set()
        return [_capture(app, client, i, previous) for i in range(5)]


def _align(run, registry):
    batches = set()
    channels = set()
    for step, item in enumerate(run):
        batch, rows = item["batch"], item["rows"]
        assert type(batch) is str and batch and batch not in batches
        assert type(item["index"]) is int and item["index"] == step
        batches.add(batch)
        _unique((r["road"] for r in rows), registry)
        published = [r["road"] for r in rows if r["frame"] is not None]
        assert item["receipts"]
        for send in item["receipts"]:
            channel = tuple(send["channel"])
            assert len(channel) == 2 and all(channel) and channel not in channels and send["batch"] == batch
            channels.add(channel)
            _unique(send["ids"], published)
        assert all(r["batch"] == batch and (r["frame"] is None or _id(r["frame"]) == r["road"]) for r in rows)
        yield (item["now"], item["source"], len(item["receipts"])), {
            r["road"]: {k: v for k, v in r.items() if k != "batch"} for r in rows}


def _same(a, b, path):
    """Python 的普通相等会将 True、1 和 1.0 混为一谈。只报告首个差异位置。"""
    assert type(a) is type(b), f"{path}: {type(a).__name__} != {type(b).__name__}"
    if isinstance(a, dict):
        assert a.keys() == b.keys(), f"{path}: fields differ"
        for key in sorted(a):
            _same(a[key], b[key], f"{path}.{key}")
    elif isinstance(a, (tuple, list)):
        assert len(a) == len(b), f"{path}: length differs"
        for i, (x, y) in enumerate(zip(a, b)):
            _same(x, y, f"{path}[{i}]")
    else:
        assert a == b, f"{path}: different value"


def verify_fixture(run):
    """仅用于固定的 d6881b6 隔离输入，不能用被测版本自己减少预期路口。"""
    assert len(run) == 5, "expected five migration batches"
    for index, batch in enumerate(run):
        ids = sorted(row["road"] for row in batch["rows"])
        assert hashlib.sha256(",".join(ids).encode()).hexdigest() == (
            "f25495e3ea06128db9170171d371dcc96cc67839f6ebcbce3615e99ef3fb85be"
        ), f"batch[{index}].registry"
        _same(batch["now"], 1790728240 + index * 50, f"batch[{index}].time")
        assert len(batch["receipts"]) == (2 if index == 0 else 1), f"batch[{index}].broadcast"
        assert all(len(send["ids"]) == (168 if index == 3 else 170) for send in batch["receipts"])


def compare(before, after):
    assert before and len(before) == len(after), "unexpected batch count"
    registry = [r["road"] for r in before[0]["rows"]]
    for i, ((key, a), (other, b)) in enumerate(zip(_align(before, registry), _align(after, registry))):
        _same(key, other, f"batch[{i}].input")
        for r in a:
            _same(a[r], b[r], f"batch[{i}].road[{r}]")


class MigrationTests(TestCase):
    def test_two_groups_and_receipt_order(self):
        run = evidence()
        self.assertEqual(len(run), 5)
        verify_fixture(run)
        other = deepcopy(run)
        for item in other:
            item["rows"].reverse()
            for receipt in item["receipts"]:
                receipt["ids"].reverse()
        compare(run, other)

    def test_same_frame_different_permission_or_type(self):
        frame = {"additional": {"tlLogic": {"id": ROAD, "phase": [0, 30]}}}
        row = dict(batch="a", road=ROAD, frame=frame, flow_dispatch={"allowed": True, "expiry": 1})
        sent = dict(batch="a", channel=["b", "c"], ids=[ROAD])
        run = [dict(index=0, now=1, batch="a", source="test", rows=[row], receipts=[sent])]
        for key, value in (("allowed", False), ("allowed", 1), ("expiry", 1.0)):
            other = deepcopy(run)
            other[0]["rows"][0]["flow_dispatch"][key] = value
            with self.subTest(guard="permission"), self.assertRaisesRegex(AssertionError, "flow_dispatch." + key):
                compare(run, other)
        with self.assertRaises(AssertionError):
            verify_fixture(run)
        with self.assertRaises(AssertionError):
            compare([], [])

    def test_corruption(self):
        rows = [dict(road=r, batch="b", frame={"additional": {"tlLogic": {"id": r, "phase": [0, i, 30]}}})
                for i, r in enumerate(PAIR, 1)]
        run = [dict(index=0, now=1, batch="b", source="test", rows=rows,
                    receipts=[dict(batch="b", channel=("broadcast", "client"), ids=list(PAIR))])]
        for change in ("repeat", "missing", "extra", "batch", "swap", "zero", "phase", "receipt"):
            with self.subTest(change), self.assertRaises(AssertionError):
                other = deepcopy(run)
                copy = other[0]["rows"]
                first, second = (r["frame"]["additional"]["tlLogic"]["phase"] for r in copy)
                if change == "repeat":
                    copy[1] = copy[0]
                elif change == "missing":
                    copy.pop()
                elif change == "extra":
                    copy.append(dict(copy[0], road="unexpected"))
                elif change == "batch":
                    copy[0]["batch"] = "old"
                elif change == "swap":
                    first[1], second[1] = second[1], first[1]
                elif change == "zero":
                    first.pop(0)
                elif change == "phase":
                    first.reverse()
                else:
                    other[0]["receipts"][0]["ids"] = [ROAD, ROAD]
                compare(run, other)


if __name__ == "__main__":
    report = json.loads(json.dumps(evidence()))
    verify_fixture(report)
    if len(sys.argv) == 2:
        compare(json.loads(Path(sys.argv[1]).read_bytes()), report)
    print(json.dumps(report, sort_keys=True))
