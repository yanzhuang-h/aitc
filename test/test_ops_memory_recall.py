"""显式跨会话续查与学习证据记忆。全程使用隔离归档与临时会话库。"""

import json
import os
from pathlib import Path
from secrets import token_hex
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen

from agents.harness import AgentHarness
from agents.ops_conversation import handle_conversation
from agents.ops_memory import MemoryConflict, MemoryNotFound, OpsMemory, pending_fields
from tools.ops_memory_local import local_server

SEND = dict(tool="query_round_send", cross_id="1700035", date="2026-11-25", time="08:00:14",
            status="sent", batch_id="B1", query_trace_id="a" * 32, source="send")
LEARNING = dict(tool="query_learning_evidence", date="2026-11-25", batch_id="B1", review_id="R1.0")


class RecallTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.archive = root / "archive"
        self.archive.mkdir()
        self.now = 1000
        self.db = root / "user" / "ops.sqlite3"
        self.store = OpsMemory(self.db, ttl_seconds=60, clock=lambda: self.now)

    def save(self, record=SEND, *, remember=True):
        with self.store.query("owner", remember=remember) as session:
            saved = session.append(record)
        return dict(conversation_id=saved["conversation_id"], after_turn=1, turn=1)

    def compact(self):
        while self.store.compact_once():
            pass
        return self.store.recall("owner")["topics"]

    def test_recalled_topic_keeps_scope_for_host_only(self):
        source = self.save(dict(SEND, scope_ref="b" * 64))
        topic, = self.compact()
        self.assertNotIn("scope_ref", topic)
        with self.store.query("owner", source=source) as session:
            self.assertEqual(session.previous["scope_ref"], "b" * 64)

    def test_rebuild_cutoff_topics_after_restart_rechecks_owner_without_restoring_approval(self):
        report = dict(tool="query_latest_report", cross_id="1700035", status="latest", kind="flow")
        cid = self.save(report | {"cutoff": dict(date="2026-11-25", time="08:03")})["conversation_id"]
        for turn, day in enumerate(("2026-11-26", "2026-11-25"), 2):
            with self.store.query("owner", cid, turn - 1) as session:
                session.append(report | {"cutoff": dict(date=day, time="08:03")})
        self.compact()
        # 旧摘要将两个日期合成了同一主题，且未保存截止点。
        stale = dict(report, turn=3, unresolved=False)
        db = sqlite3.connect(self.db)
        try:
            db.execute("UPDATE digests SET version=1, topics=?", (json.dumps([stale]),))
            db.commit()
        finally:
            db.close()
        self.store = OpsMemory(self.db, ttl_seconds=60, clock=lambda: self.now)
        ref = dict(conversation_id=cid, after_turn=3, turn=3)
        self.assertEqual(self.store.recall("owner"), {"pending": True, "topics": []})
        with self.assertRaises(MemoryNotFound), self.store.query("owner", source=ref):
            self.fail()
        topics = self.compact()
        self.assertEqual([(t["from"]["turn"], t["cutoff"]["date"]) for t in topics],
                         [(3, "2026-11-25"), (2, "2026-11-26")])
        self.assertFalse(self.store.recall("stranger")["topics"])
        with self.store.query("owner", source=ref) as session:
            self.assertEqual(session.previous["cutoff"], dict(date="2026-11-25", time="08:03"))
            self.assertIsNone(session.confirmed)

    def test_opt_in_scope_head_and_expiry(self):
        private = self.save(remember=False)
        ref = self.save()
        self.assertEqual(self.store.recall("owner"), {"pending": True, "topics": []})
        topic, = self.compact()
        self.assertEqual(topic["from"], ref)
        self.assertEqual(topic["expires_at"], 1060)
        self.assertNotIn("status", topic)
        self.assertFalse(self.store.recall("stranger")["topics"])
        for scope, source in (("stranger", ref), ("owner", private)):
            with self.assertRaises(MemoryNotFound), self.store.query(scope, source=source):
                self.fail()
        cid = ref["conversation_id"]
        with self.store.query("owner", source=ref) as new:
            with self.store.query("owner", cid, 1) as old:
                old.append(SEND | {"batch_id": "B2"})
            with self.assertRaises(MemoryConflict):
                new.append(SEND)
        self.assertEqual(self.store.recall("owner"), {"pending": True, "topics": []})
        self.assertEqual([t["from"]["turn"] for t in self.compact()], [2, 1])
        self.now = 1059
        with self.store.query("owner", source=ref | {"after_turn": 2}) as new:
            self.assertEqual(new.previous["batch_id"], "B1")
            self.now = 1060
            with self.assertRaises(MemoryNotFound):
                new.append(SEND)
        self.assertFalse(self.compact())

    def test_inflight_source_deletion_and_no_hidden_topics(self):
        ref = self.save()
        for record in ({"status": "clarify", "pending": LEARNING},
                       SEND | {"status": "ambiguous"}, SEND | {"status": "no_match"},
                       LEARNING | {"status": "ok", "all_roads": True}):
            self.save(record)
        topic, = self.compact()
        self.assertEqual(topic["from"], ref)
        with self.store.query("owner", source=ref) as pending:
            self.store.delete("owner", ref["conversation_id"], 1)
            with self.assertRaises(MemoryNotFound):
                pending.append(SEND)
        self.assertFalse(self.compact())

    def test_invalid_control_fields_and_missing_scope(self):
        ref = self.save()
        for cmd in ({"recall": 1}, {"recall": True, "scope": "owner"}, {"new": True, "remember": 1},
                    {"new": True, "from": None}, {"from": ref}, {"new": True, "from": ref | {"turn": True}},
                    {"new": True, "from": ref | {"cross_id": "1700125"}}):
            with self.subTest(cmd=cmd), self.assertRaises(ValueError):
                handle_conversation(None, dict(intent="ops_query", memory=cmd), self.store, "owner")
        for params in ({"memory": {"recall": True}},
                       {"memory": {"new": True, "from": ref}, "request_text": "为什么这么发？"}):
            result = handle_conversation(None, dict(intent="ops_query", **params), self.store, None)
            self.assertEqual(result["meta"]["memory"], {"state": "unavailable"})

    def test_legacy_store_keeps_old_sessions_private(self):
        private = self.save(remember=False)
        self.compact()
        db = sqlite3.connect(self.db)
        try:
            db.execute("DROP TABLE remembered")  # 还原到旧表结构。
        finally:
            db.close()
        reopened = OpsMemory(self.db, ttl_seconds=60, clock=lambda: self.now)
        self.assertFalse(reopened.recall("owner")["topics"])
        with reopened.query("owner", private["conversation_id"], 1) as session:
            self.assertEqual(session.previous, SEND)

    def test_learning_filters_and_review_identity(self):
        self.assertEqual(pending_fields(LEARNING), LEARNING)
        for extra in ({"review_id": "../PRIVATE"}, {"review_id": "A..B"},
                      {"cross_id": "1700035", "all_roads": True}, {"time": "03:00"}):
            self.assertFalse(pending_fields(LEARNING | extra))
        record = LEARNING | dict(cross_id="1700035", status="ok", raw="PRIVATE", query_trace_id="c" * 32)
        cid = self.save(record)["conversation_id"]
        with self.store.query("owner", cid, 1) as session:
            session.append(record | {"review_id": "R2"})
        self.assertEqual([t["review_id"] for t in self.compact()], ["R2", "R1.0"])
        self.assertNotIn(b"PRIVATE", self.db.read_bytes())

    def test_learning_followup_preserves_filters_without_expanding_scope(self):
        harness = AgentHarness(ops_planning=False)

        def ask(question, previous=None):
            memory = {"new": True, "remember": True}
            if previous:
                meta = previous["meta"]["memory"]
                memory = dict(conversation_id=meta["conversation_id"], after_turn=meta["turn"])
            params = dict(intent="ops_query", request_text=question, memory=memory)
            return handle_conversation(harness, params, self.store, "owner")

        def evidence(*args, **kwargs):
            return dict(status="ambiguous" if not kwargs["review_id"] else "ok",
                        summary="PRIVATE_RAW", sources=[], review_ids=["R1.0", "R2"])

        with patch("datahub.learning_evidence.learning_evidence", side_effect=evidence) as query:
            source = self.save()
            self.compact()
            other = handle_conversation(harness, dict(intent="ops_query", request_text="这个路口在线学习",
                                                        memory={"new": True, "from": source}), self.store, "owner")
            self.assertEqual(other["data"]["status"], "clarify")
            self.assertIn("日期", other["summary"])
            pending = ask("查在线学习")
            day = ask("2026-11-25", pending)
            self.assertIn("路口", day["summary"])
            query.assert_not_called()
            road = ask("1700035", day)
            self.assertEqual(road["data"]["status"], "ambiguous")
            batch = ask("批次 B1", road)
            self.assertEqual(query.call_args.kwargs["batch_id"], "B1")
            reviewed = ask("复核任务编号 R1.0", batch)
            self.assertEqual(query.call_args.kwargs, dict(lookup_modes={}, road="1700035", day="2026-11-25", batch_id="B1",
                                                         review_id="R1.0"))
            switched = ask("批次 B2", reviewed)
            self.assertEqual(query.call_args.kwargs, dict(lookup_modes={}, road="1700035", day="2026-11-25", batch_id="B2",
                                                         review_id="R1.0"))
            changed = ask("复核编号 R2", switched)
            self.assertEqual(query.call_args.kwargs, dict(lookup_modes={}, road="1700035", day="2026-11-25", batch_id=None,
                                                         review_id="R2"))
            ask("这个路口 2026-11-26 在线学习", changed)
            self.assertEqual(query.call_args.kwargs, dict(lookup_modes={}, road="1700035", day="2026-11-26", batch_id=None,
                                                         review_id=None))
            pending = ask("2026-11-25 在线学习")
            ask("全部路口", pending)
            self.assertIsNone(query.call_args.kwargs["road"])
            query.reset_mock()
            invalid = ask("只看19组全部路口", ask("2026-11-25 在线学习"))
            self.assertEqual(invalid["data"]["status"], "clarify")
            query.assert_not_called()
        self.assertNotIn(b"PRIVATE_RAW", self.db.read_bytes())

    def test_http_restart_explicit_recheck_and_deletion(self):
        token = token_hex(32)
        self.enterContext(patch.dict(os.environ, AITC_OPS_LOCAL_TOKEN=token))
        config = dict(archive=self.archive, db=self.db, ttl_seconds=3600, port=0, legacy=True)
        path = self.archive / "2026-11-25_send.txt"
        frame = dict(id=SEND["cross_id"], programID=1, phase=[dict(duration=28), dict(duration=53)])
        path.write_text(json.dumps(dict(AITC_DECISION_BATCH_ID="B1", AITC_SYS_TS=1795564814,
                                        additional={"tlLogic": frame})) + "\n")

        def ask(memory, **params):
            req = Request("http://%s:%d/api/agent/query" % server.address,
                          data=json.dumps(dict(intent="ops_query", memory=memory, **params)).encode(),
                          headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
            with urlopen(req, timeout=10) as response:
                return json.load(response)

        with local_server(**config) as server:
            first = ask({"new": True, "remember": True}, request_text="实际发了什么？PRIVATE",
                        cross_id=SEND["cross_id"], date=SEND["date"], time="08:00")
            self.assertEqual(first["data"]["status"], "sent")
            self.assertTrue(server._ops_memory.compact_once())
        with local_server(**config) as server:
            topic, = ask({"recall": True})["data"]["topics"]
            self.assertEqual(topic["query_trace_id"], first["meta"]["trace"]["query_trace_id"])
            for plain in (ask({"new": True}, request_text="这轮实际发了什么？"),
                          ask({"new": True, "from": topic["from"]}, request_text="实际发了什么？")):
                self.assertEqual(plain["data"]["status"], "clarify")
            path.unlink()
            cmd = {"new": True, "from": topic["from"]}
            again = ask(cmd, request_text="这轮实际发了什么？")
            self.assertEqual(again["data"]["status"], "file_missing")
            self.assertNotEqual(again["meta"]["trace"]["query_trace_id"], topic["query_trace_id"])
            self.assertNotIn("conversation_id", json.dumps(again["meta"]["trace"]))
            meta = again["meta"]["memory"]
            self.assertEqual(meta["from"], topic["from"])
            cid = topic["from"]["conversation_id"]
            self.assertNotEqual(meta["conversation_id"], cid)
            self.assertEqual(ask(dict(conversation_id=cid, after_turn=1, delete=True))["data"]["status"], "deleted")
            self.assertFalse(ask({"recall": True})["data"]["topics"])
            self.assertEqual(ask(cmd, request_text="这轮实际发了什么？")["meta"]["memory"]["state"], "not_found")
            self.assertNotIn(token.encode(), self.db.read_bytes())
            self.assertNotIn(b"PRIVATE", self.db.read_bytes())
