"""整包宿主的可选会话装配。保留旧调用入口和 runtime.ops_session 日志名。"""

import logging
import os
from pathlib import Path

# 保留原有直接导入入口，独立进程与常驻服务使用同一份会话规则。
from agent.local_session import OpsMemory, _binding, local_session
from app import paths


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
