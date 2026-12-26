"""Run a pinned AITC source checkout with a local capture as its TCP input."""
import argparse
import json
from pathlib import Path
import os
import signal
import sys
import threading


def input_payload(record):
    """保留原始入站报文，两版使用采集时记录的同一份联调字段。"""
    payload = record["payload"]
    overrides = record.get("test_flow_overrides")
    if not overrides:
        return payload
    rows = list(payload) if isinstance(payload, list) else [payload]
    for key, changes in overrides.items():
        index = int(key)
        if (not 0 <= index < len(rows) or not isinstance(changes, dict)
                or not changes.keys() <= {"jtll_ddbh", "CrossId", "ts"}):
            raise ValueError("invalid test FLOW override")
        rows[index] = {**rows[index], **changes}
    return rows if isinstance(payload, list) else rows[0]


def read_batch(root, position, limit=64):
    """Keep the next position for each closed line, including malformed input."""
    for path in sorted(root.glob("capture-*.jsonl")):
        if path.name < position["file"]:
            continue
        offset = position["offset"] if path.name == position["file"] else 0
        entries = []
        with path.open("rb") as stream:
            stream.seek(offset)
            for _ in range(limit):
                raw = stream.readline()
                if not raw:
                    break
                if not raw.endswith(b"\n"):
                    return entries  # the writer may finish this line, even during rotation
                try:
                    record = json.loads(raw)
                    source = record.get("source", "tcp")
                    payload = input_payload(record)
                    if source not in ("tcp", "http") or not isinstance(payload, (dict, list)):
                        raise ValueError("invalid payload")
                except (ValueError, KeyError, TypeError, AttributeError, UnicodeError):
                    source, payload = None, None
                entries.append((path.name, stream.tell(), payload, source))
        if entries:
            return entries
    return []


def deliver(entries, ingest, state, position, logger, ingest_http=None):
    for name, offset, payload, source in entries:
        error = None
        if payload is None:
            error = "invalid_capture"
        else:
            try:
                receiver = ingest_http if source == "http" else ingest
                if receiver is None:
                    raise ValueError("HTTP receiver unavailable")
                receiver(payload)  # 接收完成后再记录进度，异常重启允许重读尚未记账的一条。
            except (ValueError, TypeError, KeyError) as exc:
                error = type(exc).__name__
        if error:
            logger.warning("Rejected mirrored input %s at %s: %s", name, offset, error)
        next_position = {"file": name, "offset": offset,
                         "count": position["count"] + int(error is None),
                         "rejected": position.get("rejected", 0) + int(error is not None)}
        if error:
            next_position["last_reject"] = {"file": name, "offset": offset, "reason": error}
        elif "last_reject" in position:
            next_position["last_reject"] = position["last_reject"]
        tmp = state.with_suffix(".tmp")
        tmp.write_text(json.dumps(next_position) + "\n")
        os.replace(tmp, state)
        position.update(next_position)


def consume(capture, state, receiver, stop, logger, ingest_http=None):
    position = json.loads(state.read_text()) if state.exists() else {"file": "", "offset": 0, "count": 0}
    while not stop.is_set():
        entries = read_batch(capture, position)
        if entries:
            deliver(entries, receiver, state, position, logger, ingest_http)
        else:
            stop.wait(1)


def prepare_lane(lane, capture, state):
    """测试平台绕过 start.sh，使用外置配置时仍须隔离实例并记录初始版本。"""
    from app import paths
    if not os.environ.get("AITC_CONFIG_ROOT", "").strip():
        return None  # 旧版本没有 config_store、run_history，继续使用原入口。
    from app import config_store, run_history

    from app.config import _load_dotenv
    # 与 RuntimeSettings 相同的优先级，防止稍后从版本 .env 载入跨实例路径。
    _load_dotenv()
    root = paths.DATA_ROOT
    if paths.CONFIG_ROOT != root / "config" or (lane and root.name != lane):
        raise ValueError("测试实例与配置目录不一致")
    if lane:
        if not Path.cwd().is_relative_to(root):
            raise ValueError("工作目录不在当前测试实例中")
        cursor = state.resolve()
        if (not cursor.is_relative_to(root)
                and cursor != capture.resolve() / "positions" / lane / "cursor.json"):
            raise ValueError("游标不属于当前测试实例")
    for key in ("AITC_RUNTIME_DATA_DIR", "AITC_RUNTIME_OUTPUT_DIR", "AITC_PREDICTION_DATA_DIR",
                "AITC_EXPERIENCE_VERSIONS_DIR", "AITC_EXPERIENCE_MANIFEST",
                "AITC_FLOW_ALLOCATOR_SHADOW_TABLE", "AITC_EXPERIENCE_RUNTIME_TABLE",
                "AITC_EXPERIENCE_POOL_STATE_DIR", "AITC_EXPERIENCE_POOL_ARTIFACT_DIR",
                "AITC_FLOW_ALLOCATOR_SHADOW_LOG_DIR", "AITC_CONTROL_SNAPSHOT_DIR",
                "AITC_GREEN_WAVE_SHADOW_PATH", "AITC_OPS_MEMORY_DIR", "AITC_DIAGNOSTIC_LOG_DIR"):
        value = os.environ.get(key, "").strip()
        if value and not Path(value).resolve().is_relative_to(root):
            raise ValueError(f"{key} 指向测试实例之外")
    # 首次建立快照，后续重启验证已确认的配置，不能将未提交的变更直接记为新版本。
    with config_store.transaction("timing_test_feed"):
        pass
    return run_history


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--capture", required=True, type=Path)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--dispatch-config", type=Path)
    parser.add_argument("--lane", choices=("run", "dev"))
    args = parser.parse_args()
    if bool(args.lane) != bool(args.dispatch_config):
        parser.error("--lane and --dispatch-config must be supplied together")
    routes = None
    if args.dispatch_config:
        # 测试工具与运行版固定的生产源码可以使用不同版本。
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from tools.timing_test_dispatch import DispatchRoutes
        routes = DispatchRoutes(json.loads(args.dispatch_config.read_text()))
    # Load the application's own logging, factory, decision loop and protocol servers from this lane.
    sys.path.insert(0, str(args.source.resolve()))
    from Server_AITC import setup_logging
    history = prepare_lane(args.lane, args.capture, args.state)
    from runtime import create_application

    logger = setup_logging()
    app = create_application(logger)
    if routes is not None:
        sender = app.tcp_server.result_sender
        original = sender.frame_allowed

        def allowed(frame, batch):
            return routes.permits(args.lane, frame) and (original is None or original(frame, batch))

        sender.frame_allowed = allowed
    stop = threading.Event()
    failure = []

    def shutdown(*_):
        stop.set()
        app.stop()

    def feed():
        try:
            ingestor = app.tcp_server.ingestor
            consume(args.capture, args.state, ingestor.ingest_tcp, stop, logger, ingestor.ingest_http)
        except Exception as exc:
            logger.exception("Input reader stopped at its last saved position")
            failure.append(exc)
            os.kill(os.getpid(), signal.SIGINT)

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    thread = threading.Thread(target=feed, name="timing-test-input", daemon=True)
    if history:
        history.record()
    thread.start()
    try:
        app.run()
    finally:
        stop.set()
        thread.join(timeout=5)
        if history:
            history.record(stopped=True)
    if failure:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
