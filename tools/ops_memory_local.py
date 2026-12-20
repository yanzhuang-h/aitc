"""在独立进程中试用单用户会话。仅开放本机的只读 ops_query。"""

import argparse
from contextlib import closing, contextmanager
from hashlib import sha256
import os
from pathlib import Path
import re
from secrets import compare_digest
from threading import Event

from agents.ops_memory import OpsMemory
from runtime.http_server import HttpRuntimeServer


class _LocalQueries(HttpRuntimeServer):
    def _build_handler(self):
        authorize = self._session_scope

        class LocalHandler(super()._build_handler()):
            def parse_request(self):
                if not super().parse_request():
                    return False
                # 原服务接受任意路径上报数据。必须在分派之前拒绝其他方法和路径。
                if self.command != "POST" or self.path != "/api/agent/query":
                    self._send_json(404, {"error": "本地只开放 POST /api/agent/query"})
                    return False
                if authorize(self.headers) is None:
                    self._send_json(401, {"error": "需要有效的本机令牌"})
                    return False
                lengths = self.headers.get_all("Content-Length", [])
                if (
                    "Transfer-Encoding" in self.headers or len(lengths) != 1
                    or not re.fullmatch("[0-9]{1,5}", lengths[0])
                    or not 1 <= int(lengths[0]) <= 65536
                ):
                    self._send_json(400, {"error": "请提交不超过 64 KiB 的 JSON 请求"})
                    return False
                return True

            def _read_json_body(self):
                try:
                    return super()._read_json_body()
                except (UnicodeDecodeError, RecursionError):
                    self._send_json(400, {"error": "请求不是有效的 UTF-8 JSON"})

            def _post_body(self, path, body):
                if not isinstance(body, dict) or body.get("intent") != "ops_query":
                    self._send_json(400, {"error": "本地只支持 ops_query"})
                    return
                self._handle_ops_query(body)

            def log_message(self, format, *args):
                pass  # 不记录被拒请求的路径、凭据或原文。

        return LocalHandler


def _binding(archive):
    token = os.environ.get("AITC_OPS_LOCAL_TOKEN", "")
    if not re.fullmatch("[a-f0-9]{64}", token) or len(set(token)) < 10:
        raise ValueError("请用 secrets.token_hex(32) 为 AITC_OPS_LOCAL_TOKEN 设置随机令牌")
    expected = sha256(f"Bearer {token}".encode()).digest()
    scope = sha256(expected + os.fsencode(archive)).hexdigest()

    def authorize(headers):
        fields = headers.get_all("Authorization", [])
        if len(fields) == 1 and compare_digest(sha256(fields[0].encode()).digest(), expected):
            return scope
        return None

    return authorize


@contextmanager
def local_server(*, archive: Path, db: Path, ttl_seconds: int, port: int = 18089):
    """仅供本机独立进程使用，进程环境绑定一个归档和一个用户。"""
    archive, db = archive.resolve(), db.resolve()
    authorize = _binding(archive)
    if not archive.is_dir():
        raise ValueError("请指定现有的归档目录")
    if db.is_relative_to(archive) or db.suffix not in {".sqlite3", ".db"} or db.is_dir():
        raise ValueError("会话库须是归档目录以外的独立 .sqlite3 或 .db 文件")
    try:
        import sqlite3
    except ImportError:
        raise ValueError("本机会话试用需要 Python SQLite 支持") from None
    if db.exists():
        try:
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as con:
                tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        except sqlite3.Error:
            raise ValueError("不能读取本机会话库") from None
        if tables and tables != {"conversations", "turns", "digests"}:
            raise ValueError("禁止将其他数据库用作会话库")
    if not 0 <= port <= 65535:
        raise ValueError("端口无效")
    memory = OpsMemory(db, ttl_seconds=ttl_seconds)
    settings = {
        "AITC_DIAGNOSTIC_LOG_DIR": str(archive),
        "AITC_OPS_FALLBACK_MODEL": "",
        "LANGFUSE_PUBLIC_KEY": "",
        "LANGSMITH_TRACING": "false",
        "LANGCHAIN_TRACING_V2": "false",
        "LANGCHAIN_TRACING": "false",
    }
    previous = {key: os.environ.get(key) for key in settings}
    os.environ.update(settings)
    try:
        server = _LocalQueries(
            host="127.0.0.1", port=port, ingestor=None, config_service=None, query_service=None,
            ops_memory=memory, session_scope=authorize,
        )
        try:
            server.start()
            yield server
        finally:
            server.stop()
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--ttl-seconds", type=int, required=True)
    parser.add_argument("--port", type=int, default=18089)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        with local_server(**vars(args)) as server:
            print("仅本机可用 http://%s:%s/api/agent/query" % server.address, flush=True)
            Event().wait()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
