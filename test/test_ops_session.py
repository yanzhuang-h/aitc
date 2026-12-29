"""常驻服务的旧版会话基线。只启动回环 HTTP，配时和发送任务不启动。"""

from contextlib import contextmanager
from datetime import datetime
from http.client import HTTPConnection
import json
import os
import sys
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from runtime.ops_session import dev_session
from test.fixtures.v2_acceptance import acceptance_application
from test.fixtures.v2_baseline_controller import isolated_runtime


class DevSessionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.archive = self.root / "archive"
        self.archive.mkdir()
        self.store = self.root / "ops"
        self.store.mkdir(mode=0o700)
        self.db = self.store / "sessions.sqlite3"
        self.token = token_hex(32)
        self.enterContext(patch.dict(os.environ, {
            "AITC_DIAGNOSTIC_LOG_DIR": str(self.archive),
            "AITC_OPS_MEMORY_TOKEN": self.token,
            "AITC_OPS_MEMORY_DIR": str(self.store),
            "AITC_OPS_MEMORY_TTL_SECONDS": "3600",
            "AITC_OPS_FALLBACK_MODEL": "",
        }))
        self.first = dict(cross_id="1700035", date="2026-11-25", time="08:00",
                          request_text="实际发了什么？", memory={"new": True})
        at = datetime(2026, 11, 25, 8, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        send = {
            "AITC_DECISION_BATCH_ID": "B1", "AITC_SYS_TS": at + 14,
            "additional": {"tlLogic": {"id": "1700035", "programID": 1,
                                        "phase": [{"duration": 28}, {"duration": 53}]}},
        }
        decision = dict(event="aitc.decision", intersection_id="1700035", input_timestamp=at + 2,
                        trace_id="D1", batch_id="B1", status="published")
        (self.archive / "2026-11-25_send.txt").write_text(json.dumps(send) + "\n")
        (self.archive / "server.log").write_text(json.dumps(decision) + "\n")

    def test_local_binding_resumes_the_original_scope_and_store(self):
        from contextlib import closing
        from email.message import Message
        from hashlib import sha256

        from agent import local_session as local
        from runtime import ops_session as host

        self.assertIs(host.OpsMemory, local.OpsMemory)
        self.assertIs(host._binding, local._binding)
        self.assertIs(host.local_session, local.local_session)
        headers = Message()
        headers["Authorization"] = "Bearer " + self.token
        credential = sha256(headers["Authorization"].encode()).digest()
        scope = sha256(credential + os.fsencode(self.archive.resolve())).hexdigest()

        # 先按原有作用域写一轮，再经两个入口依次接续，防止两端同时改错而测试仍通过。
        record = {"tool": "query_round_send", "cross_id": "1700035"}
        with closing(host.OpsMemory(self.db, ttl_seconds=3600)) as original:
            with original.query(scope) as turn:
                cid = turn.append(record)["conversation_id"]
        memory, authorize = local.local_session(
            archive=self.archive, db=self.db, ttl_seconds=3600, token_env="AITC_OPS_MEMORY_TOKEN",
        )
        with closing(memory):
            self.assertEqual(authorize(headers), scope)
            self.assertEqual(authorize.legacy_owner, scope)
            with memory.query(authorize(headers), cid, 1) as turn:
                self.assertEqual(turn.previous, record)
                self.assertEqual(turn.append(record)["turn"], 2)

        memory, authorize = host.dev_session("127.0.0.1")
        with closing(memory):
            with memory.query(authorize(headers), cid, 2) as turn:
                self.assertEqual(turn.previous, record)
            headers["Authorization"] = "Bearer " + self.token
            self.assertIsNone(authorize(headers))

    def test_missing_sqlite_disables_only_the_optional_session(self):
        with patch.dict(sys.modules, {"sqlite3": None}):
            self.assertEqual(dev_session("127.0.0.1"), (None, None))
        self.assertFalse(self.db.exists())

    @contextmanager
    def service(self):
        with acceptance_application() as (app, _):
            app.http_server.agent_harness.ops_agent.planning = False
            app.http_server.port = 0
            app.http_server.start()
            yield app.http_server

    def ask(self, server, params, tokens=None):
        body = json.dumps(dict(intent="ops_query", **params)).encode()
        client = HTTPConnection(*server.address, timeout=10)
        try:
            client.putrequest("POST", "/api/agent/query")
            client.putheader("Content-Type", "application/json")
            client.putheader("Content-Length", str(len(body)))
            client.putheader("X-User-Id", "untrusted")
            for token in [self.token] if tokens is None else tokens:
                client.putheader("Authorization", "Bearer " + token)
            client.endheaders(body)
            reply = client.getresponse()
            raw = reply.read()
            self.assertEqual(reply.status, 200, raw)
            self.assertNotIn(self.token.encode(), raw)
            return json.loads(raw)
        finally:
            client.close()

    def test_new_planner_and_pending_approval_leave_traffic_outputs_unchanged(self):
        from models import ModelGateway
        from models.providers import MockProvider
        from models.schemas import ModelResponse

        outputs = []
        for mode in ("idle", "unbound", "planning"):
            with isolated_runtime(), acceptance_application() as (app, _):
                server = app.http_server
                server.port = 0
                server.start()
                agent = server.agent_harness.ops_agent
                self.assertTrue(agent.planning)
                agent.gateway = ModelGateway(MockProvider([ModelResponse(content='{"goals":["query_round_send"]}')]))
                if mode != "idle":
                    result = self.ask(server, self.first, [] if mode == "unbound" else None)
                    self.assertEqual(result["data"]["status"], "clarify" if mode == "unbound" else "confirmation_required")
                    self.assertFalse(any(s["name"] == "tool" for s in result["meta"]["trace"]["steps"]))
                outputs.append(app.decision_pipeline.run_once())
        self.assertTrue(outputs[0])
        self.assertEqual(outputs[0], outputs[1])
        self.assertEqual(outputs[0], outputs[2])

    def test_memory_does_not_change_control_content_or_order(self):
        frames = []
        for directory in ("", str(self.store)):
            with isolated_runtime(), patch.dict(os.environ, AITC_OPS_MEMORY_DIR=directory), \
                    acceptance_application() as (app, _):
                server = app.http_server
                server.agent_harness.ops_agent.planning = False
                server.port = 0
                server.start()
                expected = "saved" if directory else "unavailable"
                self.assertEqual(self.ask(server, self.first)["meta"]["memory"]["state"], expected)
                frames.append(app.decision_pipeline.run_once())
        self.assertTrue(frames[0])
        self.assertEqual(frames[0], frames[1])

    def test_expiry_rejects_resume_at_ttl(self):
        with self.service() as server:
            with patch.object(server._ops_memory, "_clock", return_value=1000) as clock:
                meta = self.ask(server, self.first)["meta"]["memory"]
                digest = {"memory": dict(conversation_id=meta["conversation_id"], after_turn=1, digest=True)}
                clock.return_value = 4599
                self.assertEqual(self.ask(server, digest)["meta"]["memory"]["state"], "pending")
                clock.return_value = 4600
                self.assertEqual(self.ask(server, digest)["meta"]["memory"]["state"], "not_found")

    def test_restart_resume_conflict_digest_delete(self):
        with self.service() as server:
            first = self.ask(server, self.first)
            self.assertEqual(first["data"]["sent"][0]["greens"], [28, 53])
            meta = first["meta"]["memory"]
            self.assertEqual((meta["state"], meta["turn"]), ("saved", 1))
            worker = server._ops_memory._worker
        self.assertFalse(worker.is_alive())
        self.assertNotIn(self.token.encode(), self.db.read_bytes())
        resume = dict(conversation_id=meta["conversation_id"], after_turn=1)
        with self.service() as server:
            why = dict(request_text="为什么这么发？", memory=resume)
            second = self.ask(server, why)
            self.assertEqual(second["data"]["decision"]["trace_id"], "D1")
            self.assertEqual(second["meta"]["memory"]["turn"], 2)
            self.assertEqual(self.ask(server, why)["meta"]["memory"]["state"], "conflict")
            resume["after_turn"] = 2
            digest = self.ask(server, {"memory": dict(resume, digest=True)})
            self.assertIn(digest["meta"]["memory"]["state"], ("pending", "ready"))
            deleted = self.ask(server, {"memory": dict(resume, delete=True)})
            self.assertEqual(deleted["meta"]["memory"]["state"], "deleted")
            self.assertEqual(self.ask(server, why)["meta"]["memory"]["state"], "not_found")

    def test_binding_cannot_be_forged_and_rotates_with_archive_or_token(self):
        with self.service() as server:
            plain = {k: v for k, v in self.first.items() if k != "memory"}
            self.assertNotIn("memory", self.ask(server, plain)["meta"])
            for headers in ([], [token_hex(32)], [self.token, self.token]):
                r = self.ask(server, self.first, headers)
                self.assertEqual(r["data"]["status"], "sent")
                self.assertEqual(r["meta"]["memory"], {"state": "unavailable"})
            self.assertFalse(self.db.exists())
            meta = self.ask(server, self.first)["meta"]["memory"]
            digest = {"memory": dict(conversation_id=meta["conversation_id"], after_turn=1, digest=True)}
            self.assertEqual(self.ask(server, digest, [])["meta"]["memory"]["state"], "unavailable")
        other = self.root / "other"
        other.mkdir()
        key = token_hex(32)
        for change in (dict(AITC_DIAGNOSTIC_LOG_DIR=str(other)), dict(AITC_OPS_MEMORY_TOKEN=key)):
            with patch.dict(os.environ, change), self.service() as server:
                r = self.ask(server, digest, [os.environ["AITC_OPS_MEMORY_TOKEN"]])
                self.assertEqual(r["meta"]["memory"]["state"], "not_found")

    def test_disabled_or_broken_store_keeps_stateless_queries(self):
        with patch.dict(os.environ, AITC_OPS_MEMORY_DIR=""), self.service() as server:
            self.assertIsNone(server._ops_memory)
            self.assertEqual(self.ask(server, self.first)["data"]["status"], "sent")
        self.assertFalse(self.db.exists())
        with self.service() as server:
            self.db.mkdir()  # 启动后路径不可写
            result = self.ask(server, self.first)
            self.assertEqual(result["meta"]["memory"]["state"], "unavailable")
            self.assertEqual(result["data"]["sent"][0]["greens"], [28, 53])

    def test_reject_exposed_listener_bad_config_and_foreign_db(self):
        with self.assertLogs("runtime.ops_session", level="WARNING") as logs:
            self.assertEqual(dev_session("0.0.0.0"), (None, None))
            for change in (dict(AITC_OPS_MEMORY_TOKEN=""), dict(AITC_OPS_MEMORY_TTL_SECONDS="0"),
                           dict(AITC_OPS_MEMORY_TTL_SECONDS="nan"), dict(AITC_OPS_MEMORY_DIR="."),
                           dict(AITC_DIAGNOSTIC_LOG_DIR=str(self.root))):
                with patch.dict(os.environ, change):
                    self.assertEqual(dev_session("127.0.0.1"), (None, None))
            self.store.chmod(0o755)
            self.assertEqual(dev_session("127.0.0.1"), (None, None))
            self.store.chmod(0o700)
            target = self.root / "other.sqlite3"
            self.db.symlink_to(target)
            self.assertEqual(dev_session("127.0.0.1"), (None, None))
            self.assertFalse(target.exists())
            self.db.unlink()
            self.db.write_bytes(b"other contents")
            self.assertEqual(dev_session("127.0.0.1"), (None, None))
            self.assertEqual(self.db.read_bytes(), b"other contents")
        self.assertNotIn(self.token, str(logs.output))
