"""同一进程完成增口、撤权、迟到、恢复和故障注入，附无增口的同条件逐口对照。"""

from contextlib import nullcontext
from datetime import datetime
import json
import os
import random
from select import select
import socket
import time
from unittest import TestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo

import Lambdas
from datahub.classifier import classify_data
from lib.road_groups import TONGZHOU
from test.test_dynamic_admission import dynamic_core, frame, save_cross, NEW, BAD, CONFLICT, DETECTOR
from test.test_road_migration import _id, _unique, _same
from tools.phase5_probe import ROAD, round_trip


def _assert_rejected(app, packet, batch):
    sender = app.tcp_server.result_sender
    local, peer = socket.socketpair()
    with local, peer, patch.object(sender.writer, "write_send_result") as write:
        assert sender.send_batch([local], [packet], batch_id=batch) == []
        assert not select([peer], [], [], 0)[0]
        write.assert_not_called()
    app.probe_rejections += 1


def _single_fault(pipeline, step):
    method = "_process_single_intersection" if step == "thread_failure" else "dqn_select"
    call = getattr(pipeline, method)

    def injected(first, *args, **kwargs):
        road = first if isinstance(first, str) else first.cross_id
        if road == NEW:
            raise RuntimeError("synthetic_platform_failure")
        return call(first, *args, **kwargs)

    return patch.object(pipeline, method, injected)


def _collect(app, row, expected):
    records = [json.loads(c.args[1]) for c in app.logger.info.call_args_list
               if c.args[0] == "%s" and '"aitc.decision"' in c.args[1]]
    _unique((r["intersection_id"] for r in records), expected)
    assert all(t["batch_id"] == row["batch_id"] for t in records)
    frames, batch = app.decision_pipeline.result_warehouse.snapshot_with_batch()
    assert batch == row["batch_id"] and len(frames) == row["count"] == row["sent"]
    _unique(map(_id, frames), [t["intersection_id"] for t in records if t["status"] == "published"])
    published = {_id(value): value for value in frames}
    fields = ("traffic_snapshot", "candidate_legacy", "final_legacy", "flow_dispatch",
              "fallback_reason", "safety_report", "status", "errors")
    return {t["intersection_id"]: {**{k: t.get(k) for k in fields},
                                    "frame": published.get(t["intersection_id"])} for t in records}


def _run(dynamic, *, dedicated=False):
    originals = set(Lambdas.intersection_list)
    assert len(originals) == 267
    summary, business = [], []
    # 4 个线程抽取展示分的先后不固定。固定这一项合成输入，仍消费原有随机流，
    # 不干预 0–9 等控制抽样。单工作线程跨版本基准仍用真实展示分。
    draw = random.randint

    def fixed_display(low, high):
        value = draw(low, high)
        return 95 if (low, high) == (85, 100) else value

    with (dynamic_core(missing_cross=dedicated) as (app, client, manager, proofs, cross),
          patch.object(random, "randint", fixed_display)):
        app.decision_pipeline.worker_count = 4
        hub = app.datahub
        if dedicated:
            manager.publish(1, dedicated_source=True)
        controls = TONGZHOU | {NEW, BAD, CONFLICT}
        for index, step in enumerate(("discovery", "admit", "withdraw", "restore",
                                      "worker_failure", "thread_failure", "recover")):
            start = time.perf_counter()
            if dynamic and step == "admit":
                if dedicated:
                    assert "补齐" in manager.active.issues[NEW]
                    save_cross(app, NEW, cross)
                    assert NEW not in manager.active.registry.active_ids
                else:
                    manager.publish(1, controls, fingerprints=proofs)
            if dynamic and step == "withdraw":
                old_frame, old_batch = frame(app, NEW), summary[-1]["batch_id"]
                late = {"jtll_ddbh": DETECTOR, "ycsb_cdbh": 1, "ts": int(time.time() * 1000), "ycsb_xsfx": "1B"}
                old_binding = hub.detector_at_receipt(late)
                if dedicated:
                    manager.publish(2, dedicated_source=True, revoked={NEW})
                else:
                    manager.publish(2, TONGZHOU, fingerprints={})
                assert not frame(app, NEW) and frame(app, ROAD)
                _assert_rejected(app, old_frame, old_batch)
            if dynamic and step == "restore":
                # 下线间隙同号设备仍有上报，下一次接入不能将其归为新授权的输入。
                app.tcp_server.ingestor.ingest_tcp_item(late)
                if dedicated:
                    manager.publish(3, dedicated_source=True)
                else:
                    manager.publish(3, controls, fingerprints=proofs)
                _assert_rejected(app, old_frame, old_batch)
            fault = dynamic and step in ("worker_failure", "thread_failure")
            enabled = dynamic and step not in ("discovery", "withdraw")
            injected = _single_fault(app.decision_pipeline, step) if fault else nullcontext()
            with injected:
                row = round_trip(app, client, index)
            measured = (time.perf_counter() - start) * 1000
            records = _collect(app, row, originals | ({NEW} if enabled else set()))
            if dynamic and step == "restore":
                hub.ingest_classified(classify_data(late), binding=old_binding)
                _assert_rejected(app, old_frame, old_batch)
            assert all(not records[r]["errors"] for r in originals)
            assert NEW not in Lambdas.intersection_list
            assert not frame(app, CONFLICT) and not frame(app, BAD)
            if enabled:
                assert BAD in manager.active.issues and CONFLICT in manager.active.issues
                assert manager.active.registry.active_platform_ids == TONGZHOU | {NEW}
            target = records.pop(NEW, {})
            if fault:
                assert target["errors"] and target["flow_dispatch"]["reason"] == "platform_worker_failed"
                assert target["status"] == "withheld" and not target["frame"]
            elif enabled:
                assert target["status"] == "published" and target["flow_dispatch"]["mode"] == "reference"
                assert target["frame"]["traffic_vector"] == [{"id": int(DETECTOR), "flow": 0}]
                logic = target["frame"]["additional"]["tlLogic"]
                assert str(logic["programID"]) == ("4" if step == "admit" else "6")
                assert [p["duration"] for p in logic["phase"]] == [48 if step == "admit" else 39, 35]
            else:
                assert not target
            business.append(records)
            deadline_ms = app.decision_interval * 1000
            summary.append(dict(
                step=step, batch_id=row["batch_id"], pid=os.getpid(), synthetic=True, workers=app.decision_pipeline.worker_count,
                business_time=datetime.fromtimestamp(row["input_time"], ZoneInfo("Asia/Shanghai")).isoformat(),
                platform_count=len(TONGZHOU) + int(enabled), registered=len(originals) + int(enabled),
                actual_receipts=row["sent"], target_status=target.get("status", "not_scheduled"),
                target_program=(target.get("flow_dispatch") or {}).get("program"),
                target_receipts=int(bool(target.get("frame"))), tcp_receipt_sha=row["frames_sha256"],
                cycle_ms=round(row["cycle_ms"], 2), broadcast_ms=round(row["broadcast_ms"], 2),
                elapsed_ms=round(measured, 2), cycle_budget_ms=deadline_ms, late=row["cycle_ms"] >= deadline_ms,
                scope_revision=manager.active.registry.revision if manager.active else None,
                platform_adoption="unknown", controller_execution="unknown",
            ))
    return summary, business


def _compare(baseline, before, *, dedicated=False):
    rows, after = _run(True, dedicated=dedicated)
    assert len({r["pid"] for r in rows}) == 1 and len({r["batch_id"] for r in rows}) == len(rows)
    for index, (a, b) in enumerate(zip(before, after, strict=True)):
        assert baseline[index]["business_time"] == rows[index]["business_time"]
        assert a.keys() == b.keys()
        _same(a, b, f"cycle.{index}")
        rows[index].update(compared=len(a), changed=[], baseline_batch_id=baseline[index]["batch_id"])
    return rows


def evidence():
    baseline, before = _run(False)
    explicit = _compare(baseline, before)
    dedicated = _compare(baseline, before, dedicated=True)
    assert dedicated[0]["scope_revision"] == dedicated[1]["scope_revision"] == 1
    assert len({r["pid"] for r in baseline + explicit + dedicated}) == 1
    return dict(source="synthetic, loopback only", road=NEW, rows=explicit,
                dedicated_source_rows=dedicated, old_snapshot_refusals_per_run=3,
                dedicated_admit_notifications=0, per_road_manual_edits=0)


class PlatformLifecycleTests(TestCase):
    def test_real_core_same_pid(self):
        result = evidence()
        for key in ("rows", "dedicated_source_rows"):
            with self.subTest(guard=key):
                rows = result[key]
                self.assertEqual([r["target_receipts"] for r in rows], [0, 1, 0, 1, 0, 0, 1])
                self.assertFalse(any(r["late"] for r in rows))
                self.assertEqual({r["workers"] for r in rows}, {4})


if __name__ == "__main__":
    print(json.dumps(evidence(), ensure_ascii=False))
