"""只绑定宿主核验过的单口查询与授权。这里不创建结果仓、客户端或监听端口。"""
import json


def plan_caller(scoped, meta_key):
    """保留 SDK 的线程切换与请求上下文，授权版本由每次请求提供。"""
    from anyio import to_thread
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import CallToolResult, TextContent

    async def call(name, arguments, context):
        try:
            meta = context.request_context.meta or {}
            result = await to_thread.run_sync(
                lambda: scoped.invoke_scoped(name, arguments, expected_scope=meta.get(meta_key))
            )
            body = json.dumps(result, ensure_ascii=False, allow_nan=False)
        except Exception:
            raise ToolError("Core 授权核对或查询失败") from None
        return CallToolResult(content=[TextContent(type="text", text=body)])

    return call


def register_scope(server, uri, current):
    """每次读取都向宿主核实当前主体，不保存上一次请求的范围。"""
    from mcp.server.mcpserver.resources import FunctionResource

    def read_scope():
        scope = current()
        return dict(source=scope.source, revision=scope.revision, roads=dict(scope.roads),
                    tools=sorted(scope.tools), all_roads=scope.all_roads)

    # 固定 URI 无入参。装饰器的 validate_call 不接受 Cython 函数。
    # SDK 仍在读取时调度回调，不能把注册时的授权做成静态文本。
    server.add_resource(FunctionResource(
        uri=uri, name="read_scope", description="", mime_type="application/json", fn=read_scope,
    ))
