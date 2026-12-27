"""会话记忆存储及空闲整理。只用临时库，不启动交通控制或模型。"""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Thread
import unittest
from unittest.mock import patch

from agents import ops_memory
from agents.ops_memory import MemoryConflict, MemoryNotFound, MemoryUnavailable, OpsMemory


SCOPE = "sample-trusted-context"
TURN = {
    "tool": "query_round_send", "cross_id": "1700035", "date": "2026-11-25",
    "time": "08:00:14", "status": "sent", "batch_id": "B1",
    "query_trace_id": "a" * 32, "source": "send", "time_field": "AITC_SYS_TS",
}


class OpsMemoryStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "separate" / "ops.db"
        self.now = 100
        self.store = OpsMemory(self.path, ttl_seconds=10, idle_seconds=.03, clock=lambda: self.now)
        self.addCleanup(self.store.close)

    def append(self, cid=None, head=None, **fields):
        with self.store.query(SCOPE, cid, head) as session:
            return session.append(TURN | fields)["conversation_id"]

    def test_resume_rejects_untrusted_tools_and_extra_filters(self):
        scope = dict(cross_id="1700035", date="2026-11-25", time="08:00:14", batch_id="B1")
        for invalid in ({"tools": ["diagnose_round", "change_config"]},
                        {"tools": ["query_latest_report"]},
                        {"tools": ["diagnose_round", "diagnose_round"]},
                        {"tools": ["diagnose_round"], "payload": "raw"},
                        {"tools": ["diagnose_round"], "date": "today"},
                        {"tools": [{}]}):
            cid = self.append(resume={**scope, **invalid})
            with self.store.query(SCOPE, cid, 1) as session:
                self.assertNotIn("resume", session.previous)

    def test_config_and_unused_store_are_inert(self):
        for ttl in (None, 0, -1, True, float("inf"), float("nan")):
            with self.assertRaises(ValueError):
                OpsMemory(self.path, ttl_seconds=ttl)
        with self.assertRaises(MemoryNotFound), self.store.query(" "):
            self.fail()
        with self.store.query(SCOPE) as session:
            self.assertEqual(session.previous, {})
        with self.assertRaises(MemoryConflict):
            session.append(TURN)
        self.store.start()
        self.store.close()
        self.assertFalse(self.path.parent.exists())

    def test_missing_sqlite_treated_as_unavailable(self):
        with patch.dict(sys.modules, {"sqlite3": None}), self.assertRaises(MemoryUnavailable):
            self.append()
        self.assertFalse(self.path.exists())

    def test_scope_isolation_no_raw_content_and_restart(self):
        cid = self.append(
            request_text="SECRET_QUESTION", summary="SECRET_ANSWER", source="/root/SECRET",
            args={"plate": "SECRET_PLATE"}, observation_id="SECRET_FLOW", kind="SECRET_KIND",
            alternatives=["SECRET_LIST"],
        )
        other = OpsMemory(self.path, ttl_seconds=10, clock=lambda: self.now)
        for scope, key in [("other", cid), (SCOPE, "f" * 32)]:
            with self.assertRaises(MemoryNotFound), other.query(scope, key, 1):
                self.fail()
            with self.assertRaises(MemoryNotFound):
                other.delete(scope, key, 1)
            with self.assertRaises(MemoryNotFound):
                other.digest(scope, key)
        with other.query(SCOPE, cid, 1) as conversation:
            self.assertEqual(conversation.previous, {k: v for k, v in TURN.items() if k != "source"})
            state = conversation.append({"tool": "query_round_send", "status": "ambiguous",
                                         "alternatives": ["A", "B", {"batch_id": "C", "args": "SECRET"}]})
            self.assertEqual(state, {"conversation_id": cid, "turn": 2, "state": "saved"})
        with self.store.query(SCOPE, cid, 2) as conversation:
            self.assertEqual(conversation.previous["alternatives"], ["A", "B", {"batch_id": "C"}])
        self.assertTrue(other.compact_once())
        self.assertNotIn(b"SECRET", self.path.read_bytes())
        self.assertNotIn(SCOPE.encode(), self.path.read_bytes())

    def test_only_one_concurrent_append_and_stale_delete_rejected(self):
        cid = self.append()
        barrier = Barrier(2, timeout=3)
        results = []

        def write():
            with self.store.query(SCOPE, cid, 1) as session:
                barrier.wait()
                try:
                    results.append(session.append(TURN)["turn"])
                except MemoryConflict:
                    results.append("conflict")

        writers = [Thread(target=write) for _ in range(2)]
        for writer in writers:
            writer.start()
        for writer in writers:
            writer.join(4)
        self.assertCountEqual(results, [2, "conflict"])
        with self.assertRaises(MemoryConflict), self.store.query(SCOPE, cid, 1):
            self.fail()
        with self.assertRaises(MemoryConflict):
            self.store.delete(SCOPE, cid, 1)
        with self.assertRaises(MemoryConflict):
            self.store.digest(SCOPE, cid, 1)
        self.assertEqual(self.store.digest(SCOPE, cid, 2)["topics"], [])

    def test_independent_sessions_can_query_concurrently_and_commit_separately(self):
        # 此例检查四个工具同时等待时无连接占锁，不以宿主盘的 fsync 延迟判并发。
        # 保留真实 SQLite 文件、独立连接和原始锁超时。另有两个明确的慢写降级反例。
        if sys.platform.startswith("linux") and Path("/dev/shm").is_dir():
            try:
                tmp = TemporaryDirectory(dir="/dev/shm")
            except OSError:
                pass  # 只读沙箱仍用 setUp 创建的专用临时目录
            else:
                self.addCleanup(tmp.cleanup)
                self.store.path = Path(tmp.name) / "separate" / "ops.db"
        barrier = Barrier(4, timeout=3)

        def session(owner):
            with self.store.query(owner) as query:
                cid = query.append(TURN | {"cross_id": owner})["conversation_id"]
            for head in range(1, 6):
                with self.store.query(owner, cid, head) as query:
                    # 所有查询已拿到上轮记录，任何一个都不应在等待工具时占用数据库锁。
                    barrier.wait()
                    self.assertEqual(query.previous["cross_id"], owner)
                    query.append(TURN | {"cross_id": owner})
            return cid

        with ThreadPoolExecutor(4) as pool:
            ids = list(pool.map(session, ("1", "2", "3", "4")))
        self.assertEqual(len(set(ids)), 4)
        for owner, cid in zip(("1", "2", "3", "4"), ids, strict=True):
            with self.store.query(owner, cid, 6) as query:
                self.assertEqual(query.previous["cross_id"], owner)

    def test_slow_writer_does_not_commit_a_partial_conversation(self):
        cid = self.append()
        with self.store.query(SCOPE, cid, 1) as current:
            # 模拟另一事务尚占用进程锁。直接触发线上超时，避免依赖磁盘抖动。
            with self.store._db_lock, self.assertRaises(MemoryUnavailable):
                current.append(TURN | {"cross_id": "1700125"})
        with self.store.query(SCOPE, cid, 1) as retry:
            self.assertEqual(retry.previous["cross_id"], TURN["cross_id"])
            retry.append(TURN | {"cross_id": "1700125"})
        with self.store.query(SCOPE, cid, 2) as saved:
            self.assertEqual(saved.previous["cross_id"], "1700125")

    def test_expiry_and_erase_do_not_resurrect_inflight_turns(self):
        cid = self.append()
        second = self.append()
        self.assertTrue(self.store.compact_once())
        with self.store.query(SCOPE, cid, 1) as session:
            self.assertTrue(self.store.delete(SCOPE, cid, 1))
            with self.assertRaises(MemoryNotFound):
                session.append(TURN)
        with self.store.query(SCOPE, second, 1) as session:
            self.now += 10
            with self.assertRaises(MemoryNotFound):
                session.append(TURN)
        for conversation_id in (cid, second):
            with self.assertRaises(MemoryNotFound):
                self.store.digest(SCOPE, conversation_id)
        self.store.compact_once()
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        for table in ("conversations", "turns", "digests"):
            self.assertEqual(db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0], 0)

    def test_compaction_deduplicates_tracks_unresolved_and_explicit_correction(self):
        cid = self.append()
        self.append(cid, 1, query_trace_id="b" * 32)
        self.append(cid, 2, tool="diagnose_round", status="missing_evidence")
        self.append(cid, 3, tool="diagnose_round", status="located", supersedes=3)
        self.append(cid, 4, tool="query_flow_membership", status="unknown")
        with patch.object(ops_memory, "_CHUNK", 2):
            for through in (2, 4, 5):
                self.assertTrue(self.store.compact_once())
                self.assertEqual(self.store.digest(SCOPE, cid)["through_turn"], through)
        self.assertFalse(self.store.compact_once())
        topics = self.store.digest(SCOPE, cid)["topics"]
        self.assertEqual([t["turn"] for t in topics], [2, 4, 5])
        self.assertEqual(topics[0]["query_trace_id"], "b" * 32)
        self.assertEqual(topics[1]["supersedes"], 3)
        self.assertEqual([t["unresolved"] for t in topics], [False, False, True])

    def test_rule_change_requires_rebuilding_and_old_digest_cannot_override_progress(self):
        cid = self.append()
        self.assertTrue(self.store.compact_once())
        next_version = ops_memory._VERSION + 1
        with patch.object(ops_memory, "_VERSION", next_version):
            self.assertEqual(self.store.digest(SCOPE, cid)["through_turn"], 0)
            self.assertTrue(self.store.compact_once())
            self.assertEqual(self.store.digest(SCOPE, cid)["through_turn"], 1)
            self.assertEqual(self.store.digest(SCOPE, cid)["version"], next_version)

    def test_concurrent_update_or_delete_discards_old_summary(self):
        summarize = ops_memory._summarize
        cid = self.append()

        def concurrent_change(rows, op):
            def during(topics, records):
                op()
                return summarize(topics, records)

            with patch.object(ops_memory, "_summarize", during):
                self.assertFalse(self.store.compact_once())
            if rows is not None:
                self.assertEqual(self.store.digest(SCOPE, cid)["through_turn"], rows)

        concurrent_change(0, lambda: self.append(cid, 1))
        other = OpsMemory(self.path, ttl_seconds=10, clock=lambda: self.now)
        with self.store.query(SCOPE, cid, 2):
            self.assertFalse(self.store.compact_once())
        with other.query(SCOPE, cid, 2) as pending:
            concurrent_change(0, lambda: pending.append(TURN))
        concurrent_change(None, lambda: self.store.delete(SCOPE, cid, 3))
        with self.assertRaises(MemoryNotFound):
            self.store.digest(SCOPE, cid)

    def test_busy_store_fails_boundedly_and_recovers(self):
        cid = self.append()
        lock = sqlite3.connect(self.path)
        self.addCleanup(lock.close)
        lock.execute("BEGIN IMMEDIATE")
        with self.assertRaises(MemoryUnavailable):
            self.append(cid, 1)
        lock.rollback()
        self.assertEqual(self.append(cid, 1), cid)

    def test_background_recovers_backlog_yields_to_queries_and_stops(self):
        cid = self.append()
        done = Event()
        compact = self.store.compact_once

        def run():
            changed = compact()
            if changed:
                done.set()
            return changed

        with patch.object(self.store, "compact_once", run):
            with self.store.query(SCOPE, cid, 1) as session:
                self.store.start()
                self.store.start()
                self.assertFalse(done.wait(.08))
                session.append(TURN)
            self.assertTrue(done.wait(3))
            self.store.close()
            self.assertEqual(self.store.digest(SCOPE, cid)["through_turn"], 2)
            self.append(cid, 2)
            done.clear()
            self.store.start()
            self.assertTrue(done.wait(3))
            self.assertEqual(self.store.digest(SCOPE, cid)["through_turn"], 3)
