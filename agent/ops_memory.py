"""只读总控的本机会话记忆。业务答案必须重新查证，摘要从不参与配时。"""

from contextlib import closing, contextmanager
from hashlib import sha256
from importlib import import_module
import json
import logging
import math
from pathlib import Path
import re
from threading import Condition, Lock, Thread
from time import monotonic, time
from uuid import uuid4


class OpsMemoryError(Exception):
    """调用方只应返回异常类别，不得暴露数据库路径或会话信息。"""


class MemoryNotFound(OpsMemoryError):
    """不存在、已过期或作用域不符，外部表现相同。"""


class MemoryConflict(OpsMemoryError):
    """旧页面或并发请求的轮次已经失效。"""


class ApprovalExpired(OpsMemoryError):
    """会话仍有效，但该计划需要重新生成。"""


class MemoryUnavailable(OpsMemoryError):
    """仅影响会话功能，不阻塞具备完整参数的独立查证。"""


_APPROVAL_TTL = 300  # 人工等待最多 5 分钟，且不能超过宿主会话有效期。
_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    scope BLOB NOT NULL, id TEXT NOT NULL, head INTEGER NOT NULL,
    last_active REAL NOT NULL, expires_at REAL NOT NULL, PRIMARY KEY(scope, id)
);
CREATE INDEX IF NOT EXISTS expires ON conversations(expires_at);
CREATE TABLE IF NOT EXISTS remembered (
    scope BLOB NOT NULL, id TEXT NOT NULL, PRIMARY KEY(scope, id),
    FOREIGN KEY(scope,id) REFERENCES conversations(scope,id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS turns (
    scope BLOB NOT NULL, id TEXT NOT NULL, turn INTEGER NOT NULL,
    record TEXT NOT NULL CHECK(length(record)<=4096),
    PRIMARY KEY(scope, id, turn),
    FOREIGN KEY(scope,id) REFERENCES conversations(scope,id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS investigations (
    scope BLOB NOT NULL, id TEXT NOT NULL, turn INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('draft','proposal')),
    plan TEXT NOT NULL CHECK(length(plan)<=16384),
    expires_at REAL NOT NULL, PRIMARY KEY(scope,id),
    FOREIGN KEY(scope,id,turn) REFERENCES turns(scope,id,turn) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS digests (
    scope BLOB NOT NULL, id TEXT NOT NULL, through_turn INTEGER NOT NULL,
    version INTEGER NOT NULL, topics TEXT NOT NULL,
    PRIMARY KEY(scope, id),
    FOREIGN KEY(scope,id) REFERENCES conversations(scope,id) ON DELETE CASCADE
);
"""
_DIGEST_JOIN = (
    " FROM conversations c LEFT JOIN digests d "
    "ON c.scope=d.scope AND c.id=d.id AND d.version=? "
)
_RECALL_JOIN = _DIGEST_JOIN + "JOIN remembered r ON c.scope=r.scope AND c.id=r.id "
_LEARNING = "query_learning_evidence"
_ID = r"[a-zA-Z0-9_-]{1,128}"
_TIME = r"(?:[01][0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9])?"
_FIELDS = {
    "scope_ref": r"[a-f0-9]{64}",
    "cross_id": r"[0-9]{1,16}",
    "date": r"[0-9]{4}-[0-9]{2}-[0-9]{2}",
    "archive_end": r"[0-9]{4}-[0-9]{2}-[0-9]{2}",
    "time": _TIME,
    "send_time": _TIME,
    "batch_id": _ID,
    "review_id": r"(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}",
    "observation_id": r"[a-f0-9]{32}|[0-9]{4}-[0-9]{2}-[0-9]{2}_flow\.txt#L[1-9][0-9]{0,11}",
    "query_trace_id": r"[a-f0-9]{32}",
    "decision_trace_id": _ID,
    "time_field": r"AITC_SYS_TS|AITC_SOCKET_SENT_AT_MS|received_at|ts",
    "kind": r"flow|queue|stage|heartbeat|online|latest|extend|overflow_warning|radar|radar_event|boyan",
    "tool": (
        r"query_(?:round_send|round_green_wave|latest_report|latest_plan|latest_send|flow_passages|"
        r"flow_membership|learning_evidence)|diagnose_round"
    ),
    "source": (r"send|decision|candidate|warehouse|flow|extend|queue|replay|datahub|"
               r"runtime_history|archive|platform|learning"),
    "status": (
        r"sent|located|published|latest|ambiguous|matched|partial|no_match|missing_evidence|"
        r"file_missing|parse_failed|read_failed|included|excluded|unknown|unavailable|clarify|failed|ok|missing|error|"
        r"confirmation_required|cancelled"
    ),
}
# 仅保存 ASCII 结构字段，每轮上限 4096 字节，每次最多 128 KiB。
_CHUNK = 32
_VERSION = 2  # 旧摘要没有查询截止点。按现有进度机制从原轮次重建后才允许召回。
_TOPICS = 16


def pending_fields(pending):
    """待补条件只保留结构化字段。部分字段不合法时不续查，避免丢掉限制条件。"""
    allowed = {"tool", "cross_id", "date", "time", "batch_id", "observation_id", "kind"}
    if not isinstance(pending, dict) or "tool" not in pending:
        return {}
    if pending["tool"] == _LEARNING:
        allowed = {"tool", "cross_id", "date", "batch_id", "review_id"}
    if pending["tool"] == "query_flow_passages":
        allowed.add("archive_end")
    fields = {k: v for k, v in pending.items() if k in allowed and isinstance(v, str)
              and re.fullmatch(_FIELDS[k], v)}
    if (pending.get("all_roads") is True and fields.get("tool") in ("query_flow_passages", _LEARNING)
            and "cross_id" not in pending):
        fields["all_roads"] = True
    return fields if fields == pending else {}


def resume_fields(raw):
    """整组验证短期待查项。只允许能按同一配时批次重新取证的工具。"""
    if not isinstance(raw, dict) or raw.keys() != {"cross_id", "date", "time", "batch_id", "tools"}:
        return None
    tools = raw["tools"]
    allowed = {_LEARNING, "query_round_send", "query_round_green_wave", "diagnose_round"}
    if (not isinstance(tools, list) or not 1 <= len(tools) <= len(allowed)
            or not all(isinstance(t, str) and t in allowed for t in tools) or len(set(tools)) != len(tools)):
        return None
    if all(isinstance(raw[k], str) and re.fullmatch(_FIELDS[k], raw[k]) for k in raw.keys() - {"tools"}):
        return raw


def _record(raw, head):
    """仅接受工具的结构化摘要。拒绝自由文本、嵌套报文、推理和调用参数。"""
    clean = {
        key: raw[key] for key, pattern in _FIELDS.items()
        if isinstance(raw.get(key), str) and re.fullmatch(pattern, raw[key])
    }
    # 学习查询中的批次及复核任务是筛选条件，只能在同用途下沿用。
    if clean.get("tool") != _LEARNING:
        clean.pop("review_id", None)
        # 缺绿波记录时仍可有唯一的已核验决策，追问可沿用其批次。
        linked_wave = (clean.get("tool") == "query_round_green_wave" and clean.get("status") == "missing_evidence"
                       and clean.get("decision_trace_id"))
        if not linked_wave and clean.get("status") not in {"sent", "located", "published", "included", "excluded"}:
            clean.pop("batch_id", None)
    cutoff = raw.get("cutoff")
    if (clean.get("tool") in ("query_latest_report", "query_latest_send", "diagnose_round",
                              "query_round_green_wave", _LEARNING) and clean.get("cross_id")
            # 部分缺档仍有已确认的请求范围。只有上面核实的成功记录才可携带批次。
            and clean.get("status") in ("latest", "sent", "located", "ok", "no_match", "partial", "file_missing",
                                        "missing_evidence", "read_failed", "parse_failed")
            and isinstance(cutoff, dict) and cutoff.keys() == {"date", "time"}
            and all(isinstance(v, str) and re.fullmatch(_FIELDS[k], v) for k, v in cutoff.items())):
        clean["cutoff"] = cutoff
    anchor = raw.get("round_anchor")
    if (isinstance(anchor, dict) and anchor.keys() == {"cross_id", "date", "time", "batch_id"}
            and all(isinstance(v, str) and re.fullmatch(_FIELDS[k], v) for k, v in anchor.items())
            and all(clean.get(k) == anchor[k] for k in ("cross_id", "date"))
            and clean.get("batch_id", anchor["batch_id"]) == anchor["batch_id"]):
        clean["round_anchor"] = anchor
    if resume := resume_fields(raw.get("resume")):
        clean["resume"] = resume
    if clean.get("status") == "clarify" and (pending := pending_fields(raw.get("pending"))):
        clean["pending"] = pending
    if type(raw.get("supersedes")) is int and 0 < raw["supersedes"] <= head:
        clean["supersedes"] = raw["supersedes"]
    if clean.get("status") in {"ambiguous", "clarify"} and isinstance(raw.get("alternatives"), list):
        choices = []
        for item in raw["alternatives"][:12]:
            if isinstance(item, str) and re.fullmatch(_ID, item):
                choices.append(item)
            elif isinstance(item, dict):
                part = {
                    k: item[k] for k in ("batch_id", "time")
                    if isinstance(item.get(k), str) and re.fullmatch(_FIELDS[k], item[k])
                }
                if part:
                    choices.append(part)
        if choices:
            clean["alternatives"] = choices
    return clean


def _summarize(topics, rows):
    """同一主题保留最新证据引用。状态冲突并列，明确更正才撤换旧轮次。"""
    def key(item):
        # 两个不同的截止点可能命中同一条发送，二者是不同的查证条件。
        return tuple(item.get(k) for k in (
            "cross_id", "date", "time", "cutoff", "tool", "batch_id", "review_id", "kind", "observation_id", "status"
        ))

    for number, encoded in rows:
        item = json.loads(encoded)
        if item.get("status") in {"confirmation_required", "cancelled"}:
            continue  # 确认操作不能形成已核实的查询主题。
        item.pop("alternatives", None)
        item.pop("resume", None)
        item.pop("round_anchor", None)  # 仅供当前会话续查，不随主题跨会话召回。
        item.pop("pending", None)  # 待补条件只供紧接着的一轮使用，不作为已核实的事实。
        item["turn"] = number
        item["unresolved"] = item.get("status") not in {
            "sent", "located", "published", "latest", "matched", "included", "excluded", "no_match", "ok"
        }
        topics = [
            old for old in topics
            if old["turn"] != item.get("supersedes") and key(old) != key(item)
        ]
        topics.append(item)
    return topics[-_TOPICS:]


def _scope(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 512:
        raise MemoryNotFound()
    return sha256(value.encode()).digest()


def _recall_topics(encoded, *, internal=False):
    """跨会话仅传递已整理的单口定位条件，排除补问、歧义、原始行号和历史结论。"""
    keys = ("tool", "cross_id", "date", "time", "cutoff", "send_time", "batch_id", "review_id", "kind",
            "query_trace_id", "source")
    if internal:
        keys += ("scope_ref",)  # 再次规划时校验来源和修订，不向客户端暴露内部摘要。
    for item in reversed(json.loads(encoded)):
        if item["unresolved"] or item.get("status") == "no_match" or not item.get("cross_id"):
            continue
        yield item["turn"], {k: item[k] for k in keys if k in item}


def _plan_id(key, turn, encoded):
    """ID 绑定服务端存储的原计划和可信会话。数据库内容变化后，旧 ID 不再匹配。"""
    owner, cid = key
    return sha256(owner + f"{cid}:{turn}:{encoded}".encode()).hexdigest()[:32]


class _Session:
    def __init__(self, store, key, head, previous, *, remember=False, source=None):
        self._remember = remember
        self._source = source
        self._store = store
        self._key = key
        self._head = head
        self.previous = previous
        self.confirmed = self.pending = self.approval = None
        self.approved_until = None

    def append(self, record, *, proposal=None, pending=None):
        if self._store is None:
            raise MemoryConflict()
        self.approval = self._store._append(
            self._key, self._head, record, self._remember, self._source, proposal, pending
        )
        self._store = None
        return {"conversation_id": self._key[1], "turn": self._head + 1, "state": "saved"}


class OpsMemory:
    """单实例本地会话。只有宿主能提供可信的 scope 和保留期。"""

    def __init__(self, path, *, ttl_seconds, idle_seconds=60, clock=time):
        for value in (ttl_seconds, idle_seconds):
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError("会话保留时间和空闲时间必须为正数")
        self.path = Path(path)
        self._ttl = ttl_seconds
        self._idle = idle_seconds
        self._clock = clock
        self._condition = Condition()
        self._db_lock = Lock()
        self._active = self._epoch = 0
        self._ready = self._stopping = False
        self._last = monotonic()
        self._worker = None

    @contextmanager
    def _db(self, *, write=False):
        try:
            # 显式走 Python 导入语义，模块不可用时编译版也抛出 ImportError。
            sqlite3 = import_module("sqlite3")
        except ImportError:
            raise MemoryUnavailable() from None
        # 回滚日志模式下提交也可能阻塞读。只串行化短事务，工具查询和整理计算均在锁外。
        if not self._db_lock.acquire(timeout=0.15):
            raise MemoryUnavailable()
        try:
            if not self._ready:
                self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with closing(sqlite3.connect(self.path, timeout=0.15)) as db, db:
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("PRAGMA secure_delete=ON")
                if not self._ready:
                    db.executescript(_SCHEMA)
                    self._ready = True
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        except (sqlite3.Error, OSError, json.JSONDecodeError):
            raise MemoryUnavailable() from None
        finally:
            self._db_lock.release()

    def _check(self, db, key, after_turn=None):
        row = db.execute(
            "SELECT head FROM conversations WHERE scope=? AND id=? AND expires_at>?",
            (*key, self._clock()),
        ).fetchone()
        if not row:
            raise MemoryNotFound()
        if type(after_turn) is not int or row[0] != after_turn:
            raise MemoryConflict()

    def _investigation(self, db, session, approval):
        key, turn = session._key, session._head
        row = db.execute(
            "SELECT kind,plan,expires_at FROM investigations WHERE scope=? AND id=? AND turn=?",
            (*key, turn),
        ).fetchone()
        if not row or row[0] != "proposal":
            if approval:
                raise MemoryConflict()
            if row and row[2] > self._clock():
                session.pending = json.loads(row[1])
            return
        _, plan, expires_at = row
        if expires_at <= self._clock():
            if approval:
                raise ApprovalExpired()
            return
        if not approval or approval["version"] != turn or approval["plan_id"] != _plan_id(key, turn, plan):
            raise MemoryConflict()
        # 在 BEGIN IMMEDIATE 内校验并消费，只在事务提交后才运行工具。崩溃后也不能再兑换。
        db.execute("DELETE FROM investigations WHERE scope=? AND id=?", key)
        if approval["action"] == "confirm":
            # 有效确认算一次会话活动。工具计算不应消耗人工等待剩余的最后几秒。
            now = self._clock()
            db.execute("UPDATE conversations SET last_active=?,expires_at=? WHERE scope=? AND id=?",
                       (now, now + self._ttl, *key))
            session.confirmed = json.loads(plan)
            # 会话续期只保证能交付已执行的结果，不能延长本次查询授权。
            session.approved_until = monotonic() + (expires_at - now)

    @contextmanager
    def query(self, scope, conversation_id=None, after_turn=None, *, remember=False, source=None,
              planning=False, approval=None):
        """整个工具调用期间释放 SQLite 连接，提交时重新核对 TTL 和轮次。"""
        owner = _scope(scope)
        with self._condition:
            self._active += 1
            self._epoch += 1
        try:
            if conversation_id is None and after_turn is None:
                if approval:
                    raise MemoryConflict()
                previous = {}
                if source:
                    with self._db() as db:
                        previous = self._source_topic(db, owner, source)
                session = _Session(self, (owner, uuid4().hex), 0, previous, remember=remember, source=source)
            else:
                key = (owner, conversation_id)
                with self._db(write=bool(approval)) as db:
                    self._check(db, key, after_turn)
                    row = db.execute(
                        "SELECT record FROM turns WHERE scope=? AND id=? AND turn=?",
                        (*key, after_turn),
                    ).fetchone()
                    if not row:
                        raise MemoryNotFound()
                    session = _Session(self, key, after_turn, json.loads(row[0]))
                    if planning or approval:
                        self._investigation(db, session, approval)
            try:
                yield session
            finally:
                session._store = None
        finally:
            with self._condition:
                self._active -= 1
                self._last = monotonic()
                self._condition.notify_all()

    def _append(self, key, head, raw, remember, source, proposal, pending):
        encoded = json.dumps(_record(raw, head))
        with self._db(write=True) as db:
            now = self._clock()
            if head:
                self._check(db, key, head)
                db.execute(
                    "UPDATE conversations SET head=?,last_active=?,expires_at=? WHERE scope=? AND id=?",
                    (head + 1, now, now + self._ttl, *key),
                )
            else:
                if source:
                    # 查证期间来源可能被删除、续写或过期，不能据此创建新会话。
                    self._source_topic(db, key[0], source)
                db.execute("INSERT INTO conversations VALUES(?,?,?,?,?)", (*key, 1, now, now + self._ttl))
                if remember:
                    db.execute("INSERT INTO remembered VALUES(?,?)", key)
            turn = head + 1
            db.execute("INSERT INTO turns VALUES(?,?,?,?)", (*key, turn, encoded))
            # 只保留当前轮的结构化草稿或待确认计划，与普通记忆、摘要及跨会话召回隔离。
            if head:
                db.execute("DELETE FROM investigations WHERE scope=? AND id=?", key)
            plan = proposal if proposal is not None else pending
            if plan is not None:
                payload = json.dumps(plan, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                kind = "proposal" if proposal is not None else "draft"
                expires = now + (min(_APPROVAL_TTL, self._ttl) if proposal is not None else self._ttl)
                db.execute("INSERT INTO investigations VALUES(?,?,?,?,?,?)", (*key, turn, kind, payload, expires))
                if proposal is not None:
                    return {"plan_id": _plan_id(key, turn, payload), "version": turn, "expires_at": expires}

    def recall(self, scope):
        """只读近期显式授权的会话，不刷新来源的保留期。整理未完成时不返回旧快照。"""
        owner = _scope(scope)
        with self._db() as db:
            rows = db.execute(
                "SELECT c.id,head,expires_at,through_turn,topics" + _RECALL_JOIN
                + "WHERE c.scope=? AND expires_at>? ORDER BY last_active DESC,c.rowid DESC LIMIT ?",
                (_VERSION, owner, self._clock(), _TOPICS),
            ).fetchall()
            topics = []
            pending = False
            for cid, head, expires, through, encoded in rows:
                if through != head:
                    pending = True
                    continue
                if len(topics) == _TOPICS:
                    continue
                for turn, item in _recall_topics(encoded):
                    ref = dict(conversation_id=cid, after_turn=head, turn=turn)
                    topics.append({**item, "from": ref, "expires_at": expires})
                    if len(topics) == _TOPICS:
                        break
            return {"topics": topics, "pending": pending}

    def _source_topic(self, db, owner, source):
        row = db.execute(
            "SELECT head,through_turn,topics" + _RECALL_JOIN
            + "WHERE c.scope=? AND c.id=? AND expires_at>?",
            (_VERSION, owner, source["conversation_id"], self._clock()),
        ).fetchone()
        if not row:
            raise MemoryNotFound()
        head, through, encoded = row
        if head != source["after_turn"]:
            raise MemoryConflict()
        if head == through:
            for turn, item in _recall_topics(encoded, internal=True):
                if turn == source["turn"]:
                    return item
        raise MemoryNotFound()

    def delete(self, scope, conversation_id, after_turn):
        key = (_scope(scope), conversation_id)
        with self._db(write=True) as db:
            self._check(db, key, after_turn)
            db.execute("DELETE FROM conversations WHERE scope=? AND id=?", key)
        return True

    def digest(self, scope, conversation_id, after_turn=None):
        """只返回当前规则已经整理的内容，未整理轮次由调用方按进度标识。"""
        owner = _scope(scope)
        with self._db() as db:
            row = db.execute(
                "SELECT through_turn,topics,head" + _DIGEST_JOIN
                + "WHERE c.scope=? AND c.id=? AND c.expires_at>?",
                (_VERSION, owner, conversation_id, self._clock()),
            ).fetchone()
            if not row:
                raise MemoryNotFound()
            if after_turn is not None and (type(after_turn) is not int or row[2] != after_turn):
                raise MemoryConflict()
            return {"version": _VERSION, "through_turn": row[0] or 0, "topics": json.loads(row[1] or "[]")}

    def compact_once(self):
        """处理一小段积压。整个整理过程不持有查询名额或长事务。"""
        with self._condition:
            if self._active or self._stopping or not self.path.is_file():
                return False
            epoch = self._epoch
        with self._db(write=True) as db:
            now = self._clock()
            removed = db.execute(
                "DELETE FROM conversations WHERE rowid IN "
                "(SELECT rowid FROM conversations WHERE expires_at<=? LIMIT ?)",
                (now, _CHUNK),
            ).rowcount
            row = db.execute(
                "SELECT c.scope,c.id,head,COALESCE(through_turn,0),topics" + _DIGEST_JOIN
                + "WHERE expires_at>? AND head>COALESCE(through_turn,0) ORDER BY last_active LIMIT 1",
                (_VERSION, now),
            ).fetchone()
            if not row:
                return removed > 0
            owner, cid, head, previous, encoded = row
            records = db.execute(
                "SELECT turn,record FROM turns WHERE scope=? AND id=? AND turn>? ORDER BY turn LIMIT ?",
                (owner, cid, previous, _CHUNK),
            ).fetchall()
            if not records or records[0][0] != previous + 1 or records[-1][0] != previous + len(records):
                raise MemoryUnavailable()
            topics = json.loads(encoded or "[]")
        topics = _summarize(topics, records)
        with self._condition:
            if self._stopping or epoch != self._epoch:
                return False
        with self._db(write=True) as db:
            current = db.execute(
                "SELECT head,COALESCE(through_turn,0)" + _DIGEST_JOIN
                + "WHERE c.scope=? AND c.id=? AND expires_at>?",
                (_VERSION, owner, cid, self._clock()),
            ).fetchone()
            if current != (head, previous):
                return False
            db.execute(
                "INSERT OR REPLACE INTO digests VALUES(?,?,?,?,?)",
                (owner, cid, records[-1][0], _VERSION, json.dumps(topics)),
            )
        return True

    def _run(self):
        while True:
            with self._condition:
                if self._stopping:
                    return
                delay = self._last + self._idle - monotonic()
                if self._active or delay > 0:
                    self._condition.wait(None if self._active else delay)
                    continue
                epoch = self._epoch
            try:
                if self.compact_once():
                    continue
            except MemoryUnavailable:
                logging.getLogger("agents.ops_memory").warning("本地会话整理暂不可用")
            with self._condition:
                # 整理期间可能已有新查询完成并发过唤醒信号。不能错过这次空闲期。
                if not self._stopping and self._epoch == epoch:
                    self._condition.wait(min(self._ttl, 60))

    def start(self):
        with self._condition:
            if self._worker is None:
                self._stopping = False
                self._last = monotonic()
                self._worker = Thread(target=self._run, name="aitc-ops-memory", daemon=True)
                self._worker.start()

    def close(self):
        with self._condition:
            self._stopping = True
            self._condition.notify_all()
            worker = self._worker
        if worker:
            worker.join()
            self._worker = None
