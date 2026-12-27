"""独立只读 Agent。仅显式传 --qwen 才启用本机模型，缺省仅提供明确直查。"""
import argparse
import asyncio
import json
import math
import os
from pathlib import Path
import re
import signal
from threading import Event
from urllib.parse import urlsplit

from models.errors import ModelRequestError, ModelResponseError
from models.openai_compatible import LLMServiceError, OpenAICompatibleLLMClient

from .ops_memory import OpsMemory
from .plan_bridge import PlanBackend
from .plan_service import PlanService


# 独立规划只有 512 个输出 token，非流式回复与本试点 MCP 单次证据同限 64 KiB。
_MAX_RESPONSE = 64 * 1024


class _LoopbackClient(OpenAICompatibleLLMClient):
    """保留通用网关的载荷、响应契约、异常分层与计量，仅限制独立进程的传输。"""

    def _open_json(self, req, *, timeout_seconds=None, observation=None):
        # Harness 已取单次上限与整轮剩余时间的较小值。每次调用用同一时限覆盖连接、响应头及所有分块。
        budget = self.timeout_seconds if timeout_seconds is None else min(self.timeout_seconds, timeout_seconds)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise ModelRequestError("异步调用方请 await gateway.invoke")
        body = asyncio.run(self._receive(req, budget, observation))
        return json.loads(body.decode("utf-8"))

    async def _receive(self, req, budget, observation):
        import httpx2

        headers = {**dict(req.header_items()), "Accept-Encoding": "identity"}
        if observation is not None:
            headers["X-Request-ID"] = observation["call_id"]
        try:
            async with asyncio.timeout(budget), httpx2.AsyncClient(
                trust_env=False, follow_redirects=False, timeout=budget,
            ) as client:
                async with client.stream(req.get_method(), req.full_url, headers=headers, content=req.data) as reply:
                    if observation is not None:
                        observation["http_status"] = reply.status_code
                    if reply.status_code != 200:
                        raise LLMServiceError("模型服务返回错误", status_code=reply.status_code)
                    if reply.headers.get("content-encoding", "identity").lower() != "identity":
                        raise ModelResponseError("仅支持未压缩的模型响应")
                    data = bytearray()
                    async for chunk in reply.aiter_raw():
                        if len(data) + len(chunk) > _MAX_RESPONSE:
                            raise ModelResponseError("模型响应超限")
                        data.extend(chunk)
                    return data
        except httpx2.TimeoutException as exc:
            raise TimeoutError("本机推理超时") from exc
        except httpx2.HTTPError as exc:
            raise LLMServiceError("模型服务不可用") from exc


def local_gateway(*, reserved_ports=()):
    from models import ModelGateway, QwenProvider

    key = os.environ.get("AITC_MODEL_API_KEY", "")
    if (not re.fullmatch(r"[!-~]+", key) or
            key in (os.getenv("AITC_CORE_READ_KEY"), os.getenv("AITC_AGENT_SESSION_KEY"))):
        raise ValueError("需要独立的本机模型凭据")
    base = os.getenv("AITC_MODEL_BASE_URL", "http://127.0.0.1:18093/v1")
    endpoint = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/v1/?", base)
    if not endpoint or int(endpoint[1]) > 65535:
        raise ValueError("模型入口仅支持 http://127.0.0.1:端口/v1")
    if int(endpoint[1]) in reserved_ports:
        raise ValueError("模型、Core 和 Agent 必须使用不同端口")
    model = os.getenv("AITC_MODEL_NAME", "Qwen3-8B")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}", model):
        raise ValueError("模型名称无效")
    try:
        timeout = float(os.getenv("AITC_LLM_TIMEOUT_SECONDS", "20"))
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError
    except ValueError:
        raise ValueError("模型超时必须为正有限秒数") from None

    return ModelGateway(QwenProvider(_LoopbackClient(
        base_url=base, api_key=key, model=model,
        timeout_seconds=timeout, enable_thinking=False, max_retries=0,
    )))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core-port", type=int, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--memory", type=Path, required=True)
    parser.add_argument("--qwen", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.core_port <= 65535 or not 0 <= args.port <= 65535 or args.port == args.core_port:
        parser.error("请指定有效且不同的 Core 和 Agent 端口")
    os.umask(0o077)
    token = os.environ["AITC_AGENT_SESSION_KEY"]
    key = os.environ["AITC_CORE_READ_KEY"]
    if key == token:
        parser.error("登录和 Core 必须使用不同凭据")
    backend = PlanBackend(port=args.core_port, token=key)
    try:
        gateway = local_gateway(reserved_ports=(args.port, args.core_port)) if args.qwen else None
    except ValueError as error:
        parser.error(str(error))
    stop = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    memory = OpsMemory(args.memory, ttl_seconds=600)
    try:
        service = PlanService(sessions={token: backend}, memory=memory, gateway=gateway, port=args.port)
        try:
            if service.address[1] in (args.core_port, urlsplit(gateway.base_url).port if gateway else None):
                parser.error("自动选择的 Agent 端口与上游冲突")
            service.start()
            print("只读 Agent 就绪，回环端口", service.address[1], flush=True)
            stop.wait()
        finally:
            service.stop()
    finally:
        memory.close()


if __name__ == "__main__":
    main()
