"""回环 MCP 查询客户端。旧宿主仍可显式导入已迁入 Core 的 PlanBridge。"""
import asyncio
import json
import re
from threading import BoundedSemaphore

from app.core.models.tool_response import plan_reply
from contracts.observation import GENERATED
from contracts.read_scope import (
    PLAN_HOST as _HOST, PLAN_RESPONSE_LIMIT as _LIMIT, SCOPE_META, SCOPE_URI, check_plan_limits, check_plan_token,
)
from .ops_mcp import parse_scope
from .ops_projection import _link
from .ops_trace import step


def __getattr__(name):
    if name == "PlanBridge":
        from core.mcp.bridge import PlanBridge

        return PlanBridge
    raise AttributeError(name)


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
        check_plan_limits(port, max_clients, timeout)
        check_plan_token(token)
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
