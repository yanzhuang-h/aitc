"""演练临时 Core 进程的观测点，不进入交付物。门控在原方法外，不持有业务锁。"""
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import random
import time
import traceback
from unittest.mock import Mock


def stamp():
    return round(time.monotonic_ns() / 1e6, 3)


def save(path, value):
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(value, allow_nan=False))
    temp.replace(path)


def wait(path, stop=None, timeout=30):
    deadline = time.monotonic() + timeout
    while not path.exists():
        if stop and stop.is_set():
            return None
        failure = path.parent / "failed"
        if failure.exists():
            raise AssertionError(json.loads(failure.read_text()))
        if time.monotonic() > deadline:
            raise TimeoutError(path.name)
        time.sleep(0.01)
    return json.loads(path.read_text())


class DecisionLog(logging.Handler):
    def __init__(self, road):
        super().__init__()
        self.road, self.rows = road, []

    def emit(self, record):
        if getattr(record, "aitc_decision_trace", False):
            row = json.loads(record.getMessage())
            if row.get("event") == "aitc.decision" and row["intersection_id"] == self.road:
                self.rows.append(row)


class FlowLog(DecisionLog):
    def emit(self, record):
        if record.msg == "flow_control %s":
            row = json.loads(record.args[0])
            if row["cross_id"] == self.road:
                self.rows.append(row)


def _gate(root, step, stop, observe):
    index = 0

    def wrapped():
        nonlocal index
        try:
            data = wait(root / f"{step}{index}", stop, timeout=100)
            if data is not None:
                observe(index, data)
                index += 1
        except Exception as error:
            if not (root / "failed").exists():
                save(root / "failed", dict(step=step, index=index, error=type(error).__name__,
                                           line=traceback.extract_tb(error.__traceback__)[-1].lineno))
            raise
    return wrapped


def instrument(factory):
    def create(*args, **kwargs):
        app = factory(*args, **kwargs)
        root = Path(os.environ["AITC_DRILL_STEP_ROOT"])
        road = os.environ["AITC_PLAN_BRIDGE_ROAD"]
        pipeline, tcp, query = app.decision_pipeline, app.tcp_server, app.http_server.query_service
        warehouse, writer = pipeline.result_warehouse, tcp.result_sender.writer
        assert warehouse is tcp.result_warehouse
        pipeline.worker_count = 1
        log = DecisionLog(road)
        app.logger.addHandler(log)
        flow_log = None
        if (root / "observe-flow").is_file():
            from datahub.classifier import DataKind
            flow_log = FlowLog(road)
            logger = logging.getLogger("FlowControl")
            logger.setLevel(logging.INFO)
            logger.addHandler(flow_log)
        cycle, broadcast, snapshot = pipeline.run_once, tcp.broadcast_once, query.result_snapshot
        warehouse.replace = Mock(wraps=warehouse.replace)
        withdraw = warehouse.withdraw_unobserved
        revocations = []

        def observe_withdrawal(observations, now):
            previous = log.rows[-1]["batch_id"] if log.rows else None
            before = warehouse.flow_permission(road, previous)
            withdraw(observations, now)
            after = warehouse.flow_permission(road, previous)
            revocations.append(previous if before and not after else None)

        warehouse.withdraw_unobserved = observe_withdrawal
        tcp.result_sender.send_batch = Mock(wraps=tcp.result_sender.send_batch)
        writer.write_send_result = Mock(wraps=writer.write_send_result)

        def read(cross_id=None):
            if flow_log:
                # 调用前记尝试，异常或全仓调用不能被成功记录数掩盖。
                with (root / "read-attempts").open("a") as stream:
                    stream.write(json.dumps(dict(at=stamp(), scoped=cross_id == road)) + "\n")
            frames, batch_id = snapshot(cross_id)
            if cross_id is not None:
                proof = {}
                if flow_log:
                    frame, = frames
                    logic = frame["additional"]["tlLogic"]
                    assert logic["id"] == cross_id == road
                    proof = dict(program=str(logic["programID"]), greens=[p["duration"] for p in logic["phase"]])
                with (root / "reads").open("a") as stream:
                    stream.write(json.dumps(dict(at=stamp(), road=cross_id, batch=batch_id, count=len(frames), **proof)) + "\n")
            return frames, batch_id

        def compute(i, now):
            # 只在子进程推进合成业务秒。门控、网络超时与时间线用真实单调时钟。
            time.time = lambda: now
            save(root / f"ready{i}", os.getpid())
            inputs = (("flow", "ts", now * 1000), ("queue", "start_time", now * 1000), ("radar", "speed", 32 + i))
            deadline = time.monotonic() + 6
            if flow_log:
                # 同一 TCP 包末尾放 QUEUE。确认本批 FLOW 和 EXTEND 都进了目标口的真实缓存。
                inputs = inputs[1:]
            for kind, key, expected in inputs:
                while True:
                    records = query.get_runtime_data(kind, 1)
                    if records and records[0][key] == expected:
                        break
                    if time.monotonic() >= deadline:
                        raise TimeoutError(kind)
                    time.sleep(0.01)
            if flow_log:
                assert len(app.datahub.query(road, kind=DataKind.FLOW).events) == 2 + i
                assert len(app.datahub.query(road, kind=DataKind.EXTEND).events) == 95
            received = stamp()
            random.seed(37 + i)
            results = cycle()
            finished = stamp()
            frames, batch = warehouse.snapshot_with_batch()
            assert results == frames and frames and batch
            assert warehouse.replace.call_count == len(revocations) == i + 1
            assert warehouse.replace.call_args.kwargs["batch_id"] == batch
            assert len(log.rows) == i + 1
            target = log.rows[-1]
            assert target["trace_id"] and target["batch_id"] == batch and not target["model_calls"]
            permit = warehouse.flow_permission(road, batch)
            dispatch = target["flow_dispatch"]
            matches = [f["additional"]["tlLogic"] for f in frames if str(f["additional"]["tlLogic"]["id"]) == road]
            plan = dict(program=None, greens=None)
            if matches:
                logic, = matches
                assert target["status"] == "published" and target["safety_report"]
                assert permit == dispatch and permit["valid_until"] > now
                plan = dict(program=str(logic["programID"]), greens=[p["duration"] for p in logic["phase"]])
            else:
                assert target["status"] == "withheld" and not permit
            if flow_log:
                assert len(flow_log.rows) == i + 1 and len(matches) == 1
                report = flow_log.rows[-1]
                assert report["batch_id"] == batch and report["cross_id"] == road
                assert not target["errors"] and target["formatted_plan"] == logic
                assert target["final_legacy"][:2] == plan["greens"] == permit["checked_greens"]
                assert report["adapted_phase_vector"][:2] == plan["greens"]
                assert report["timing_source"] == "fine_turn", (dispatch["mode"], report.get("reference_reason"))
                fine = report["fine_turn"]
                assert fine["experience_revision"] and fine["experience_lane_masks_sha256"] and fine["source_signature"]
                assert fine["missing_approaches"] == permit["missing_approaches"]
                assert str(report["state"]) == plan["program"] == permit["program"]
                stages = list(map(str, permit["platform_schedule"]["stage_numbers"]))
                assert stages == list(map(str, fine["stage_numbers"]))
                if dispatch["mode"] == "phase_service":
                    assert dispatch["baseline_greens"] == fine["phase_reference"]
                plan["traffic"] = dict(
                    road=report["cross_id"], batch=report["batch_id"], stages=stages,
                    phases=permit["phases"], accepted=target["flow_evidence"]["primary"]["accepted"],
                    missing=fine["missing_approaches"], movement_flows=fine["movement_flows"],
                    base={d: fine["direction_base"][d] for d in "LRU"}, targets=fine["matched_targets"],
                    reference=fine["phase_reference"], candidate=fine["phase_candidate"],
                )
            digest = sha256(b"".join((json.dumps(f) + "\n").encode() for f in frames)).hexdigest()
            save(root / f"published{i}", dict(
                index=i, input_time=now, inputs_observed_ms=received, cycle_finished_ms=finished,
                batch_id=batch, decision_trace_id=target["trace_id"], status=target["status"],
                mode=dispatch["mode"], reason=dispatch.get("reason"), frames=len(frames),
                withdrawn_batch=revocations[-1], writes=warehouse.replace.call_count, sha256=digest, **plan,
            ))

        def send(i, row):
            writer.write_send_result.reset_mock()
            broadcast()
            calls = writer.write_send_result.call_args_list
            assert len(calls) == row["frames"] and tcp.result_sender.send_batch.call_count == i + 1
            assert all(c.args[0]["AITC_DECISION_BATCH_ID"] == row["batch_id"] for c in calls)
            broadcast_id, = {c.args[0]["AITC_BROADCAST_ID"] for c in calls}
            assert broadcast_id
            save(root / f"sent{i}", dict(sent=len(calls), broadcast_id=broadcast_id, broadcast_finished_ms=stamp()))

        query.result_snapshot = read
        pipeline.run_once = _gate(root, "clock", app._stop_event, compute)
        tcp.broadcast_once = _gate(root, "published", tcp._stop_event, send)
        return app
    return create
