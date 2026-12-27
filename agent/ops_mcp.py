"""只读单口试点。连接由可信宿主建立，查询参数中没有命令、端点或授权信息。"""

import json
import math
from functools import partial

from anyio.from_thread import BlockingPortal
from mcp import Client, StdioServerParameters

from agents.observation_contract import GENERATED
from agents.ops_backend import ReadScope


SCOPE_URI = "aitc://core/read-scope"
SCOPE_META = "aitc/scope-ref"


def plan_scope(scope):
    if type(scope) is not ReadScope or scope.tools != {GENERATED} or scope.all_roads or len(scope.roads) != 1:
        raise PermissionError("需要单口结果仓查询授权")
    return scope


def parse_scope(reply):
    item, = reply.contents
    if str(item.uri) != SCOPE_URI:
        raise ValueError("Core 授权目录不匹配")
    fields = json.loads(item.text)
    if fields["tools"] != [GENERATED] or fields["all_roads"] is not False:
        raise PermissionError("Core 只读试点授权无效")
    fields["tools"] = frozenset(fields["tools"])
    return plan_scope(ReadScope(**fields))


class StdioPlanBackend:
    """宿主在同一个 AnyIO portal 上保持已连接的 MCP Client，退出会话后不重连。"""

    def __init__(self, client: Client, portal: BlockingPortal):
        timeout = client.read_timeout_seconds
        if (not isinstance(client.server, StdioServerParameters) or type(timeout) not in (float, int)
                or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("需要设置读取超时的 stdio 连接")
        self._client, self._portal = client, portal

    def scope(self) -> ReadScope:
        reply = self._portal.call(partial(self._client.read_resource, SCOPE_URI, cache_mode="bypass"))
        return parse_scope(reply)

    def invoke_scoped(self, name, arguments, *, expected_scope):
        if name != GENERATED or set(arguments) != {"cross_id"}:
            raise PermissionError("仅允许查询单口最新入仓方案")
        reply = self._portal.call(partial(self._client.call_tool, name, dict(arguments),
                                          meta={SCOPE_META: expected_scope}))
        if reply.is_error:
            raise PermissionError("Core 拒绝查询或结果不可用")
        item, = reply.content
        result = json.loads(item.text)
        if result["data"]["cross_id"] != arguments["cross_id"]:
            raise ValueError("Core 返回路口不匹配")
        return result
