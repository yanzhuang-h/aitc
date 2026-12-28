"""显式启用的回环 MCP。Core 持有查询层，Agent 只持有端点和独立的主体凭据。"""
import asyncio
from contextvars import ContextVar
from dataclasses import replace
from hashlib import sha256
import json
import math
import re
from secrets import token_hex
import socket
from threading import BoundedSemaphore, Lock, Thread
import time

from .observation_contract import GENERATED, plan_reply
from .ops_mcp import SCOPE_META, SCOPE_URI, parse_scope, plan_scope
from .ops_projection import _link
from .ops_trace import step

_HOST = "127.0.0.1"
_identity = ContextVar("plan_identity")
_LIMIT = 65536


def _key(token):
    if not isinstance(token, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{43,128}", token):
        raise ValueError("需要独立高熵的 Core 访问凭据")
    return sha256(token.encode()).digest()


def _limits(port, max_clients, timeout):
    if (type(port) is not int or not 0 <= port <= 65535 or type(max_clients) is not int
            or not 1 <= max_clients <= 32 or not math.isfinite(timeout) or not 0 < timeout <= 30):
        raise ValueError("回环端口、并发或时限无效")


class PlanBridge:
    """每个密钥对应一个服务端主体。每次授权及重启均更新版本，批次不参与授权。"""

    def __init__(self, service, *, grants, port=0, max_clients=4, timeout=5.0):
        from core.queries.diagnostics import authorized_diagnostics
        from .mcp_server import create_mcp_server

        _limits(port, max_clients, timeout)
        self.port, self._cap, self._timeout = port, max_clients, timeout
        self._lock = Lock()
        self._grants = {}
        for token, scope in grants.items():
            self.grant(token, scope)
        self._running = 0
        self._server = None
        registry = authorized_diagnostics(service, allowed_tools={GENERATED})
        mcp = create_mcp_server(registry, plan_scope_provider=self._scope)
        self._app = mcp.streamable_http_app(json_response=True, stateless_http=True,
                                            max_request_body_size=16384, host=_HOST)

    def grant(self, token, scope):
        with self._lock:
            self._grants[_key(token)] = replace(plan_scope(scope), revision=scope.revision + "-" + token_hex(16))

    def revoke(self, token):
        with self._lock:
            self._grants.pop(_key(token), None)

    def _scope(self):
        with self._lock:
            return self._grants[_identity.get()]

    async def __call__(self, scope, receive, send):
        from starlette.responses import Response

        if scope["type"] == "lifespan":
            return await self._app(scope, receive, send)
        headers = scope["headers"]
        auth = [v for k, v in headers if k == b"authorization"]
        match = re.fullmatch(rb"Bearer ([a-zA-Z0-9_-]{43,128})", auth[0]) if len(auth) == 1 else None
        if (not match or [v for k, v in headers if k == b"host"] != [f"{_HOST}:{self.port}".encode()]
                or scope["method"] != "POST" or scope["path"] != "/mcp" or scope["query_string"]
                or any(k == b"origin" for k, _ in headers)):
            return await Response(status_code=401)(scope, receive, send)
        if self._running >= self._cap:
            return await Response(status_code=503)(scope, receive, send)
        identity = _identity.set(sha256(match[1]).digest())
        self._running += 1
        try:
            try:
                original = self._scope()
            except KeyError:
                return await Response(status_code=403)(scope, receive, send)
            # 只缓存一个受限 JSON 回复。消费慢或资格变化不会延长仓锁持有时间。
            messages = []
            size = 0

            async def collect(message):
                nonlocal size
                size += len(message.get("body", b""))
                if size > _LIMIT or len(messages) >= 8:
                    raise ValueError
                messages.append(message)

            try:
                async with asyncio.timeout(self._timeout):
                    await self._app(scope, receive, collect)
                if self._scope() is not original:
                    raise KeyError
            except KeyError:
                return await Response(status_code=403)(scope, receive, send)
            except Exception:
                return await Response(status_code=503)(scope, receive, send)
            for message in messages:
                await send(message)
        finally:
            self._running -= 1
            _identity.reset(identity)

    def start(self):
        import uvicorn

        if self._server is not None:
            raise RuntimeError("请使用新授权启动新实例")
        from uvicorn.protocols.http.h11_impl import H11Protocol

        cap, deadline = self._cap * 3, self._timeout + 1

        class BoundedHTTP(H11Protocol):
            # 在完整请求头进入 ASGI 前就限制连接数和寿命。即使没有首字节也会释放。
            def connection_made(self, transport):
                super().connection_made(transport)
                self._expiry = self.loop.call_later(deadline, transport.abort)
                if len(self.connections) > cap:
                    transport.abort()

            def connection_lost(self, exc):
                self._expiry.cancel()
                super().connection_lost(exc)

        self._socket = socket.create_server((_HOST, self.port), backlog=self._cap)
        self.port = self._socket.getsockname()[1]
        config = uvicorn.Config(self, host=_HOST, port=self.port, log_config=None, access_log=False,
                                http=BoundedHTTP, ws="none", interface="asgi3", proxy_headers=False, limit_concurrency=self._cap * 3,
                                timeout_keep_alive=1, timeout_graceful_shutdown=1, backlog=self._cap)
        self._server = uvicorn.Server(config)
        self._thread = Thread(target=self._server.run, kwargs={"sockets": [self._socket]}, daemon=True)
        self._thread.start()
        end = time.monotonic() + 5
        while self._thread.is_alive() and time.monotonic() < end:
            if self._server.started:
                return self
            time.sleep(0.01)
        self.stop()
        raise ConnectionError("Core 只读接入未启动")

    def stop(self):
        if self._server is not None:
            with self._lock:
                self._grants.clear()
            self._server.should_exit = True
            self._thread.join(2)
            self._socket.close()


def checked_reply(result, road):
    """只接受原投影，按结构化值重建文字，拒绝额外元数据和错口结果。"""
    data = result["data"]
    status = data["status"]
    if result["status"] != "ok" or data["cross_id"] != road:
        raise ValueError("响应状态或路口不匹配")
    if status == "published":
        batch, plan = data["batch_id"], data["plan"]
        program, greens = plan["program"], plan["greens"]
        if (not isinstance(batch, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", batch)
                or type(program) not in (str, int) or not re.fullmatch(r"[0-9]{1,16}", str(program))
                or not isinstance(greens, list) or len(greens) > 64 or not greens and str(program) != "0"
                or any(type(v) is not int or v < 0 for v in greens) or set(plan) != {"program", "greens"}):
            raise ValueError("入仓批次或方案无效")
        safe = plan_reply(road, status, batch, plan)
    elif status in ("no_match", "unavailable", "partial"):
        safe = plan_reply(road, status)
    else:
        raise ValueError("未知入仓状态")
    if data != safe["data"] or result["summary"] != safe["summary"]:
        raise ValueError("结果仓证据不一致")
    return safe


async def _bounded(response):
    if (response.status_code not in (200, 202, 204) or response.headers.get("content-encoding")
            or int(response.headers.get("content-length", _LIMIT + 1)) > _LIMIT
            or response.status_code == 200 and not response.headers.get("content-type", "").startswith("application/json")):
        raise ConnectionError("Core 只读传输失败")


class PlanBackend:
    """单次连接有总时限，不缓存目录与证据，不自动重放工具。"""

    def __init__(self, *, port, token, timeout=3.0, max_clients=4):
        _limits(port, max_clients, timeout)
        _key(token)
        if not port:
            raise ValueError("需要 Core 端口")
        self._url = f"http://{_HOST}:{port}/mcp"
        self._token, self._timeout = token, timeout
        self._slots = BoundedSemaphore(max_clients)

    async def _exchange(self, args, expected, event):
        import httpx2
        from mcp import Client
        from mcp.client.streamable_http import streamable_http_client

        headers = {"Authorization": "Bearer " + self._token, "Accept-Encoding": "identity"}
        async with asyncio.timeout(self._timeout), httpx2.AsyncClient(
            headers=headers, trust_env=False, timeout=self._timeout, follow_redirects=False,
            event_hooks={"response": [_bounded]},
        ) as http:
            transport = streamable_http_client(self._url, http_client=http, terminate_on_close=False)
            async with Client(transport, read_timeout_seconds=self._timeout, mode="legacy") as client:
                async def read():
                    return parse_scope(await client.read_resource(SCOPE_URI, cache_mode="bypass"))

                scope = await read()
                event.update(scope_ref=scope.ref, execution="core", source_ref=_link(scope.source),
                             revision_ref=_link(scope.revision), contract="plan-v1",
                             source="result_warehouse" if args else "read_scope")
                if args is None:
                    return scope
                if scope.ref != expected or not scope.permits(GENERATED, args):
                    raise PermissionError
                reply = await client.call_tool(GENERATED, args, meta={SCOPE_META: expected})
                if reply.is_error or (await read()).ref != expected:
                    raise PermissionError
                item, = reply.content
                return checked_reply(json.loads(item.text), args["cross_id"])

    def _request(self, args=None, expected=None):
        with step("transport", transport="mcp_http", operation=GENERATED if args else "scope") as event:
            if not self._slots.acquire(blocking=False):
                raise ConnectionError("查询繁忙")
            try:
                return asyncio.run(self._exchange(args, expected, event))
            except TimeoutError:
                raise TimeoutError("Core 查询超时") from None
            except Exception:
                raise ConnectionError("无法核实 Core 返回或当前授权") from None
            finally:
                self._slots.release()

    def scope(self):
        return self._request()

    def invoke_scoped(self, name, arguments, *, expected_scope):
        if name != GENERATED or set(arguments) != {"cross_id"} or not expected_scope:
            raise PermissionError
        return self._request(dict(arguments), expected_scope)
