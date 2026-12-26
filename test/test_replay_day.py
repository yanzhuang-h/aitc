"""从实际命令进入，归档以外的 .env、配置和在线经验均不可用于补证。"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

from test.day_fixture import make_day
from tools import replay_day


class ReplayDay(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.base = self.path / "shared"
        self.day = "2026-12-24"
        self.command = [sys.executable, "-I", "-B", str(replay_day.ROOT / "tools/replay_day.py"), self.day,
                        "--base", str(self.base)]

    def execute(self, dest, *params, expected=0):
        out = self.path / dest
        proc = subprocess.run([*self.command, "--output", str(out), *params], capture_output=True,
                              cwd=self.path, timeout=120, text=True,
                              env=dict(os.environ, AITC_DATA_ROOT="/missing-data", AITC_CONFIG_ROOT="/missing",
                                       AITC_EXPERIENCE_RUNTIME_TABLE="/missing-table", AITC_LLM_REQUIRED="1"))
        self.assertEqual(proc.returncode, expected, (proc.stdout, proc.stderr[-1000:]))
        return json.loads((out / "report.json").read_bytes()) if (out / "report.json").is_file() else None

    def test_upload_single_archive_switch_and_compare(self):
        package = make_day(self.base, self.day, change=True)
        digest = hashlib.sha256(package.read_bytes()).hexdigest()
        args = ("--start", "08:00", "--end", "08:01", "--road", "1700125")
        result = self.execute("first", *args)
        self.assertEqual(len(result["segments"]), 2)
        self.assertNotEqual(*[segment["config_id"] for segment in result["segments"]])
        self.assertEqual(result["history"]["send_records"], 2)
        self.assertFalse(result["actual_send_attempted"])
        self.assertFalse(result["history_verified"])
        first = self.path / "first"
        observations = [json.loads(line) for line in (first / "history.jsonl").read_bytes().splitlines()]
        self.assertEqual(len(observations), 2)
        self.assertEqual(observations[0]["batch_id"], "batch1798070400")
        self.assertEqual(observations[0]["intersection_id"], "1700125")
        self.assertEqual(observations[0]["actual_send"][0]["basis"], "AITC_SOCKET_SENT_AT_MS")
        self.assertTrue(observations[0]["historical"])
        self.assertTrue(observations[0]["replay"])
        for number, seconds in enumerate((45, 46), 1):
            replay = first / f"{number:04d}/replay"
            sample = json.loads((replay / "batch_evidence.jsonl").read_text())
            self.assertEqual(sample["roads"]["1700125"]["final_legacy"][:3], [seconds, 25, 50])
            summary = json.loads((replay / "summary.json").read_bytes())
            self.assertEqual(len(summary["day_inputs"]["predictions"]), 2)
            self.assertFalse(summary["servers_started"])
        repeat = self.execute("repeat", *args, "--compare", str(first))
        self.assertEqual([row["status"] for row in repeat["comparisons"]], ["identical_in_sample"] * 2)
        self.assertEqual(hashlib.sha256(package.read_bytes()).hexdigest(), digest)
        self.assertEqual(list(package.parent.iterdir()), [package])

    def test_missing_learning_does_not_block_replay_or_supply_false_evidence(self):
        from datahub import archive, daily_package
        from datahub.learning_evidence import learning_evidence
        from unittest.mock import patch

        package = make_day(self.base, self.day, without_learning=True)
        result = self.execute("ordinary", "--start", "08:00", "--end", "08:01", "--road", "1700125")
        self.assertEqual((result["status"], result["gaps"]), ("complete", []))
        self.assertEqual(result["inputs"]["learning"], {"source_date": "2026-12-23", "records": []})
        self.assertEqual(result["history"]["compared"], 2)
        self.assertEqual(result["history"]["send_records"], 2)
        self.assertFalse(result["actual_send_attempted"])
        root = daily_package.unpack(package, self.path / "unpacked")
        with patch.dict(os.environ, AITC_DIAGNOSTIC_LOG_DIR=str(root)):
            self.assertEqual(archive.daily_files(self.day)["flow"], root / (self.day + "_flow.txt"))
            prior = learning_evidence(root, road=None, day="2026-12-23")
            self.assertEqual(prior["status"], "missing")
            self.assertIn("来源日任务记录", prior["missing"])

    def test_old_raw_input_cannot_borrow_configuration(self):
        folder = self.base / "12.24" / "logs_data"
        folder.mkdir(parents=True)
        first = 1798070400
        log = folder / (self.day + "_flow.txt")
        raw = b"".join(json.dumps(dict(AITC_SYS_TS=t)).encode() + b"\n" for t in (first, first+60)) + b"{"
        log.write_bytes(raw)
        report = self.execute("partial", "--start", "08:00", "--end", "08:01", expected=2)
        self.assertEqual(report["status"], "legacy")
        self.assertEqual(report["inputs"]["at_end_excluded"], 1)
        self.assertEqual(report["selected_inputs"], 1)
        self.assertEqual(report["inputs"]["sources"][0]["invalid_lines"], 1)
        self.assertFalse(report["segments"])
        self.assertEqual(log.read_bytes(), raw)
        self.assertIsNone(self.execute("shared/forbidden", expected=2))
        self.assertFalse((self.base / "forbidden").exists())

    def test_no_connection_or_write_outside_worker(self):
        script = """
import socket, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from tools.replay_day import _offline
_offline(Path(sys.argv[2]))
for operation in (lambda:socket.socket().bind(('127.0.0.1', 0)),
                  lambda:socket.create_connection(('127.0.0.1', 1)),
                  lambda:Path('forbidden').write_text('blocked')):
    try: operation()
    except PermissionError: continue
    raise AssertionError("离线保护未执行")
"""
        subprocess.run([sys.executable, "-I", "-B", "-c", script, str(replay_day.ROOT), str(self.base)],
                       cwd=self.path, check=True)
        self.assertFalse((self.path / "forbidden").exists())
