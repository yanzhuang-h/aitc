"""本机只读调查窗口。可显式选择本地或经 SSH 隧道转发的 Qwen，禁止隐式使用云端模型。"""

import argparse
from contextlib import contextmanager
import os
from pathlib import Path
from threading import Event

from agent.local_session import local_session, report_owner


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
    from agent.harness import AgentHarness
    from runtime.local_queries import LocalQueries

    gateway = None
    if qwen_port is not None:
        from agent.models import ModelGateway, OpenAICompatibleLLMClient, QwenProvider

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
        server = LocalQueries(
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
            print(report_owner(args.archive, "AITC_OPS_LOCAL_TOKEN"))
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
