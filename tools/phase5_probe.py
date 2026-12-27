"""离线隔离探针。固定合成时钟走正式决策与回环广播，不连接生产、Nacos 或模型。

原版校准曾超过 1 秒。每 2.5 秒驱动一次（业务时钟步长 50 秒），要求下一次驱动前完成。输入等待
上限 3 秒，广播接收上限 6 秒。任意超期、混批、漏帧、重复帧、顺序/类型
改变、无许可发送或凭据与批次不符都判异常。统计仅适用于本夹具。
"""
from contextlib import closing, contextmanager
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
from select import select
from threading import active_count
import time
from unittest.mock import Mock, patch

from app import paths
from app.config import RuntimeSettings
from datahub.classifier import DataKind
from lib.platform_timetable import compile_timetable
from runtime.application import create_application
from test.fixtures.v2_acceptance import broadcast_results, send_tcp_inputs, source_payloads, tcp_channel
from test.fixtures.v2_baseline_controller import FIXED_TIME, isolated_runtime, replay_config

ROAD = "1700452"
COUNT = 10
PACE = 2.5


def fingerprint(data):
    return sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


class TimedLock:
    """只包裹测试仓原有互斥锁，记录 acquire 等待，退出临界区后附加测量结果。"""

    def __init__(self, original):
        self.original = original
        self.wait_ms = []

    def __enter__(self):
        start = time.perf_counter_ns()
        self.original.acquire()
        self.elapsed = (time.perf_counter_ns() - start) / 1e6

    def __exit__(self, *exc):
        elapsed = self.elapsed
        self.original.release()
        self.wait_ms.append(elapsed)


def _timetable(root):
    states = replay_config("road_info")
    programs = {}
    states[ROAD] = {}
    for number, green in (("1", 42), ("2", 50)):
        states[ROAD][number] = {
            "phase": ["LR", "U"] + [0] * 8,
            "min_pass_time": [20, 20] + [0] * 8,
            "max_pass_time": [90, 90] + [0] * 8, "phase_weight": [0] * 10,
        }
        programs[number] = [
            dict(seqNo=1, stageNo="3", stageTime=green),
            dict(seqNo=2, stageNo="5", stageTime=35),
        ]
    (root / "road_info.json").write_text(json.dumps(states))
    table = root / "fixture.json"
    slots = {"00:00": "1_31", "08:31": "2_31"}
    table.write_text(json.dumps(compile_timetable({ROAD: programs}, {ROAD: {"1": slots}})))
    return table


@contextmanager
def isolated_core(*, core_only=True, keep_registered=False):
    """实际应用单仓，手动驱动一个周期和一个广播，禁用所有后台任务。"""
    with isolated_runtime(keep_registered=keep_registered) as root, patch.object(paths, "CONTROLLER_TIMETABLE_PATH", _timetable(root)):
        app = create_application(logger=Mock(), settings=RuntimeSettings(
            core_only=core_only, llm_enabled=False, model_provider="disabled",
            runtime_data_dir=root / "history", runtime_output_dir=root / "output",
            prediction_data_dir=root / "prediction", control_snapshot_dir=root / "snapshot",
            enable_config_sync=False, enable_prediction_scheduler=False, enable_experience_pool_scheduler=False,
        ))
        app.decision_pipeline.worker_count = 1
        warehouse = app.decision_pipeline.result_warehouse
        warehouse._lock = TimedLock(warehouse._lock)
        app.http_server.port = 0
        app.http_server.start()
        try:
            sender = app.tcp_server.result_sender
            with (tcp_channel(app) as client,
                  patch.object(warehouse, "replace", wraps=warehouse.replace) as writes,
                  patch.object(sender, "send_batch", wraps=sender.send_batch) as broadcasts):
                app.probe_cycles = app.probe_rejections = 0
                app.probe_counts = writes, broadcasts
                yield app, client
                # 包含两次驱动之间及最后一批后的只读请求。拒发专项另核对三次故意失败的尝试。
                assert writes.call_count == app.probe_cycles + getattr(app, 'probe_direct_commits', 0)
                assert broadcasts.call_count == app.probe_cycles + app.probe_rejections + getattr(app, "probe_repeats", 0)
        finally:
            app.stop()


def _stamp():
    return round(time.monotonic_ns() / 1e6, 4)


def round_trip(app, client, index):
    now = FIXED_TIME + index * 50
    time.time.return_value = now
    query = app.http_server.query_service
    warehouse = app.decision_pipeline.result_warehouse
    app.logger.reset_mock()
    before = len(warehouse._lock.wait_ms)
    flow, queue, radar = (x[2] for x in source_payloads(now))
    flow.update(jtll_ddbh="110149", ycsb_xsfx="1B", ycsb_cdbh="1")
    radar["speed"] += index
    start = _stamp()
    send_tcp_inputs(app, client, [flow, queue])
    tcp_at = _stamp()
    with closing(HTTPConnection(*app.http_server.address, timeout=3)) as conn:
        conn.request("POST", "/", json.dumps(radar), {"Content-Type": "application/json"})
        response = conn.getresponse()
        assert response.status == 200 and response.read()
    http_at = _stamp()
    assert query.get_runtime_data(DataKind.FLOW, 1)[0]["ts"] == flow["ts"]
    assert query.get_runtime_data(DataKind.RADAR, 1)[0]["speed"] == radar["speed"]
    cycle = _stamp()
    results = app.decision_pipeline.run_once()
    published = _stamp()
    frames, batch_id = query.result_snapshot()
    assert batch_id and frames == results and frames
    permits = warehouse.flow_permission(ROAD, batch_id)
    logic, = (f["additional"]["tlLogic"] for f in frames if str(f["additional"]["tlLogic"]["id"]) == ROAD)
    assert permits and permits["valid_until"] > now, permits
    sender = app.tcp_server.result_sender
    with patch.object(sender.writer, "write_send_result", wraps=sender.writer.write_send_result) as writer:
        broadcast = _stamp()
        raw, received = broadcast_results(app, client, len(frames))
        sent = _stamp()
        assert len(writer.call_args_list) == len(frames)
        assert all(c.args[0]["AITC_DECISION_BATCH_ID"] == batch_id for c in writer.call_args_list)
    app.probe_cycles += 1
    writes, broadcasts = app.probe_counts
    assert writes.call_count == app.probe_cycles
    assert writes.call_args.kwargs["batch_id"] == batch_id
    assert broadcasts.call_count == app.probe_cycles + app.probe_rejections
    permissions = writes.call_args.kwargs["flow_permissions"]
    assert permissions[ROAD] == permits
    assert received == frames and not select([client], [], [], 0)[0]
    assert raw == [(json.dumps(f) + "\n").encode() for f in frames]
    traces = [json.loads(c.args[1]) for c in app.logger.info.call_args_list
              if c.args[0] == "%s" and '"aitc.decision"' in c.args[1]]
    target, = (r for r in traces if r["intersection_id"] == ROAD)
    assert target["batch_id"] == batch_id and target["status"] == "published"
    assert target["flow_dispatch"] == permits and target["safety_report"]
    return dict(
        index=index, input_time=now, batch_id=batch_id, decision_trace_id=target["trace_id"],
        program=str(logic["programID"]), greens=[p["duration"] for p in logic["phase"]],
        writes=writes.call_count, broadcasts=broadcasts.call_count, sent=writer.call_count,
        warehouse_sha256=fingerprint(frames), permissions_sha256=fingerprint(permissions),
        count=len(frames), frames_sha256=sha256(b"".join(raw)).hexdigest(),
        safety_sha256=fingerprint([(t["intersection_id"], t["status"], t["safety_report"],
                                    t["fallback_reason"]) for t in traces]),
        permit_sha256=fingerprint(permits), permission=permits["mode"], valid_until=permits["valid_until"],
        tcp_ms=tcp_at-start, http_ms=http_at-tcp_at, cycle_ms=published-cycle, broadcast_ms=sent-broadcast,
        lock_wait_ms=warehouse._lock.wait_ms[before:],
        at_ms=dict(start=start, tcp=tcp_at, http=http_at, cycle=cycle, published=published,
                   broadcast=broadcast, received=sent),
    )


def run(app, client):
    rows = []
    start = time.monotonic()
    for i in range(COUNT):
        target = start + PACE * i
        time.sleep(max(0, target - time.monotonic()))
        row = round_trip(app, client, i)
        row["late"] = time.monotonic() >= target + PACE
        rows.append(row)
    assert len({r["batch_id"] for r in rows}) == len(rows)
    assert len({r["program"] for r in rows}) == 2
    return rows


def main():
    initial = active_count()
    with isolated_core() as (app, client):
        rows = run(app, client)
    print(json.dumps(dict(pid=os.getpid(), threads_before=initial, threads_after=active_count(), rows=rows)))
    assert not any(r["late"] for r in rows)


if __name__ == "__main__":
    main()
