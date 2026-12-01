"""Deliver one capture stream to an isolated local AITC instance and discard its replies."""
import argparse
import json
import logging
import os
from pathlib import Path
import socket
import threading
import time


def drain_replies(sock):
    try:
        while sock.recv(65536):
            pass
    except OSError:
        pass


def read_batch(root, position, limit=64):
    files = sorted(root.glob("capture-*.jsonl"))
    for file in files:
        if file.name < position["file"]:
            continue
        offset = position["offset"] if file.name == position["file"] else 0
        payloads = []
        with file.open("rb") as stream:
            stream.seek(offset)
            for _ in range(limit):
                line = stream.readline()
                if not line.endswith(b"\n"):
                    break
                record = json.loads(line)
                payloads.append(record["payload"])
                offset = stream.tell()
        if payloads:
            return file.name, offset, payloads
    return None


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--input", required=True, type=Path)
    cli.add_argument("--state", required=True, type=Path)
    cli.add_argument("--port", type=int, required=True)
    args = cli.parse_args()
    position = json.loads(args.state.read_text()) if args.state.exists() else {"file": "", "offset": 0, "count": 0}
    logging.basicConfig(level=logging.INFO)
    while True:
        try:
            with socket.create_connection(("127.0.0.1", args.port), timeout=4) as sock:
                sock.settimeout(None)
                threading.Thread(target=drain_replies, args=(sock,), daemon=True).start()
                while True:
                    batch = read_batch(args.input, position)
                    if not batch:
                        time.sleep(1)
                        continue
                    name, offset, payloads = batch
                    # The receiving service already accepts an array in one TCP frame.
                    sock.sendall(json.dumps(payloads, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")
                    position = {"file": name, "offset": offset, "count": position["count"] + len(payloads)}
                    temp = args.state.with_suffix(".tmp")
                    temp.write_text(json.dumps(position) + "\n")
                    os.replace(temp, args.state)
        except OSError as exc:
            logging.warning("Local timing receiver unavailable (%s), retrying", type(exc).__name__)
            time.sleep(2)


if __name__ == "__main__":
    main()
