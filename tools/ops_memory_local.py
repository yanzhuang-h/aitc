"""本机只读调查窗口。可显式选择本地或经 SSH 隧道转发的 Qwen，禁止隐式使用云端模型。"""

import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import re
from threading import Event

from runtime.http_server import HttpRuntimeServer
from runtime.ops_session import local_session


class _LocalQueries(HttpRuntimeServer):
    def _build_handler(self):
        authorize = self._session_scope

        class LocalHandler(super()._build_handler()):
            def parse_request(self):
                if not super().parse_request():
                    return False
                # 原服务接受任意路径上报数据。必须在分派之前拒绝其他方法和路径。
                if self.command == "GET" and self.path.partition("?")[0] in ("/ops", "/api/agent/observability"):
                    return True
                if self.command != "POST" or self.path != "/api/agent/query":
                    self._send_json(404, {"error": "本地仅开放只读查询与观测"})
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


@contextmanager
def local_server(*, archive: Path, db: Path, ttl_seconds: int, port: int = 18089, qwen_port=None, legacy=False):
    """仅供本机独立进程使用，进程环境绑定一个归档和一个用户。"""
    archive = archive.resolve()
    memory, authorize = local_session(
        archive=archive, db=db, ttl_seconds=ttl_seconds, token_env="AITC_OPS_LOCAL_TOKEN",
    )
    if not 0 <= port <= 65535:
        raise ValueError("端口无效")
    settings = {
        "AITC_DIAGNOSTIC_LOG_DIR": str(archive),
        "AITC_OPS_FALLBACK_MODEL": "",
        "LANGFUSE_PUBLIC_KEY": "",
        "LANGSMITH_TRACING": "false",
        "LANGCHAIN_TRACING_V2": "false",
        "LANGCHAIN_TRACING": "false",
    }
    from agents.harness import AgentHarness

    gateway = None
    if qwen_port is not None:
        from models import ModelGateway
        from models.openai_compatible import OpenAICompatibleLLMClient
        from models.providers import QwenProvider

        key = os.environ.get("AITC_OPS_QWEN_TOKEN")
        if not key or legacy or not 1 <= qwen_port <= 65535:
            raise ValueError("请指定本机 Qwen 转发端口并单独注入 AITC_OPS_QWEN_TOKEN")
        settings.update(AITC_OPS_PLAN_FORMAT="json_schema", NO_PROXY="127.0.0.1", no_proxy="127.0.0.1")
        gateway = ModelGateway(QwenProvider(OpenAICompatibleLLMClient(
            base_url=f"http://127.0.0.1:{qwen_port}/v1", model="Qwen3-8B",
            api_key=key, enable_thinking=False, max_retries=0,
        )))
    previous = {key: os.environ.get(key) for key in settings}
    os.environ.update(settings)
    try:
        server = _LocalQueries(
            host="127.0.0.1", port=port, ingestor=None, config_service=None, query_service=None,
            ops_memory=memory, session_scope=authorize,
            agent_harness=AgentHarness(ops_planning=not legacy, ops_gateway=gateway),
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
    parser.add_argument("--qwen-port", type=int, help="Qwen3-8B 本机回环端口，需另设 AITC_OPS_QWEN_TOKEN")
    parser.add_argument("--report-owner", action="store_true", help="仅输出当前会话的报告索引指纹，不启动服务")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if vars(args).pop("report_owner"):
            from hashlib import sha256
            from runtime.ops_session import _binding
            scope = _binding(args.archive.resolve(), "AITC_OPS_LOCAL_TOKEN").legacy_owner
            print(sha256(scope.encode()).hexdigest())
            return
        with local_server(**vars(args)) as server:
            print("本机总控观测 http://%s:%s/ops" % server.address, flush=True)
            Event().wait()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
