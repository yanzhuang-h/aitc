"""独立只读 Agent。仅显式传 --qwen 才启用本机模型，缺省仅提供明确直查。"""
import argparse
import os
from pathlib import Path
import signal
from threading import Event

from .ops_memory import OpsMemory
from .plan_bridge import PlanBackend
from .plan_service import PlanService


def local_gateway():
    from models import ModelGateway, OpenAICompatibleLLMClient, QwenProvider

    key = os.environ.get("AITC_MODEL_API_KEY")
    if not key:
        raise ValueError("需要本机模型凭据")
    os.environ["no_proxy"] = "127.0.0.1,localhost"
    return ModelGateway(QwenProvider(OpenAICompatibleLLMClient(
        base_url="http://127.0.0.1:18093/v1", api_key=key, model="Qwen3-8B",
        timeout_seconds=20, enable_thinking=False, max_retries=0,
    )))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core-port", type=int, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--memory", type=Path, required=True)
    parser.add_argument("--qwen", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    token = os.environ["AITC_AGENT_SESSION_KEY"]
    key = os.environ["AITC_CORE_READ_KEY"]
    if key == token:
        parser.error("登录和 Core 必须使用不同凭据")
    backend = PlanBackend(port=args.core_port, token=key)
    gateway = local_gateway() if args.qwen else None
    stop = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    memory = OpsMemory(args.memory, ttl_seconds=600)
    try:
        service = PlanService(sessions={token: backend}, memory=memory, gateway=gateway, port=args.port).start()
        try:
            print("只读 Agent 就绪，回环端口", service.address[1], flush=True)
            stop.wait()
        finally:
            service.stop()
    finally:
        memory.close()


if __name__ == "__main__":
    main()
