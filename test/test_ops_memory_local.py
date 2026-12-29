"""本地单用户入口。只使用合成归档和本机随机端口。"""

from datetime import datetime
from http.client import HTTPConnection
import json
import os
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from tools.ops_memory_local import local_server


class LocalMemoryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.archive = root / "archive"
        self.archive.mkdir()
        self.db = root / "user" / "ops.sqlite3"
        self.config = dict(archive=self.archive, db=self.db, ttl_seconds=600, port=0, legacy=True)
        self.token = token_hex(32)
        env = patch.dict(os.environ, {
            "AITC_OPS_LOCAL_TOKEN": self.token,
            "AITC_OPS_FALLBACK_BASE_URL": "https://example.invalid",
            "AITC_OPS_FALLBACK_MODEL": "disabled",
        })
        env.start()
        self.addCleanup(env.stop)

    def ask(self, server, body, *, status=200, path="/api/agent/query", method="POST", token=None):
        headers = {"Content-Type": "application/json"}
        if token != "":
            headers["Authorization"] = "Bearer " + (token or self.token)
        client = HTTPConnection(*server.address, timeout=10)
        try:
            client.request(method, path, json.dumps(body), headers)
            response = client.getresponse()
            raw = response.read()
            self.assertEqual(response.status, status, raw)
            self.assertNotIn(self.token.encode(), raw)
            return json.loads(raw)
        finally:
            client.close()

    def test_report_owner_does_not_start_local_services(self):
        from hashlib import sha256
        import subprocess
        import sys

        script = """
import sys
sys.path.insert(0, sys.argv.pop(1))
from tools.ops_memory_local import main
main()
blocked = {"sqlite3", "runtime", "core", "app", "datahub", "agent.models", "agents", "models"}
assert not blocked & sys.modules.keys(), blocked & sys.modules.keys()
"""
        root = Path(__file__).resolve().parents[1]
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", script, str(root), "--report-owner",
             "--archive", ".", "--db", str(self.db), "--ttl-seconds", "600"],
            cwd=self.archive, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        credential = sha256(("Bearer " + self.token).encode()).digest()
        scope = sha256(credential + os.fsencode(self.archive.resolve())).hexdigest()
        self.assertEqual(result.stdout.strip(), sha256(scope.encode()).hexdigest())
        self.assertFalse(self.db.parent.exists())
        self.assertEqual(list(self.archive.iterdir()), [])

    def test_invalid_settings_fail_closed(self):
        for invalid in ({"ttl_seconds": 0}, {"db": self.archive / "ops.db"},
                        {"archive": self.archive / "unknown"}):
            with self.assertRaises(ValueError), local_server(**(self.config | invalid)):
                self.fail("不应启动")
        for token in ("", "a" * 64, "short"):
            os.environ["AITC_OPS_LOCAL_TOKEN"] = token
            with self.assertRaisesRegex(ValueError, "AITC_OPS_LOCAL_TOKEN"), local_server(**self.config):
                self.fail("不应启动")
        self.assertFalse(self.db.exists())

    def test_foreign_database_is_not_modified(self):
        import sqlite3
        self.db.parent.mkdir()
        connection = sqlite3.connect(self.db)
        connection.execute("CREATE TABLE traffic(data TEXT)")
        connection.close()
        before = self.db.read_bytes()
        with self.assertRaisesRegex(ValueError, "其他数据库"), local_server(**self.config):
            self.fail("不应启动")
        self.assertEqual(self.db.read_bytes(), before)

    def test_no_ingress_no_write_methods_no_implicit_model(self):
        with local_server(**self.config) as server:
            self.assertEqual(server.address[0], "127.0.0.1")
            self.assertIsNone(server.agent_harness.ops_agent.gateway)
            self.assertIsNone(server.agent_harness.ops_agent.backup)
            request = {"intent": "ops_query", "memory": {"new": True}}
            for token in ("", token_hex(32)):
                self.ask(server, request, token=token, status=401)
            for path in ("/cross_info", "/api/agent/tools", "/example/aibi/flow", "/green_wave/update"):
                self.ask(server, {}, path=path, status=404)
            for method in ("GET", "DELETE", "PATCH", "PUT", "OPTIONS"):
                self.ask(server, {}, method=method, status=404)
            self.ask(server, {"intent": "control_process"}, status=400)
            self.assertFalse(self.db.exists())
        self.assertEqual(os.environ["AITC_OPS_FALLBACK_MODEL"], "disabled")

    def test_authorized_followup_and_shutdown(self):
        at = datetime(2026, 11, 25, 8, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        send = {
            "AITC_DECISION_BATCH_ID": "B1", "AITC_SYS_TS": at + 14,
            "additional": {"tlLogic": {"id": "1700035", "programID": 1,
                                        "phase": [{"duration": 28}, {"duration": 53}]}},
        }
        decision = {
            "event": "aitc.decision", "intersection_id": "1700035", "input_timestamp": at + 2,
            "trace_id": "D1", "batch_id": "B1", "status": "published",
        }
        (self.archive / "2026-11-25_send.txt").write_text(json.dumps(send) + "\n")
        (self.archive / "server.log").write_text(json.dumps(decision) + "\n")
        with local_server(**self.config) as server:
            worker, listener = server._ops_memory._worker, server._thread
            first = self.ask(server, {
                "intent": "ops_query", "memory": {"new": True}, "request_text": "实际发了什么",
                "cross_id": "1700035", "date": "2026-11-25", "time": "08:00",
            })
            self.assertEqual(first["data"]["sent"][0]["greens"], [28, 53])
            resume = {
                "intent": "ops_query", "request_text": "为什么这么发？",
                "memory": {"conversation_id": first["meta"]["memory"]["conversation_id"], "after_turn": 1},
            }
            second = self.ask(server, resume)
            self.assertEqual(second["meta"]["memory"]["turn"], 2)
            self.assertEqual(second["data"]["decision"]["trace_id"], "D1")
            self.assertNotIn(self.token.encode(), self.db.read_bytes())
        self.assertFalse(worker.is_alive())
        self.assertFalse(listener.is_alive())
        self.token = token_hex(32)
        with patch.dict(os.environ, AITC_OPS_LOCAL_TOKEN=self.token), local_server(**self.config) as new:
            resume["memory"]["after_turn"] = 2
            result = self.ask(new, resume)
            self.assertEqual(result["meta"]["memory"]["state"], "not_found")
