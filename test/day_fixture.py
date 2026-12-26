"""使用仓库登记配置和单路口合成观测，生成可直接交给回放命令的日包。"""

from contextlib import ExitStack
from datetime import date, datetime, time
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from app import config_store
from infra.logging import plan_fingerprint
from test.test_daily_export import prepare
from test.test_daily_sources import _event, _snapshot, _write
from tools import daily_export, daily_sources as sources


ROAD = "1700125"
STAGES = ["3", "4", "1"]
GREENS = [45, 25, 50]
INTERVAL = 50


def _materials(shared):
    root = daily_export.ROOT
    names = [*config_store.REQUIRED, "lib/offline_experience.json", "lib/plan_id_overrides.json"]
    names.extend(str(path.relative_to(root)) for path in sorted((root / config_store.SCHEDULE).glob("*.json")))
    files = {name: json.loads((root / name).read_bytes()) for name in names}
    # 仓库不含运行时从控制机同步的时段表，按本路口方案 2 合成全天记录。
    slot = dict(start="00:00", end="24:00", program="2", stage_numbers=STAGES,
                phase_times=GREENS, schedule_id="1")
    files[config_store.CONTROLLER] = dict(roads={ROAD: [slot]}, issues={}, stage_chains={ROAD: {"2": STAGES}})
    cid = _snapshot(shared, sources.CONFIG, files)

    table = json.loads((root / "lib" / sources.TABLE).read_bytes())
    version = "experience_versions/experience_fixture.json"
    canonical = json.dumps(table, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    active = dict(release_id="fixture", version_path=version, runtime_path=sources.TABLE,
                  active_sha256=hashlib.sha256(canonical.encode()).hexdigest())
    eid = _snapshot(shared, sources.EXPERIENCE, {sources.TABLE: table, sources.MANIFEST: active, version: table})
    _write(shared / "experience_pool/online_experience_rolling.json", table)

    path = shared / "server_logs/boot-1/run.json"
    run = json.loads(path.read_bytes())
    run.update(config_id=cid, experience_id=eid, flags={"AITC_DECISION_INTERVAL_SECONDS": str(INTERVAL),
                                                        "AITC_ENABLE_PREDICTION_SCHEDULER": "1"})
    run["release"]["version"] = "fixture"
    _write(path, run)
    event = dict(at_ns=run["started_ns"], id=cid, previous=None, deleted=[])
    events = shared / sources.CONFIG / "events.jsonl"
    _write(events, event)
    _write(events.with_name("active.json"), dict(event, events_end=events.stat().st_size))
    _write(shared / sources.EXPERIENCE / "events.jsonl",
           dict(at_ns=run["started_ns"], id=eid, boot_id=run["boot_id"]))
    return run, files["lib/cross_info.json"][ROAD]


def _line(stream, value, prefix=""):
    stream.write(prefix + json.dumps(value) + "\n")


def _inputs(streams, midnight, cross):
    # 每条登记车道每 50 秒一辆。首车道的四条同秒输入保留相机登记顺序。
    lanes = sorted(((int(number), camera, movement)
                    for camera, direction in cross["jtll_ddbh"].items()
                    for number, movement in cross["LaneNo"][direction].items()), key=lambda entry: entry[0])
    for tick in range(midnight, midnight + 86400, INTERVAL):
        for lane, camera, movement in lanes:
            stamp = tick + (lane - 1) * 5
            _line(streams["flow"], dict(AITC_SYS_TS=stamp, ts=stamp * 1000, jtll_ddbh=camera,
                                        ycsb_cdbh=lane, ycsb_xsfx=movement))
    for offset in range(0, 86400, 5):
        elapsed = offset % sum(GREENS)
        for stage, length in zip(STAGES, GREENS):
            if elapsed < length:
                stamp = midnight + offset
                _line(streams["extend"], dict(AITC_SYS_TS=stamp, time=stamp * 1000, CrossId=ROAD,
                                              interId=ROAD, stagePlanNo="2", curStageNo=stage,
                                              curStageRemainLen=length - elapsed))
                break
            elapsed -= length


def _batches(streams, midnight, logs, day, run, switch):
    flow = {ROAD: {"avg_dur1": [36, 36, 12, 12], "avg_dur2": [9, 9, 3, 3]}}
    queue = {ROAD: {direction: [0] * 7 for direction in "LRUD"}}
    for kind, value in (("flow_predictions", flow), ("queue_predictions", queue)):
        _write(logs / kind / f"{kind}_{day}.json",
               {f"{day}-{i // 6:02d}:{i % 6 * 10:02d}": value for i in range(144)})
    plan = dict(id=ROAD, type="NoType", programID=2, phase=[{"duration": g} for g in GREENS])
    legacy = GREENS + [0] * 6 + [2]
    server = streams["server"]
    for stamp in range(midnight, midnight + 86400, INTERVAL):
        clock = datetime.fromtimestamp(stamp, daily_export.ZONE)
        if switch and switch[0] == stamp:
            run = dict(run, config_id=switch[1])
        batch = f"batch{stamp}"
        prefix = f"{clock:%Y-%m-%d %H:%M:%S},000 - INFO - aitc - "
        server.write(prefix + f"aitc.config_batch batch_id={batch} config_snapshot_id={run['config_id']} "
                     f"experience_id={run['experience_id']}\n")
        _line(server, dict(event="aitc.decision_batch", schema_version=1, batch_id=batch, synthetic=True,
                           shared_input=dict(previous_coordinate={}, predicted_flow=flow, predicted_queue=queue)),
              prefix)
        _line(server, dict(cross_id=ROAD, batch_id=batch), prefix + "flow_control ")
        evidence = {name: dict(cutoff_ms=stamp * 1000, window_seconds=length)
                    for name, length in (("primary", 600), ("secondary", 150))}
        _line(server, dict(event="aitc.decision", schema_version=2, trace_id=f"{batch}-{ROAD}", batch_id=batch,
                           synthetic=True, input_timestamp=stamp, intersection_id=ROAD, status="published",
                           formatted_plan=plan, plan_sha256=plan_fingerprint(plan), flow_evidence=evidence,
                           flow_dispatch=dict(mode="observed_flow", program="2", checked_greens=GREENS),
                           candidate_legacy=legacy, final_legacy=legacy, input_context_batch_id=batch), prefix)
        _line(streams["shadow"], dict(observed_at=clock.isoformat(), road_id=ROAD, batch_id=batch))
        _line(streams["send"], dict(AITC_SOCKET_SENT_AT_MS=stamp * 1000 + 100, AITC_SYS_TS=stamp,
                                    AITC_DECISION_BATCH_ID=batch, AITC_BROADCAST_ID=f"{batch}-broadcast",
                                    AITC_CONNECTION_ID="fixture", additional={"tlLogic": plan}))
        base = dict(AITC_SYS_TS=stamp, time=clock.strftime("%Y-%m-%d-%H:%M"))
        _line(streams["flow_pre"], dict(base, flow_data={ROAD: {"flow_dur1": flow[ROAD]["avg_dur1"],
                                                                "flow_dur2": flow[ROAD]["avg_dur2"]}}))
        _line(streams["queue_pre"], dict(base, queue_data=queue))


def make_day(parent: Path, day: str = "2026-12-24", *, change=False, without_learning=False) -> Path:
    """返回 parent/D/D.tar.gz。北京时间 [08:00, 08:00:01) 恰有一批。"""
    midnight = int(datetime.combine(date.fromisoformat(day), time(), daily_export.ZONE).timestamp())
    parent = Path(parent).resolve()
    parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=parent) as work:
        shared = prepare(Path(work), day)
        run, cross = _materials(shared)
        switch = None
        if change:
            old = shared / sources.CONFIG / run["config_id"]
            files = {name: json.loads((old / "files" / name).read_bytes())
                     for name in json.loads((old / "manifest.json").read_bytes())}
            files[config_store.CONTROLLER]["roads"][ROAD][0]["phase_times"][0] += 1
            new = _snapshot(shared, sources.CONFIG, files)
            switch = (midnight + 8 * 3600 + INTERVAL, new)
            _event(shared, sources.CONFIG, at_ns=switch[0] * 10**9, id=new, previous=run["config_id"], deleted=[])
        logs = shared / "logs_data"
        paths = {kind: logs / kind / f"{day}_{kind}.txt"
                 for kind in ("flow", "extend", "send", "flow_pre", "queue_pre")}
        paths["server"] = shared / "server_logs" / run["boot_id"] / f"server.log.{day}"
        paths["shadow"] = logs / "shadow" / f"flow_time_allocator_{day}.jsonl"
        with ExitStack() as stack:
            streams = {key: stack.enter_context(path.open("w", encoding="utf-8")) for key, path in paths.items()}
            _inputs(streams, midnight, cross)
            _batches(streams, midnight, logs, day, run, switch)
        if without_learning:
            next((shared / "experience_pool/runs").glob("*.json")).unlink()
        result = daily_export.export(shared, day)
        if not result["deliverable"]:
            raise ValueError(f"模拟日包缺项 {result['gaps']}")
        destination = parent / day / f"{day}.tar.gz"
        destination.parent.mkdir(exist_ok=True)
        destination.hardlink_to(result["path"])
        return destination
