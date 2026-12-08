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
    thread.start()
    try:
        app.run()
    finally:
        stop.set()
        thread.join(timeout=5)
    if failure:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
