"""控制隔离验收。单并发 HTTP MCP，绑定一项只读授权，始终只连接私有回环。

性能样本沿用 tools.phase5_probe 的节奏和判据。故障专项不测吞吐，要求 5 秒内
观察到锁外阻塞，2 秒内拒绝额外请求。阻塞期间必须完成下一周期、许可复查、
广播和接收。关闭适配器时仍要推进；失效许可、越界时长和断开的 socket 都
不能产生成功凭据。临时网络故障不应允许读取撤回的结果。
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from http.client import HTTPConnection
import json
import os
from secrets import token_urlsafe
from select import select
import socket
import sys
from threading import active_count, Event
from unittest import TestCase
from unittest.mock import patch

from agents.observation_queries import GENERATED
from agents.ops_backend import ReadScope
from agents.plan_bridge import PlanBackend, PlanBridge
from tools.phase5_probe import ROAD, _stamp, isolated_core, round_trip, run


@contextmanager
def _bridge(app):
    token = token_urlsafe(32)
    grant = ReadScope("probe", "v1", {ROAD: "隔离路口"}, {GENERATED})
    bridge = PlanBridge(app.http_server.query_service, grants={token: grant}, max_clients=1, timeout=30)
    bridge.start()
    try:
        yield bridge.port, token
    finally:
        bridge.stop()


def _read(backend, ref):
    start = _stamp()
    data = backend.invoke_scoped(GENERATED, {"cross_id": ROAD}, expected_scope=ref)["data"]
    return dict(start=start, end=_stamp(), status=data["status"],
                batch_id=data.get("batch_id"), plan=data.get("plan"))


def _matches(row, reply):
    assert reply["status"] == "published" and reply["batch_id"] == row["batch_id"]
    assert reply["plan"] == dict(program=int(row["program"]), greens=row["greens"]), reply["plan"]


@contextmanager
def _stall(app, backend, ref, events):
    # 在真实单口快照返回后卡住消费方，不能持有业务锁或伪造查询结果。
    store = app.decision_pipeline.result_warehouse
    read = store.road_snapshot
    entered, release, finished = Event(), Event(), Event()

    def slow_reader(road):
        snapshot = read(road)
        events["held"] = _stamp()
        entered.set()
        assert release.wait(40)
        finished.set()
        return snapshot

    with patch.object(store, "road_snapshot", slow_reader), ThreadPoolExecutor(1) as pool:
        pending = pool.submit(_read, backend, ref)
        try:
            assert entered.wait(5)
            yield pending
            assert not finished.is_set()
        finally:
            events["release"] = _stamp()
            release.set()
        assert finished.wait(2)


def _monitor_queries(app, client, backend, ref):
    pipeline = app.decision_pipeline
    cycle = pipeline.run_once
    jobs, samples = [], []
    read = pipeline.result_warehouse.road_snapshot

    def capture(road):
        frames, batch = read(road)
        samples.append((road, batch, frames))
        return frames, batch

    def concurrent_query():
        jobs.append(pool.submit(_read, backend, ref))
        return cycle()

    with (ThreadPoolExecutor(1) as pool, patch.object(pipeline, "run_once", concurrent_query),
          patch.object(pipeline.result_warehouse, "road_snapshot", capture)):
        rows = run(app, client)
    for i, (row, job, sample) in enumerate(zip(rows, jobs, samples, strict=True)):
        road, batch, frames = sample
        assert road == ROAD
        result = row["query"] = job.result()
        assert row["at_ms"]["cycle"] <= result["start"] <= row["at_ms"]["published"]
        if not frames:
            # 时段切换会在新批发布前撤下过期参考，核实读仓时确实没有该帧。
            assert result["status"] == "no_match" and result["batch_id"] is None and result["plan"] is None
            assert (i == 0 and batch is None) or (
                i > 0 and rows[i-1]["valid_until"] <= row["input_time"] and batch == rows[i-1]["batch_id"]
            )
        else:
            frame, = frames
            logic = frame["additional"]["tlLogic"]
            assert str(logic["id"]) == ROAD and result["batch_id"] == batch
            assert result["plan"] == dict(program=logic["programID"], greens=[p["duration"] for p in logic["phase"]])
            _matches(row if batch == row["batch_id"] or not i else rows[i-1], result)
    return rows


def _verify_refusal(app, row, *, withdraw):
    warehouse = app.decision_pipeline.result_warehouse
    sender = app.tcp_server.result_sender
    frames, batch = warehouse.snapshot_with_batch()
    frame, = (f for f in frames if str(f["additional"]["tlLogic"]["id"]) == ROAD)
    assert batch == row["batch_id"]
    with patch.object(sender.writer, "write_send_result", wraps=sender.writer.write_send_result) as receipt:
        if withdraw:
            broken, peer = socket.socketpair()
            peer.close()
            with broken:
                assert sender.send_batch([broken], [frame], batch_id=batch) == [broken]
            warehouse.withdraw_unobserved({}, row["input_time"])
            assert warehouse.flow_permission(ROAD, batch) is None
        else:
            frame["additional"]["tlLogic"]["phase"][0]["duration"] = 999
        local, peer = socket.socketpair()
        with local, peer:
            assert sender.send_batch([local], [frame], batch_id=batch) == []
            assert not select([peer], [], [], 0)[0]
        receipt.assert_not_called()
        app.probe_rejections += 2 if withdraw else 1


def _faults(app, client, events):
    first = round_trip(app, client, 1)
    with _bridge(app) as (port, token):
        backend = PlanBackend(port=port, token=token, timeout=15)
        ref = backend.scope().ref
        with _stall(app, backend, ref, events) as pending:
            with closing(HTTPConnection("127.0.0.1", port, timeout=2)) as conn:
                conn.request("POST", "/mcp", "{}", {"Authorization": "Bearer " + token})
                assert conn.getresponse().status == 503
            events["overflow_503"] = _stamp()
            second = round_trip(app, client, 2)
            assert not pending.done()
            assert first["program"] != second["program"]
            _verify_refusal(app, second, withdraw=False)
            events["out_of_range_rejected"] = _stamp()
        _matches(first, pending.result())
        _matches(second, _read(backend, ref))
        events["recovered"] = _stamp()
    try:
        backend.scope()
    except ConnectionError:
        events["disconnected"] = _stamp()
    else:
        raise AssertionError("MCP 关闭后读到缓存授权")
    third = round_trip(app, client, 3)
    _verify_refusal(app, third, withdraw=True)
    events["broken_socket_and_revoked"] = _stamp()
    with _bridge(app) as (port, token):
        replacement = PlanBackend(port=port, token=token)
        revision = replacement.scope().ref
        assert revision != ref and _read(replacement, revision)["status"] == "no_match"
        events["fresh_scope_no_match"] = _stamp()
    return [first, second, third]


def profile(mode, app, client, events):
    if mode == "off":
        return run(app, client)
    if mode == "faults":
        return _faults(app, client, events)
    with _bridge(app) as (port, token):
        if mode == "idle":
            return run(app, client)
        backend = PlanBackend(port=port, token=token, timeout=3)
        ref = backend.scope().ref
        if mode == "queries":
            return _monitor_queries(app, client, backend, ref)
        assert mode == "hung"
        with _stall(app, backend, ref, events) as pending:
            rows = run(app, client)
            assert pending.done() and isinstance(pending.exception(), (ConnectionError, TimeoutError))
        return rows


class ControlIsolationTests(TestCase):
    def test_stalled_worker_saturation_disconnect_revoke_and_recovery(self):
        events = {}
        with isolated_core() as (app, client):
            _, blocked, disconnected = _faults(app, client, events)
        self.assertLess(events["overflow_503"], blocked["at_ms"]["start"])
        self.assertLess(blocked["at_ms"]["received"], events["release"])
        self.assertLess(events["disconnected"], disconnected["at_ms"]["start"])


if __name__ == "__main__":
    initial = active_count()
    mode, events = sys.argv[1], {}
    with isolated_core() as (app, client):
        rows = profile(mode, app, client, events)
    print(json.dumps(dict(pid=os.getpid(), mode=mode, threads_before=initial, threads_after=active_count(),
                          events=events, rows=rows)))
    assert not any(r.get("late") for r in rows)
