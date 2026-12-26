"""本机单用户总控的会话绑定。只验证会话访问，不改变交通服务的接口权限。"""

from contextlib import closing
from hashlib import sha256
from importlib import import_module
import logging
import os
from pathlib import Path
import re
from secrets import compare_digest

from agents.ops_memory import OpsMemory
from app import paths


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


def dev_session(http_host: str):
    """仅显式指定独立目录时接入常驻进程。无绑定时禁止需要人工确认的查询。"""
    directory = os.environ.get("AITC_OPS_MEMORY_DIR")
    if not directory:
        return None, None
    try:
        root = Path(directory)
        if http_host != "127.0.0.1":
            raise ValueError("需要本机监听")
        if not root.is_absolute() or root.is_symlink() or not root.is_dir():
            raise ValueError("需要独立目录")
        info = root.stat()
        db = root / "sessions.sqlite3"
        if os.name != "posix" or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("需要私有目录和独立会话库")
        if db.is_symlink() or (db.exists() and db.stat().st_nlink != 1):
            raise ValueError("需要独立会话库")
        return local_session(
            archive=Path(os.getenv("AITC_DIAGNOSTIC_LOG_DIR", paths.DATA_ROOT)),
            db=db,
            ttl_seconds=int(os.environ.get("AITC_OPS_MEMORY_TTL_SECONDS", "")),
            token_env="AITC_OPS_MEMORY_TOKEN",
        )
    except (OSError, ValueError, OverflowError, RuntimeError):
        # 不将环境变量、路径或数据库异常原文写入服务日志。
        logging.getLogger(__name__).warning("本机会话配置或存储不可用，需人工确认的调查将暂停")
        return None, None
