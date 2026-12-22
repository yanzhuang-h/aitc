"""通过真实 HTTP 和临时 SQLite 核验确认边界。计划及执行器用桩隔离，不调用现场或模型。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agents.ops_memory import MemoryConflict, MemoryUnavailable, OpsMemory
from runtime.http_server import HttpRuntimeServer


class _Planner:
    ops_agent = SimpleNamespace(planning=True)

    def __init__(self):
        self.executed = []

    def handle_query(self, params, *, previous, turn):
        if turn.confirmed is not None:
            self.executed.append(turn.confirmed)
            if len(turn.confirmed["tools"]) == 2:
                turn.remaining_plan = {"tools": turn.confirmed["tools"][1:]}
            data = {"status": "ok"}
        elif params["request_text"] == "缺条件":
            turn.pending_plan = {"tools": ["query_round_send", "diagnose_round"]}
            data = {"status": "clarify"}
        else:
            plan = turn.pending_plan or {"tools": [
                "query_round_send" if params["request_text"] == "只查发送" else "diagnose_round"
            ]}
            data = {"status": "confirmation_required", "plan": plan}
        return {"status": "ok", "data": data, "summary": "桩", "meta": {}}


class ApprovalTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.now = 1000
        self.db = Path(tmp) / "ops.db"
        self.harness = _Planner()
        self.server = HttpRuntimeServer(
            host="127.0.0.1", port=0, ingestor=None, config_service=None, query_service=None,
            agent_harness=self.harness, ops_memory=self.store(),
            session_scope=lambda h: {"a": "alice", "b": "bob"}.get(h.get("Authorization")),
        )
        self.server.start()
        self.addCleanup(self.server.stop)

    def store(self):
        return OpsMemory(self.db, ttl_seconds=600, clock=lambda: self.now)

    def post(self, request, token="a", status=200):
        with closing(HTTPConnection(*self.server.address, timeout=5)) as client:
            client.request("POST", "/api/agent/query", json.dumps(request).encode(),
                           {"Content-Type": "application/json", "Authorization": token})
            response = client.getresponse()
            result = json.load(response)
            self.assertEqual(response.status, status, result)
            return result

    def ref(self, response):
        mem = response["meta"]["memory"]
        return dict(conversation_id=mem["conversation_id"], after_turn=mem["turn"])

    def reply(self, plan, action="confirm", **params):
        return dict(memory=self.ref(plan), approval={**plan["data"]["approval"], "action": action}, **params)

    def test_modify_rejects_old_reference_and_repeat_across_restart(self):
        initial = self.post({"request_text": "只查发送"})
        changed = self.post(self.reply(initial, "modify", request_text="分析原因"))
        self.assertGreater(changed["data"]["approval"]["version"], initial["data"]["approval"]["version"])
        self.assertEqual(self.post(self.reply(initial))["meta"]["memory"]["state"], "conflict")
        self.assertFalse(self.harness.executed)
        self.server.stop()
        self.server._ops_memory = self.store()
        self.server.start()
        self.assertEqual(self.post(self.reply(changed))["data"]["status"], "ok")
        self.assertEqual(self.post(self.reply(changed))["meta"]["memory"]["state"], "conflict")
        self.assertEqual(self.harness.executed, [{"tools": ["diagnose_round"]}])

    def test_cancellation_scope_isolation_and_invalid_forms(self):
        first = self.post({"request_text": "只查发送"})
        second = self.post({"request_text": "只查发送"})
        confirm = self.reply(first)
        self.assertEqual(self.post(confirm, token="b")["meta"]["memory"]["state"], "not_found")
        self.assertEqual(self.post(confirm, token="invalid")["meta"]["memory"]["state"], "unavailable")
        wrong_session = dict(confirm, memory=self.ref(second))
        self.assertEqual(self.post(wrong_session)["meta"]["memory"]["state"], "conflict")
        for extra in ({"plan": {}}, {"request_text": "直接执行"}, {"cross_id": "1"}, {"confirmed": True}):
            self.post({**confirm, **extra}, status=400)
        for extra in ({"action": "force"}, {"version": True}, {"plan": {}}):
            self.post(dict(confirm, approval={**confirm["approval"], **extra}), status=400)
        self.post({"approval": confirm["approval"]}, status=400)
        self.post(self.reply(first, "modify"), status=400)
        self.assertEqual(self.post({"request_text": "确认", "memory": self.ref(first)})["data"]["status"], "clarify")
        self.assertEqual(self.post(self.reply(first, "cancel"))["data"]["status"], "cancelled")
        self.assertEqual(self.post(confirm)["meta"]["memory"]["state"], "conflict")
        self.assertFalse(self.harness.executed)

    def test_claim_renews_session_before_slow_tool(self):
        self.server._ops_memory._ttl = 300
        first = self.post({"request_text": "只查发送"})
        self.now += 299
        execute = self.harness.handle_query

        def slow(*args, **kwargs):
            self.now += 3
            return execute(*args, **kwargs)

        with patch.object(self.harness, "handle_query", side_effect=slow):
            ret = self.post(self.reply(first))
        self.assertEqual(ret["data"]["status"], "ok")
        self.assertEqual(ret["meta"]["memory"]["turn"], 2)
        self.assertEqual(len(self.harness.executed), 1)

    def test_expiry_and_changed_server_plan(self):
        plan = self.post({"request_text": "只查发送"})
        confirm = self.reply(plan)
        confirm["approval"]["expires_at"] += 600
        self.now += 300
        self.assertEqual(self.post(confirm)["meta"]["memory"]["state"], "expired")
        plan = self.post(dict(request_text="只查发送", memory=self.ref(plan)))
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE investigations SET plan='{}'")
        self.assertEqual(self.post(self.reply(plan))["meta"]["memory"]["state"], "conflict")
        self.assertFalse(self.harness.executed)

    def test_unavailable_does_not_fall_back_or_retry_completed_investigation(self):
        proposed = self.post({"request_text": "只查发送"})
        confirm = self.reply(proposed)
        with patch.object(self.server, "_ops_memory", None):
            for query in ({"request_text": "只查发送"}, confirm):
                self.assertEqual(self.post(query)["meta"]["memory"]["state"], "unavailable")
        with patch.object(self.server._ops_memory, "_db", side_effect=MemoryUnavailable):
            for query in ({"request_text": "只查发送"}, confirm):
                result = self.post(query)
                self.assertNotIn("approval", result["data"])
                self.assertEqual(result["meta"]["memory"]["state"], "unavailable")
        self.assertFalse(self.harness.executed)
        with patch.object(self.server._ops_memory, "_append", side_effect=MemoryUnavailable):
            result = self.post(confirm)
            self.assertEqual(result["data"]["status"], "ok")
            self.assertEqual(result["meta"]["memory"]["state"], "unavailable")
        self.assertEqual(self.post(confirm)["meta"]["memory"]["state"], "conflict")
        self.assertEqual(len(self.harness.executed), 1)

    def test_draft_and_remaining_work_are_never_approval(self):
        draft = self.post({"request_text": "缺条件"})
        self.assertNotIn("approval", draft["data"])
        proposed = self.post(dict(request_text="补充条件", memory=self.ref(draft)))
        self.assertFalse(self.harness.executed)
        result = self.post(self.reply(proposed))
        self.assertTrue(result["meta"]["memory"]["can_resume"])
        todo = self.post(dict(request_text="继续", memory=self.ref(result)))
        self.assertEqual(todo["data"]["plan"]["tools"], ["diagnose_round"])
        self.assertEqual(len(self.harness.executed), 1)
        self.assertNotIn("缺条件".encode(), self.db.read_bytes())
        self.assertEqual(self.post(self.reply(todo))["data"]["status"], "ok")
        self.assertEqual(len(self.harness.executed), 2)

    def test_two_stores_claim_at_most_once_even_if_winner_never_appends(self):
        ref = self.reply(self.post({"request_text": "只查发送"}))
        barrier = Barrier(2, timeout=5)

        def race(store):
            barrier.wait()
            try:
                with store.query("alice", **ref["memory"], approval=ref["approval"]) as session:
                    return session.confirmed
            except MemoryConflict:
                return "already claimed"

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(race, [self.server._ops_memory, self.store()]))
        self.assertCountEqual(results, [{"tools": ["query_round_send"]}, "already claimed"])
        self.assertEqual(self.post(ref)["meta"]["memory"]["state"], "conflict")
