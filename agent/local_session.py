"""本机单用户总控的会话绑定。只验证会话访问，不改变交通服务的接口权限。"""

from contextlib import closing
from hashlib import sha256
from importlib import import_module
import os
from pathlib import Path
import re
from secrets import compare_digest

from .ops_memory import OpsMemory


def _binding(archive, token_env):
    token = os.environ.get(token_env, "")
    if not re.fullmatch("[a-f0-9]{64}", token) or len(set(token)) < 10:
        raise ValueError(f"请用 secrets.token_hex(32) 为 {token_env} 设置随机令牌")
    expected = sha256(f"Bearer {token}".encode()).digest()
    scope = sha256(expected + os.fsencode(archive)).hexdigest()

    def authorize(headers):
        fields = headers.get_all("Authorization", [])
        if len(fields) == 1 and compare_digest(sha256(fields[0].encode()).digest(), expected):
            return scope
        return None

    # 只有显式单用户绑定能读取该实例原有的六份聚合统计。
    authorize.legacy_owner = scope
    return authorize


def report_owner(archive: Path, token_env: str) -> str:
    """本机 CLI 只为索引计算报告归属。无需创建会话或启动 HTTP。"""
    scope = _binding(archive.resolve(), token_env).legacy_owner
    return sha256(scope.encode()).hexdigest()


def local_session(*, archive: Path, db: Path, ttl_seconds: int, token_env: str):
    """独立试用进程和常驻开发实例复用同一套作用域、归档和存储校验。"""
    archive, db = archive.resolve(), db.resolve()
    authorize = _binding(archive, token_env)
    if not archive.is_dir():
        raise ValueError("请指定现有的归档目录")
    if db.is_relative_to(archive) or db.suffix not in {".sqlite3", ".db"} or (db.exists() and not db.is_file()):
        raise ValueError("会话库须是归档目录以外的独立 .sqlite3 或 .db 文件")
    try:
        sqlite3 = import_module("sqlite3")
    except ImportError:
        raise ValueError("本机会话试用需要 Python SQLite 支持") from None
    if db.exists():
        try:
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=0.15)) as con:
                tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        except sqlite3.Error:
            raise ValueError("不能读取本机会话库") from None
        base = {"conversations", "turns", "digests"}
        if tables and not base <= tables <= base | {"remembered", "investigations"}:
            raise ValueError("禁止将其他数据库用作会话库")
    return OpsMemory(db, ttl_seconds=ttl_seconds), authorize
