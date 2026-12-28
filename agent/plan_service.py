"""独立单口只读入口。登录凭据、已认证的 Core 连接和模型网关由宿主绑定。"""

from __future__ import annotations

from contextvars import ContextVar
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import re
from secrets import token_hex
from socket import SHUT_RD
from threading import BoundedSemaphore, Event, Thread, Timer
from time import perf_counter
from typing import Mapping

from lib._local_json_store import unique_keys
from agent.models.usage import capture_usage
from .harness import AgentHarness
from contracts.observation import GENERATED
from .ops_backend import OpsReadBackend
from .ops_conversation import handle_conversation
from .ops_mcp import plan_scope
from .ops_memory import OpsMemory
from .ops_projection import _link
from .ops_trace import query_trace


def _credential(value):
    return sha256(value.encode()).digest()


class _Login:
    """独立登录生命周期。即使同一主体复用 Core 连接，计划也不能跨登录或重启。"""

    def __init__(self, backend, gateway):
        if not all(callable(getattr(backend, k, None)) for k in ("scope", "invoke_scoped")):
            raise ValueError("独立模式需要宿主绑定的 Core 查询后端")
        self.backend = backend
        self.id = token_hex(32)
        self.revoked = Event()
        self._pinned = ContextVar("plan_login", default=None)
        self.harness = AgentHarness(ops_backend=self, ops_gateway=gateway, ops_fallback=False, ops_plan_only=True)

    def scope(self):
        # 只在同一 HTTP 请求内复用首份授权目录。切换数据源不能改变正在执行的目标。
        scope = self._pinned.get()
        if scope is None or self.revoked.is_set():
            raise PermissionError
        return scope

    def _authority(self):
        if self.revoked.is_set():
            raise PermissionError
        try:
            scope = self.backend.scope()
        except PermissionError:
            raise
        except Exception:
            raise ConnectionError from None
        if self.revoked.is_set():
            raise PermissionError
        return plan_scope(scope)

    def revalidate_scope(self, expected):
        # 专家派发前和交付前不能只核对本次 HTTP 请求内缓存的目录。
        return self.scope().ref == expected and self._authority().ref == expected

    def invoke_scoped(self, name, arguments, *, expected_scope):
        if self.revoked.is_set() or name != GENERATED or set(arguments) != {"cross_id"}:
            raise PermissionError
        if self.scope().ref != expected_scope or self._authority().ref != expected_scope:
            raise PermissionError
        result = self.backend.invoke_scoped(name, arguments, expected_scope=expected_scope)
        if self.revoked.is_set():
            raise PermissionError
        return result

    def query(self, body, memory):
        scope = self._authority()
        pinned = self._pinned.set(scope)
        try:
            result = self._dispatch(body, memory, scope)
        finally:
            self._pinned.reset(pinned)
        # 覆盖无工具的计划、取消与补问。最终复核失败绝不能交付过期证据。
        if self._authority().ref != scope.ref:
            raise PermissionError
        trace = result["meta"]["trace"]
        trace.update(login_ref=_link(self.id), authority_ref=_link(scope.ref), source_ref=_link(scope.source),
                     revision_ref=_link(scope.revision))
        if result["status"] != "ok" or (result["data"] or {}).get("status") == "unavailable":
            result["data"] = {"status": "unavailable"}
            return 503, result
        if (result["data"] or {}).get("status") == "published":
            # 仅补充交付边界，不修改与旧 Core 严格比对的 MCP 证据契约。
            result = dict(result, summary=result["summary"] + "信号机执行需另核同批现场反馈。")
        return 200, result

    def _dispatch(self, body, memory, scope):
        intent = body.get("intent", "ops_query")
        if intent == GENERATED:
            if set(body) != {"intent", "cross_id"} or not isinstance(body["cross_id"], str):
                raise ValueError
            if not scope.permits(GENERATED, body):
                raise PermissionError
            return self.harness.handle_query(body)
        else:
            if intent != "ops_query" or body.keys() - {"intent", "memory", "request_text", "approval", "cross_id"}:
                raise ValueError
            command = body.setdefault("memory", {"new": True})
            if not isinstance(command, dict) or command.keys() & {"digest", "delete", "recall"}:
                raise ValueError
            return handle_conversation(self.harness, body, memory, self.id + scope.ref)


def _rejection(code, trace=None):
    unavailable = code == 503
    reply = {"status": "error", "summary": "独立查询服务暂不可用。" if unavailable else "请求或登录授权无效。",
             "data": {"status": "unavailable" if unavailable else "rejected"}}
    if trace is not None:
        # 失败后授权可能已被撤销。仅交付排障所需时序，不回传路口、工具参数或证据。
        kept = {"query_trace_id", "started_at", "completed_at", "elapsed_ms", "model_usage"}
        safe = {k: v for k, v in trace.items() if k in kept}
        fields = {"step_id", "parent_step_id", "name", "operation", "status", "elapsed_ms"}
        safe.update(status="failed", steps=[{k: v for k, v in event.items() if k in fields}
                                           for event in trace["steps"]])
        reply["meta"] = {"trace": safe}
    return reply


class _Handler(BaseHTTPRequestHandler):
    # 独立入口不记录 URL、原始请求、模型响应或认证字段。
    def log_message(self, *args):
        pass

    def handle(self):
        # socket 超时只约束两次读之间的间隔。逐字节发送也不能无限占用槽位。
        self._reader = Timer(self.server._timeout, self.connection.shutdown, args=(SHUT_RD,))
        self._reader.start()
        try:
            super().handle()
        finally:
            self._reader.cancel()

    def send_error(self, code, message=None, explain=None):
        self._reject(code)

    def _send(self, code, body):
        output = json.dumps(body, ensure_ascii=False, allow_nan=False).encode()
        if len(output) > 256 * 1024:
            return self._reject(503)
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(output)))
        self.end_headers()
        self.wfile.write(output)

    def _reject(self, code):
        self._send(code, _rejection(code))

    def do_GET(self):
        if self.path == "/health":
            self._send(200, {"status": "ok"})
        else:
            self._reject(404)

    def do_POST(self):
        start = perf_counter()
        if self.path != "/api/agent/query":
            return self._reject(404)
        headers = self.headers
        if "Origin" in headers or headers.get_all("Host") != [f"127.0.0.1:{self.server.server_port}"]:
            return self._reject(403)
        credentials = headers.get_all("Authorization", [])
        login = self.server.sessions.get(_credential(credentials[0])) if len(credentials) == 1 else None
        if not login or login.revoked.is_set():
            return self._reject(401)
        sizes = headers.get_all("Content-Length", [])
        if ("Transfer-Encoding" in headers or len(sizes) != 1 or not re.fullmatch("[0-9]{1,5}", sizes[0])
                or not 0 < int(sizes[0]) <= 16384 or headers.get_content_type() != "application/json"):
            return self._reject(400)
        try:
            raw = self.rfile.read(int(sizes[0]))
            self._reader.cancel()
            if len(raw) != int(sizes[0]):
                raise ValueError
            body = json.loads(raw.decode(), object_pairs_hook=unique_keys)
            if not isinstance(body, dict):
                raise ValueError
        except (ValueError, RecursionError):
            return self._reject(400)
        trace, attempts = None, []
        try:
            # 本轮只在内存关联实际模型请求，无请求时不生成模型调用 ID。
            with capture_usage(attempts, "ops_query"), query_trace(include_nested=True) as trace:
                code, result = login.query(body, self.server.memory)
        except (ValueError, RecursionError):
            code, result = 400, _rejection(400, trace)
        except PermissionError:
            code, result = 403, _rejection(403, trace)
        except Exception:
            code, result = 503, _rejection(503, trace)
        if trace is None:
            return self._reject(code)
        if login.revoked.is_set() and code == 200:
            code, result = 401, _rejection(401, trace)
        trace = result["meta"]["trace"]
        receipts = {a["call_id"]: a for a in attempts if a.get("attempt")}
        for event in trace["steps"]:
            if receipt := receipts.get(event.get("call_id")):
                event["api_ms"] = receipt["elapsed_ms"]
                if "finish_reason" in receipt:
                    event["finish_reason"] = receipt["finish_reason"]
        trace.update(request_id=token_hex(16), host_ms=round((perf_counter() - start) * 1000, 3))
        self._send(code, result)


class PlanService(ThreadingHTTPServer):
    """只绑定本机。宿主负责关闭注入的记忆库、网关和 Core 连接。"""

    def __init__(self, *, sessions: Mapping[str, OpsReadBackend], memory: OpsMemory,
                 gateway=None, port=0, max_clients=4, timeout=5.0):
        if (not sessions or type(max_clients) is not int or not 1 <= max_clients <= 32
                or type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 60):
            raise ValueError("需要可信登录、有限并发与超时时间")
        self.sessions = {}
        for token, backend in sessions.items():
            if not isinstance(token, str) or not re.fullmatch("[a-f0-9]{64}", token) or len(set(token)) < 10:
                raise ValueError("请用 secrets.token_hex(32) 生成独立登录令牌")
            self.sessions[_credential("Bearer " + token)] = _Login(backend, gateway)
        self.memory = memory
        self._slots = BoundedSemaphore(max_clients)
        self.request_queue_size = max_clients
        self._timeout = timeout
        super().__init__(("127.0.0.1", port), _Handler)
        self.address = self.server_address
        self._thread = Thread(target=self.serve_forever, args=(0.05,), daemon=True)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            return self.shutdown_request(request)
        try:
            request.settimeout(self._timeout)
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def start(self):
        self._thread.start()
        return self

    def revoke(self, token):
        if login := self.sessions.get(_credential("Bearer " + token)):
            login.revoked.set()

    def stop(self):
        for login in self.sessions.values():
            login.revoked.set()
        if self._thread.is_alive():
            self.shutdown()
        self.server_close()
