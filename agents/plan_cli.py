"""独立只读 Agent。仅显式传 --qwen 才启用本机模型，缺省仅提供明确直查。"""
import argparse
import math
import os
from pathlib import Path
import re
import signal
from threading import Event
from urllib import request

from .ops_memory import OpsMemory
from .plan_bridge import PlanBackend
from .plan_service import PlanService


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def local_gateway():
    from models import ModelGateway, OpenAICompatibleLLMClient, QwenProvider

    key = os.environ.get("AITC_MODEL_API_KEY", "")
    if (not re.fullmatch(r"[!-~]+", key) or
            key in (os.getenv("AITC_CORE_READ_KEY"), os.getenv("AITC_AGENT_SESSION_KEY"))):
        raise ValueError("需要独立的本机模型凭据")
    base = os.getenv("AITC_MODEL_BASE_URL", "http://127.0.0.1:18093/v1")
    endpoint = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/v1/?", base)
    if not endpoint or int(endpoint[1]) > 65535:
        raise ValueError("模型入口仅支持 http://127.0.0.1:端口/v1")
    model = os.getenv("AITC_MODEL_NAME", "Qwen3-8B")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}", model):
        raise ValueError("模型名称无效")
    try:
        timeout = float(os.getenv("AITC_LLM_TIMEOUT_SECONDS", "20"))
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError
    except ValueError:
        raise ValueError("模型超时必须为正有限秒数") from None

    # 进程内独立传输策略，不修改全局代理。Harness 已取单次上限与整轮剩余时间的较小值。
    opener = request.build_opener(request.ProxyHandler({}), _NoRedirect())

    def open_local(req, budget, call_id):
        if call_id:
            req.add_unredirected_header("X-Request-ID", call_id)
        return opener.open(req, timeout=min(timeout, budget))

    return ModelGateway(QwenProvider(OpenAICompatibleLLMClient(
        base_url=base, api_key=key, model=model, open_request=open_local,
        timeout_seconds=timeout, enable_thinking=False, max_retries=0,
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
    try:
        gateway = local_gateway() if args.qwen else None
    except ValueError as error:
        parser.error(str(error))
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
