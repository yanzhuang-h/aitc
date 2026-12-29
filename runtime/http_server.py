"""HTTP 数据接收、配置转发、健康检查与轻量前端服务。"""

from __future__ import annotations

import json
import os
from ipaddress import ip_address
from pathlib import Path
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Mapping
from urllib.parse import parse_qs, urlparse

from app.core.traffic_handlers import TrafficHandlers
from contracts import decode_object
from datahub.classifier import DataKind
from infra.logging import LoggingMixin

_AUTO_HARNESS = object()
_AGENT_POSTS = {"/api/agent/query", "/api/agent/tools", "/api/agent/signal-timing", "/api/agent/control-process"}
_USAGE_PATHS = {"/api/agent/usage": False, "/api/agent/usage/details": True}

_PRIVATE_PATHS = {"/ops", "/api/agent/observability", "/api/agent/query", "/api/agent/calls", *_USAGE_PATHS}

CONFIG_PATH_PREFIXES = (
    "/road_info",
    "/cross_info",
    "/cross_info_config",
    "/intersection_schedule",
    "/online_intersection_config",
    "/floating_value",
)


def _usage_params(query: str) -> dict[str, str]:
    # parse_qs 对不完整的百分号转义默认原样保留，不能把它误作合法筛选条件。
    if re.search(r"%(?![0-9a-fA-F]{2})", query):
        raise ValueError
    fields = parse_qs(query, keep_blank_values=True, strict_parsing=True, errors="strict")
    if any(not key.strip() or len(values) != 1 or not values[0].strip() for key, values in fields.items()):
        raise ValueError
    return {key: values[0] for key, values in fields.items()}


class HttpRuntimeServer(LoggingMixin):
    """管理 HTTP 数据入口，并提供单路口方案查询页面。"""

    _BLOCKED_CORS_HEADERS = {
        "access-control-allow-origin",
        "access-control-allow-credentials",
        "access-control-allow-methods",
        "access-control-allow-headers",
        "access-control-expose-headers",
        "access-control-max-age",
    }
    _SECURITY_HEADERS = {
        "X-Permitted-Cross-Domain-Policies": "none",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Strict-Transport-Security": "max-age=16070400; includeSubDomains",
        "X-XSS-Protection": "1; mode=block",
        "X-Download-Options": "noopen",
    }

    def __init__(
        self,
        *,
        host: str,
        port: int,
        ingestor: Any,
        config_service: Any,
        query_service: Any,
        ops_memory: Any | None = None,
        ops_planning: bool = True,
        session_scope: Callable[[Any], str | None] | None = None,
        agent_harness: Any = _AUTO_HARNESS,
        signal_timing_tool: Any | None = None,
        qwen_agent: Any | None = None,
        control_process_agent: Any | None = None,
        qwen_tool_router_agent: Any | None = None,
        green_wave_service: Any | None = None,
        logger: Any | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.ingestor = ingestor
        self.config_service = config_service
        self.query_service = query_service
        self._ops_memory = ops_memory if session_scope is not None else None
        self._session_scope = session_scope
        self.logger = logger
        self._monitor = None
        if session_scope is not None:
            try:
                from agents.ops_monitor import OpsMonitor
                self._monitor = OpsMonitor(os.getenv("AITC_OPS_EVAL_DIR"),
                                           legacy_owner=getattr(session_scope, "legacy_owner", None))
            except Exception as error:
                self._warning("观测组件不可用: %s", type(error).__name__)
        if agent_harness is _AUTO_HARNESS:
            # 仅旧调用方省略参数时装配。Core 明确传 None 表示智能体不可用，禁止再次初始化。
            from agents.harness import AgentHarness

            agent_harness = AgentHarness(
                query_service=query_service,
                ops_planning=ops_planning,
                signal_timing_tool=signal_timing_tool,
                qwen_agent=qwen_agent,
                control_process_agent=control_process_agent,
                qwen_tool_router_agent=qwen_tool_router_agent,
                green_wave_service=green_wave_service,
                logger=logger,
            )
            self.traffic_handlers = agent_harness.traffic_handlers
        else:
            # 旧调用方可能只注入 Harness。显式业务服务优先，请求不经过意图路由。
            if signal_timing_tool is None or green_wave_service is None:
                legacy = getattr(agent_harness, "traffic_handlers", None)
                if isinstance(legacy, TrafficHandlers):
                    if signal_timing_tool is None:
                        signal_timing_tool = legacy.signal_timing_tool
                    if green_wave_service is None:
                        green_wave_service = legacy.green_wave_service
            self.traffic_handlers = TrafficHandlers(signal_timing_tool, green_wave_service)
        self.agent_harness = agent_harness
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._frontend_dir = Path(__file__).resolve().parent.parent / "web"

    @property
    def green_wave_service(self):
        return self.traffic_handlers.green_wave_service

    @property
    def address(self) -> tuple[str, int]:
        if self._server is None:
            return self.host, self.port
        host, port = self._server.server_address[:2]
        return str(host), int(port)

    def start(self) -> None:
        """在后台线程启动 HTTP 服务。"""
        if self._server is not None:
            return
        server = ThreadingHTTPServer((self.host, self.port), self._build_handler())
        listener = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        try:
            listener.start()
        except RuntimeError:
            server.server_close()
            raise
        self._server, self._thread = server, listener
        if self._ops_memory is not None:
            try:
                self._ops_memory.start()
            except Exception:
                self._ops_memory = None
                self._warning("会话整理未能启动，需人工确认的调查将暂停")
        self._info("HTTP server started on %s:%s", *self.address)

    def stop(self) -> None:
        if self._server is not None:
            # shutdown 等待监听循环退出，必须由监听线程之外的调用方发起。
            self._server.shutdown()
            self._thread.join()
            self._server.server_close()
            self._server = self._thread = None
        if self._ops_memory is not None:
            try:
                self._ops_memory.close()
            except Exception as error:
                self._warning("会话关闭异常: %s", type(error).__name__)

    def _build_handler(self):
        runtime_server = self

        # 保留原有业务请求串行语义；历史查询读取大文件时允许接收车流。
        business = threading.Lock()
        investigation = threading.BoundedSemaphore(1)
        usage_query = threading.BoundedSemaphore(1)

        class RuntimeRequestHandler(BaseHTTPRequestHandler):
            server_version = "AITCServer"
            sys_version = ""

            def send_header(self, keyword, value):
                if keyword.lower() in runtime_server._BLOCKED_CORS_HEADERS:
                    return
                super().send_header(keyword, value)

            def end_headers(self):
                if self._log_path() in _PRIVATE_PATHS:
                    self.send_header("Cache-Control", "no-store")
                for header, value in runtime_server._SECURITY_HEADERS.items():
                    self.send_header(header, value)
                super().end_headers()

            def _service_unavailable(self, path):
                if runtime_server.agent_harness is not None:
                    return False
                if path in _AGENT_POSTS or path == "/api/agent/calls":
                    message = "智能体接口暂不可用"
                elif path == "/api/signal-timing" and runtime_server.traffic_handlers.signal_timing_tool is None:
                    message = "单口试算暂不可用"
                elif runtime_server.green_wave_service is None and (
                    path == "/green_wave" or path.startswith(("/api/green-wave/", "/green_wave/"))
                ):
                    message = "绿波接口暂不可用"
                else:
                    return False
                self._send_json(503, {"error": message})
                return True

            def do_OPTIONS(self):
                if self._reject_cross_origin_request():
                    return
                self.send_response(204)
                self.end_headers()

            def do_POST(self):
                if self._reject_cross_origin_request():
                    return
                path = urlparse(self.path).path
                if self._service_unavailable(path):
                    return
                if path in ("/ops", "/api/agent/observability"):
                    self._send_json(405, {"error": "观测仅支持 GET"})
                    return
                if path in _USAGE_PATHS:
                    self._send_json(405, {"error": "用量查询只支持 GET"})
                    return
                body = self._read_json_body()
                if body is None:
                    return

                # 所有模型入口共享调查限额，模型等待期间不得占用交通数据接收锁。
                if path in _AGENT_POSTS:
                    self._post_body(path, body)
                    return
                with business:
                    self._post_body(path, body)

            def _post_body(self, path, body):
                if path == "/api/signal-timing":
                    self._handle_signal_timing(body)
                    return
                if path == "/api/agent/signal-timing":
                    self._handle_qwen_signal_timing(body)
                    return
                if path == "/api/agent/control-process":
                    self._handle_control_process(body)
                    return
                if path == "/api/agent/tools":
                    self._handle_qwen_tools(body)
                    return
                if path == "/api/agent/query":
                    self._handle_ops_query(body)
                    return
                if path == "/green_wave/validate":
                    self._handle_green_wave_post("validate", body)
                    return
                if path == "/green_wave/update":
                    self._handle_green_wave_post("update", body)
                    return
                if path == "/green_wave/delete":
                    self._handle_green_wave_post("delete", body)
                    return
                if path.startswith(CONFIG_PATH_PREFIXES) and self._try_handle_config("POST", body):
                    return
                # 兜底：除已知路由外，任意路径的 POST 都视为雷达/博研数据上报
                # （历史协议兼容：设备直打任意路径，body 为 dict/list 即接入管线）
                if not isinstance(body, (dict, list)):
                    self._send_json(400, {"error": "Unsupported radar data format"})
                    return

                try:
                    runtime_server.ingestor.ingest_http(body)
                except Exception:
                    runtime_server._error("处理雷达数据失败", exc_info=True)
                    self._send_json(500, {"error": "internal server error"})
                    return
                self._send_json(200, {"status": "success", "message": "Radar data received"})

            def do_PATCH(self):
                with business:
                    self._do_PATCH()

            def _do_PATCH(self):
                if self._reject_cross_origin_request():
                    return
                path = urlparse(self.path).path
                if self._service_unavailable(path):
                    return
                body = self._read_json_body()
                if body is None:
                    return
                if path.startswith("/green_wave/") and path.endswith("/enabled"):
                    segment = path[len("/green_wave/"):-len("/enabled")]
                    self._handle_green_wave_patch(segment, body)
                    return
                self._send_json(404, {"error": "not found"})

            def do_DELETE(self):
                with business:
                    self._do_DELETE()

            def _do_DELETE(self):
                if self._reject_cross_origin_request():
                    return
                path = urlparse(self.path).path
                if self._try_handle_config("DELETE", None):
                    return
                if path.startswith("/green_wave/"):
                    segment = path[len("/green_wave/"):]
                    if segment in ("validate", "update", "delete"):
                        self._send_json(405, {"error": f"Method DELETE not allowed for /green_wave/{segment}"})
                        return
                    self._send_json(501, {"error": "彻底删除暂未实现：请改用 POST /green_wave/delete 停用，或由 lib 新增删除函数"})
                    return
                self._send_json(404, {"error": "not found"})

            def do_GET(self):
                if self._reject_cross_origin_request():
                    return
                parsed = urlparse(self.path)
                if self._service_unavailable(parsed.path):
                    return
                if parsed.path in ("/ops", "/api/agent/observability"):
                    if not ip_address(self.client_address[0]).is_loopback or not runtime_server._monitor:
                        self._send_json(403, {"error": "仅供已启用本机绑定的开发实例使用"})
                    elif parsed.path == "/ops":
                        self._send_html(runtime_server._read_frontend_file("ops.html"))
                    else:
                        scope = runtime_server._query_scope(self.headers)
                        if not scope:
                            self._send_json(401, {"error": "需要有效的本机令牌"})
                        elif parsed.query:
                            try:
                                result = runtime_server._monitor.inspect(scope, _usage_params(parsed.query))
                            except ValueError:
                                self._send_json(400, {"error": "评测筛选条件无效"})
                            except LookupError:
                                self._send_json(404, {"error": "评测记录不可用"})
                            else:
                                self._send_json(200, result)
                        else:
                            self._send_json(200, runtime_server._monitor.snapshot(scope))
                    return
                if parsed.path in _USAGE_PATHS:
                    self._handle_usage(parsed.query, details=_USAGE_PATHS[parsed.path])
                    return
                with business:
                    self._do_GET(parsed.path)

            def _handle_usage(self, query: str, *, details: bool):
                if not ip_address(self.client_address[0]).is_loopback:
                    self._send_json(403, {"error": "仅限本机运维查询"})
                    return
                meter = getattr(runtime_server.agent_harness, "model_usage", None)
                if meter is None:
                    self._send_json(503, {"error": "模型用量统计未启用"})
                    return
                try:
                    params = _usage_params(query)
                except ValueError:
                    self._send_json(400, {"error": "查询参数格式错误，名称和值不能为空，参数不能重复"})
                    return
                if not usage_query.acquire(blocking=False):
                    self._send_json(429, {"error": "上一次用量查询仍在处理，请稍后再试"})
                    return
                try:
                    status, payload = 200, meter.query(params, details=details)
                except ValueError as error:
                    status, payload = 400, {"error": str(error)}
                except Exception:
                    status, payload = 503, {"error": "模型用量统计暂不可用"}
                finally:
                    usage_query.release()
                self._send_json(status, payload)

            def _do_GET(self, path: str):
                if path in {"/", "/index.html"}:
                    self._send_html(runtime_server._read_frontend_file("index.html"))
                    return
                if path == "/health":
                    self._send_json(200, runtime_server._health_payload())
                    return
                if path == "/api/controller-heartbeats":
                    if not ip_address(self.client_address[0]).is_loopback:
                        self._send_json(403, {"error": "仅限本机运维查询"})
                        return
                    self._send_json(200, runtime_server.query_service.get_controller_heartbeats())
                    return
                if path == "/api/agent/calls":
                    self._send_json(
                        200,
                        runtime_server._agent_call_log(parse_qs(urlparse(self.path).query)),
                    )
                    return
                if path == "/api/green-wave/status":
                    self._send_json(200, runtime_server._green_wave_status())
                    return
                if path == "/api/green-wave/config":
                    self._send_json(200, runtime_server._green_wave_config())
                    return
                if path == "/api/green-wave/plan":
                    self._send_json(200, runtime_server._green_wave_plan())
                    return
                if path.startswith("/api/green-wave/config/"):
                    self._send_json(200, runtime_server._green_wave_config(path.rsplit("/", 1)[-1]))
                    return
                if path == "/green_wave":
                    parsed = urlparse(self.path)
                    full = bool(parsed.query) and "false" not in parsed.query.lower()
                    self._send_json(200, runtime_server._green_wave_list(full=full))
                    return
                if path.startswith("/green_wave/"):
                    segment = path[len("/green_wave/"):]
                    if segment in ("validate", "update", "delete"):
                        self._send_json(405, {"error": f"Use POST for /green_wave/{segment}"})
                        return
                    self._send_json(200, runtime_server._green_wave_get(segment))
                    return
                if path == "/api/signal-timing":
                    self._send_json(405, {"error": "Use POST for signal timing requests"})
                    return
                if path == "/api/agent/signal-timing":
                    self._send_json(405, {"error": "Use POST for agent signal timing requests"})
                    return
                if path == "/api/agent/control-process":
                    self._send_json(405, {"error": "Use POST for control process requests"})
                    return
                if path == "/api/agent/tools":
                    self._send_json(405, {"error": "Use POST for multi-tool routing requests"})
                    return
                if path == "/api/agent/query":
                    self._send_json(405, {"error": "Use POST for autonomous agent query requests"})
                    return
                if path.startswith(CONFIG_PATH_PREFIXES) and self._try_handle_config("GET", None):
                    return
                self._send_json(200, runtime_server._health_payload())

            def _dispatch_generate(self, generate_fn, label: str, body: Any, *, query=False) -> None:
                if not isinstance(body, dict):
                    self._send_json(400, {"error": "Request body must be an object"})
                    return
                if query and not investigation.acquire(blocking=False):
                    self._send_json(429, {"error": "上一次运维查询仍在处理，请稍后再试"})
                    return
                try:
                    status, payload = 200, generate_fn(body)
                except ValueError as error:
                    status, payload = 400, {"error": str(error)}
                except Exception:
                    runtime_server._error("生成 %s 失败", label, exc_info=True)
                    status, payload = 500, {"error": "internal server error"}
                finally:
                    # 查询完成就释放名额，客户端读完响应立即追问时，写线程可能还没有退出。
                    if query:
                        investigation.release()
                self._send_json(status, payload)

            def _handle_signal_timing(self, body: Any) -> None:
                self._dispatch_generate(runtime_server._generate_signal_timing, "单路口信号方案", body)

            def _handle_qwen_signal_timing(self, body: Any) -> None:
                self._dispatch_generate(runtime_server._generate_qwen_signal_timing, "Qwen 信号方案", body, query=True)

            def _handle_control_process(self, body: Any) -> None:
                self._dispatch_generate(runtime_server._generate_control_process, "放行控制流程", body, query=True)

            def _handle_qwen_tools(self, body: Any) -> None:
                self._dispatch_generate(runtime_server._generate_qwen_tools, "多工具路由", body, query=True)

            def _handle_ops_query(self, body: Any) -> None:
                self._dispatch_generate(
                    lambda request: runtime_server._generate_ops_query(request, self.headers), "总控只读查询", body, query=True
                )

            def _handle_green_wave_post(self, action: str, body: Any) -> None:
                if not isinstance(body, dict):
                    self._send_json(400, {"error": "Request body must be an object"})
                    return
                try:
                    if action == "validate":
                        payload = runtime_server._green_wave_validate(body)
                    elif action == "update":
                        payload = runtime_server._green_wave_update(body)
                    else:
                        payload = runtime_server._green_wave_delete(body)
                except ValueError as error:
                    self._send_json(400, {"error": str(error)})
                    return
                except Exception:
                    runtime_server._error("处理绿波操作失败: %s", action, exc_info=True)
                    self._send_json(500, {"error": "internal server error"})
                    return
                self._send_json(200, payload)


            def _handle_green_wave_patch(self, segment: str, body: Any) -> None:
                if not isinstance(body, dict):
                    self._send_json(400, {"error": "Request body must be an object"})
                    return
                try:
                    payload = runtime_server._green_wave_set_enabled(segment, body)
                except ValueError as error:
                    self._send_json(400, {"error": str(error)})
                    return
                except Exception:
                    runtime_server._error("处理绿波开关失败", exc_info=True)
                    self._send_json(500, {"error": "internal server error"})
                    return
                self._send_json(200, payload)

            def _read_json_body(self):
                # 本地调查窗口也覆写并复用此无参入口。
                ops_query = self.command == "POST" and urlparse(self.path).path == "/api/agent/query"
                if ops_query:
                    lengths = self.headers.get_all("Content-Length", [])
                    if ("Transfer-Encoding" in self.headers or len(lengths) != 1
                            or not lengths[0].isascii() or not lengths[0].isdigit() or len(lengths[0]) > 18):
                        self.close_connection = True
                        self._send_json(400, {"error": "Invalid query body length"})
                        return
                content_length = int(self.headers.get("Content-Length", 0))
                if content_length == 0:
                    self._send_json(400, {"error": "Empty request body"})
                    return None
                try:
                    text = self.rfile.read(content_length).decode("utf-8")
                    # 交通接收、配置和协调接口沿用原报文契约。
                    return decode_object(text) if ops_query else json.loads(text)
                except json.JSONDecodeError as error:
                    self._send_json(400, {"error": f"Invalid JSON: {error}"})
                    return None
                except (ValueError, RecursionError):
                    if not ops_query:
                        raise
                    self._send_json(400, {"error": "Invalid query JSON object or duplicate key"})
                    return None

            def _try_handle_config(self, method, body) -> bool:
                try:
                    outcome = runtime_server.config_service.handle_request(method, self.path, body)
                except Exception:
                    runtime_server._error("配置接口处理失败", exc_info=True)
                    self._send_json(500, {"status": "error", "reason": "internal server error"})
                    return True
                if outcome is None:
                    return False
                status_code, payload = outcome
                self._send_json(status_code, payload)
                return True

            def _reject_cross_origin_request(self) -> bool:
                origin = self.headers.get("Origin")
                host = self.headers.get("Host")
                if not runtime_server._is_cross_origin_request(origin, host):
                    return False
                runtime_server._warning(
                    "已拦截跨域请求: origin=%s host=%s path=%s",
                    origin,
                    host,
                    self._log_path(),
                )
                self._send_json(403, {"error": "Cross-origin requests are not allowed"})
                return True

            def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status_code)
                if status_code == 405 and urlparse(self.path).path in _USAGE_PATHS:
                    self.send_header("Allow", "GET")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_html(self, html: str) -> None:
                body = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _log_path(self):
                target = getattr(self, "path", "")
                path = urlparse(target).path
                return path if path in _PRIVATE_PATHS else target

            def log_message(self, format, *args):
                message = format % args
                if getattr(self, "path", None) and "?" in self.path:
                    message = message.replace(self.path, self._log_path())
                runtime_server._info("HTTP 访问: %s", message)

        return RuntimeRequestHandler

    def _health_payload(self) -> dict[str, Any]:
        return {
            "status": "running",
            "service": "aitc_runtime_http",
            "radar_cache_size": self.query_service.get_runtime_size(DataKind.RADAR),
            "data_quality": self.query_service.get_data_quality_snapshot(),
        }

    def _read_frontend_file(self, filename: str) -> str:
        path = self._frontend_dir / filename
        if not path.exists():
            return "<html><body><h1>AITC</h1></body></html>"
        return path.read_text(encoding="utf-8")

    def _generate_signal_timing(self, body: dict[str, Any]) -> dict[str, Any]:
        return self.traffic_handlers.signal_timing(body)

    def _generate_qwen_signal_timing(self, body: dict[str, Any]) -> dict[str, Any]:
        return self.agent_harness.handle("agent.signal_timing", body)

    def _generate_control_process(self, body: dict[str, Any]) -> dict[str, Any]:
        return self.agent_harness.handle("control_process", body)

    def _generate_qwen_tools(self, body: dict[str, Any]) -> dict[str, Any]:
        return self.agent_harness.handle("agent.tools", body)

    def _query_scope(self, headers):
        if self._session_scope is not None and headers is not None:
            try:
                value = self._session_scope(headers)
                if isinstance(value, str) and value.strip() and len(value) <= 512:
                    return value
            except Exception:
                self._warning("总控会话绑定不可用，本轮不能使用人工确认")
        return None

    def _generate_ops_query(self, body: dict[str, Any], headers=None) -> dict[str, Any]:
        scope = self._query_scope(headers)
        planner = getattr(getattr(self.agent_harness, "ops_agent", None), "planning", False)
        if planner and body.get("intent", "ops_query") == "ops_query" and "request_text" in body:
            body = {"memory": {"new": True}, **body}
        if "memory" in body or "approval" in body:
            from agents.ops_conversation import handle_conversation
            reply = handle_conversation(self.agent_harness, body, self._ops_memory, scope)
        else:
            reply = self.agent_harness.handle_query(body)
        if scope and self._monitor:
            self._monitor.record(scope, reply)
        return reply

    def _agent_call_log(self, query: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """返回 Agent Harness 最近调用记录（可观测性）。"""
        query = query or {}
        try:
            limit = int((query.get("limit") or ["20"])[0])
        except (TypeError, ValueError):
            limit = 20
        calls = self.agent_harness.recent_calls(limit=limit)
        return {"status": "success", "count": len(calls), "calls": calls}

    def _green_wave_status(self) -> dict[str, Any]:
        return self.traffic_handlers.green_wave_status({})

    def _green_wave_config(self, corridor_id: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if corridor_id:
            payload["corridor_id"] = corridor_id
        return self.traffic_handlers.green_wave_config(payload)

    def _green_wave_plan(self) -> dict[str, Any]:
        return self.traffic_handlers.green_wave_plan({})

    def _green_wave_list(self, full: bool = False) -> dict[str, Any]:
        return self.traffic_handlers.green_wave_list({"full": full})

    def _green_wave_get(self, segment_id: str) -> dict[str, Any]:
        return self.traffic_handlers.green_wave_get({"corridor_id": segment_id})

    def _green_wave_validate(self, body: Any) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise ValueError("Request body must be an object")
        return self.traffic_handlers.green_wave_validate(body)

    def _green_wave_update(self, body: Any) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise ValueError("Request body must be an object")
        return self.traffic_handlers.green_wave_update(body)

    def _green_wave_delete(self, body: Any) -> dict[str, Any]:
        if not isinstance(body, dict) or "corridor_id" not in body:
            raise ValueError("Request body must contain corridor_id")
        return self.traffic_handlers.green_wave_delete({"corridor_id": str(body["corridor_id"])})

    def _green_wave_set_enabled(self, segment_id: str, body: Any) -> dict[str, Any]:
        if not isinstance(body, dict) or "enabled" not in body or not isinstance(body["enabled"], bool):
            raise ValueError("Request body must contain boolean enabled")
        return self.traffic_handlers.green_wave_enabled({"corridor_id": segment_id, "enabled": body["enabled"]})

    @staticmethod
    def _is_cross_origin_request(origin: str | None, host: str | None) -> bool:
        if not origin:
            return False
        try:
            origin_host = (urlparse(origin).netloc or "").lower()
        except ValueError:
            return True
        return not origin_host or origin_host != (host or "").lower()
