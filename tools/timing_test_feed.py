"""Run a pinned AITC source checkout with a local capture as its TCP input."""
import argparse
import json
from pathlib import Path
import os
import signal
import sys
import threading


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
                    payload = json.loads(raw)["payload"]
                    if not isinstance(payload, dict):
                        raise ValueError("invalid payload")
                except (ValueError, KeyError, TypeError, UnicodeError):
                    payload = None
                entries.append((path.name, stream.tell(), payload))
        if entries:
            return entries
    return []


def deliver(entries, ingest, state, position, logger):
    for name, offset, payload in entries:
        error = None
        if payload is None:
            error = "invalid_capture"
        else:
            try:
                ingest(payload)  # the original receiver must return before the position advances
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


def consume(capture, state, receiver, stop, logger):
    position = json.loads(state.read_text()) if state.exists() else {"file": "", "offset": 0, "count": 0}
    while not stop.is_set():
        entries = read_batch(capture, position)
        if entries:
            deliver(entries, receiver, state, position, logger)
        else:
            stop.wait(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--capture", required=True, type=Path)
    parser.add_argument("--state", required=True, type=Path)
    args = parser.parse_args()
    # Load the application's own logging, factory, decision loop and protocol servers from this lane.
    sys.path.insert(0, str(args.source.resolve()))
    from Server_AITC import setup_logging
    from runtime import create_application

    logger = setup_logging()
    app = create_application(logger)
    stop = threading.Event()
    failure = []

    def shutdown(*_):
        stop.set()
        app.stop()

    def feed():
        try:
            consume(args.capture, args.state, app.tcp_server.ingestor.ingest_tcp, stop, logger)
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
