"""只读回环桥。宿主持有在用查询层和凭据，创建桥不构建 Core 或客户端。"""
import asyncio
from contextvars import ContextVar
from dataclasses import replace
from hashlib import sha256
import re
from secrets import token_hex
import socket
from threading import Lock, Thread
import time

from contracts.observation import GENERATED
from contracts.read_scope import (
    PLAN_HOST as _HOST, PLAN_RESPONSE_LIMIT as _LIMIT, check_plan_limits, check_plan_token, plan_scope,
)

_identity = ContextVar("plan_identity")


def _key(token):
    check_plan_token(token)
    return sha256(token.encode()).digest()


class PlanBridge:
    """每个密钥对应一个服务端主体。每次授权及重启均更新版本，批次不参与授权。"""

    def __init__(self, service, *, grants, port=0, max_clients=4, timeout=5.0):
        from core.queries.diagnostics import authorized_diagnostics
        from .plan_server import create_plan_server

        check_plan_limits(port, max_clients, timeout)
        self.port, self._cap, self._timeout = port, max_clients, timeout
        self._lock = Lock()
        self._grants = {}
        for token, scope in grants.items():
            self.grant(token, scope)
        self._running = 0
        self._server = None
        registry = authorized_diagnostics(service, allowed_tools={GENERATED})
        mcp = create_plan_server(registry, plan_scope_provider=self._scope)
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
