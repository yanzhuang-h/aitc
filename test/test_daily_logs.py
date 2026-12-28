"""日归档用隔离的合成决策、接收记录和授权镜像，不启动业务服务。"""
from datetime import datetime, time, date
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from tools.daily_logs import ZONE, collect


DAY = "2026-12-24"


def seed_logs(shared, day):
    """先由调用方提供 run.json。按实际启动区间合成可核对的 50 秒间隔样例。"""
    midnight = int(datetime.combine(date.fromisoformat(day), time(), ZONE).timestamp())
    logs = shared / "logs_data"
    runs = sorted((json.loads(path.read_bytes()) for path in (shared / "server_logs").glob("*/run.json")),
                  key=lambda run: run["started_ns"])
    rows = {kind: [] for kind in ("flow", "extend", "send", "shadow", "flow_pre", "queue_pre")}
    for run in runs:
        boot = run["boot_id"]
        records = []
        start = max(midnight, (run["started_ns"] + 999_999_999) // 10**9)
        end = min(midnight + 86400, (run.get("stopped_ns") or (midnight + 86400) * 10**9) // 10**9)
        for stamp in range(start, end, 50):
            batch = f"batch{stamp}"
            clock = datetime.fromtimestamp(stamp, ZONE)
            prefix = f"{clock:%Y-%m-%d %H:%M:%S},000 - INFO - aitc - "
            records.append(prefix + f"aitc.config_batch batch_id={batch} config_snapshot_id={run['config_id']} "
                           f"experience_id={run['experience_id']}\n")
            records.append(prefix + json.dumps(dict(event="aitc.decision_batch", batch_id=batch)) + "\n")
            records.append(prefix + "flow_control " + json.dumps(dict(cross_id="9000001", batch_id=batch)) + "\n")
            records.append(prefix + json.dumps(dict(event="aitc.decision", batch_id=batch, status="published",
                                                    intersection_id="9000001")) + "\n")
            rows["flow"].append(dict(AITC_SYS_TS=stamp, ts=stamp * 1000, jtll_ddbh="101", ycsb_xsfx="U"))
            rows["extend"].append(dict(AITC_SYS_TS=stamp, time=stamp * 1000, curStageRemainLen=10,
                                       interId="9000001", curStageNo=1, stagePlanNo=1))
            rows["shadow"].append(dict(observed_at=clock.isoformat(), road_id="9000001", batch_id=batch))
            rows["send"].append(dict(AITC_SOCKET_SENT_AT_MS=stamp * 1000, AITC_DECISION_BATCH_ID=batch,
                                     additional={"tlLogic": {"id": "9000001", "programID": 1}}))
            for kind in ("flow_pre", "queue_pre"):
                rows[kind].append(dict(AITC_SYS_TS=stamp, time=clock.strftime("%Y-%m-%d-%H:%M")))
        if records:
            (shared / "server_logs" / boot / f"server.log.{day}").write_text("".join(records))
    for kind, data in rows.items():
        directory = logs / kind
        directory.mkdir(parents=True, exist_ok=True)
        name = f"flow_time_allocator_{day}.jsonl" if kind == "shadow" else f"{day}_{kind}.txt"
        (directory / name).write_text("".join(json.dumps(r) + "\n" for r in data))
    for kind in ("flow_predictions", "queue_predictions"):
        folder = logs / kind
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{kind}_{day}.json").write_text(json.dumps(
            {f"{day}-{i // 6:02d}:{i % 6 * 10:02d}": {"9000001": [2]} for i in range(144)}, indent=2))


class DailyLogsTests(TestCase):
    def setUp(self):
        from test.test_daily_sources import seed_sources

        self.shared = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.run = seed_sources(self.shared, DAY)
        seed_logs(self.shared, DAY)
        self.logs = self.shared / "logs_data"
        self.boot = self.shared / "server_logs/boot-1"
        self.rotated = self.boot / f"server.log.{DAY}"
        self.flow = self.logs / "flow" / f"{DAY}_flow.txt"
        self.gaps = []
        self.output = {}

    def collect(self):
        def add(path, relative, *, transform=None):
            self.assertNotIn(relative, self.output)
            with path.open("rb") as stream:
                self.output[relative] = b"".join(transform(line) if transform else line for line in stream)
        return collect(self.shared, DAY, add, self.gaps.append)

    def test_closed_and_unrotated_segments_keep_only_same_day(self):
        second = self.boot / "server.log"
        second.write_text("2026-12-23 23:59:59,123 - INFO - previous\n"
                          "2026-12-24 23:59:57,000 - INFO - detail\ncontinuation\n"
                          "2026-12-24 23:59:58,000 - INFO - HTTP 访问: GET /other HTTP/1.1\n"
                          "2026-12-25 00:00:00,000 - INFO - following\n")
        original = self.flow.read_bytes()
        report = self.collect()
        self.assertEqual(self.gaps, [])
        self.assertEqual(self.output[f"{DAY}_flow.txt"], original)
        self.assertEqual(report["batches"], 1728)
        self.assertEqual(report["events"]["aitc.decision"], 1728)
        self.assertEqual(self.output[f"server_logs/boot-1/part2/server.log.{DAY}"],
                         b"2026-12-24 23:59:57,000 - INFO - detail\ncontinuation\n")
        self.assertEqual(report["files"][f"queue_predictions/queue_predictions_{DAY}.json"]["records"], 144)
        self.assertEqual(self.flow.read_bytes(), original)

    def test_partial_bad_tail_and_interior_gap(self):
        lines = self.flow.read_bytes().splitlines(keepends=True)
        broken = lines[0] + lines[-1] + b'{"broken":'
        self.flow.write_bytes(broken)
        send = self.logs / "send" / f"{DAY}_send.txt"
        send.unlink()
        self.rotated.rename(self.boot / "server.log")
        report = self.collect()
        self.assertEqual(self.flow.read_bytes(), broken)
        self.assertEqual(report["files"][self.flow.name]["invalid_examples"], [3])
        self.assertEqual(report["files"][send.name]["state"], "unknown")
        self.assertIn(f"server_logs/boot-1/server.log.{DAY}", self.output)
        self.assertTrue(report["missing_windows"]["flow"])
        self.assertTrue(self.gaps)

    def test_absent_send_requires_every_decision_to_be_withheld(self):
        send = self.logs / "send" / f"{DAY}_send.txt"
        send.unlink()
        published, withheld = '"status": "published"', '"status": "withheld"'
        decisions = self.rotated.read_text().replace(published, withheld)
        self.rotated.write_text(decisions)
        report = self.collect()
        self.assertEqual(report["files"][send.name]["state"], "withheld_only")
        self.assertEqual(self.gaps, [])

        # 只要有一轮已发布，缺少 SEND 就无法确定是否真正发出。
        self.output.clear()
        self.rotated.write_text(decisions.replace(withheld, published, 1))
        report = self.collect()
        self.assertEqual(report["files"][send.name]["state"], "unknown")
        self.assertTrue(any("SEND" in gap for gap in self.gaps))

    def test_only_known_batch_evidence_and_original_clocks(self):
        batch = json.loads((self.logs / "shadow" / f"flow_time_allocator_{DAY}.jsonl").read_text().splitlines()[0])["batch_id"]
        for key in (batch, "other"):
            folder = self.shared / "capture" / key
            folder.mkdir(parents=True)
            for channel in ("http", "tcp"):
                row = dict(source=channel, received_at="2026-12-23T23:59:58+08:00", payload={"ts": 1})
                (folder / f"{channel}.jsonl").write_text(json.dumps(row) + "\n")
            (folder / ".env").write_text("private")
        directory = self.shared / "coordination" / batch
        directory.mkdir(parents=True)
        (directory / "snapshot.json").write_text(json.dumps({"batch_id": batch}))
        report = self.collect()
        self.assertEqual(self.gaps, [])
        self.assertIn(f"coordination/{batch}/snapshot.json", self.output)
        self.assertIn(f"capture/{batch}/tcp.jsonl", self.output)
        self.assertEqual(report["events"]["capture_directories"], 1)
        self.assertFalse(any("other" in key or ".env" in key for key in self.output))

    def test_no_sensitive_fields_leak(self):
        row = json.loads(self.flow.read_bytes().splitlines()[0])
        row["ycsb_cthphm"] = "PRIVATE_PLATE"
        row["AITC_FLOW_ID"] = "sample-id"
        original = json.dumps(row) + "\n"
        self.flow.write_text(original)
        info = self.collect()
        self.assertEqual(info["files"][self.flow.name]["plates_removed"], 1)
        self.assertEqual(json.loads(self.output[self.flow.name]), {**row, "ycsb_cthphm": ""})
        self.assertEqual(self.flow.read_text(), original)
        self.output.clear()
        row["access_token"] = "PRIVATE_TOKEN"
        self.flow.write_text(json.dumps(row) + "\n")
        with self.assertRaisesRegex(ValueError, "敏感") as error:
            self.collect()
        self.assertNotIn("PRIVATE_PLATE", str(error.exception))

    def test_symlink_is_rejected(self):
        self.flow.unlink()
        self.flow.symlink_to(self.rotated)
        with self.assertRaises(ValueError):
            self.collect()
