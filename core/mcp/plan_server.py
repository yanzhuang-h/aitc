"""单口 plan-v1 工厂。只接入宿主绑定的结果查询，不启动服务、不创建仓或全量工具。"""
from copy import deepcopy

from contracts.observation import GENERATED, parameters
from contracts.read_scope import SCOPE_META, SCOPE_URI, plan_scope
from core.queries.diagnostics import ScopedDiagnostics
from . import plans


def create_plan_server(registry, *, plan_scope_provider):
    if (not callable(plan_scope_provider) or registry is None or registry.names() != [GENERATED]):
        raise ValueError("受限试点只允许单口结果仓查询")
    spec, = registry.all_specs()
    if spec.parameters != parameters(GENERATED):
        raise ValueError("受限试点参数必须符合单口契约")

    from mcp.server.mcpserver import MCPServer
    from mcp.types import Tool

    scoped = ScopedDiagnostics(registry, lambda: plan_scope(plan_scope_provider()))
    invoke = plans.plan_caller(scoped, SCOPE_META)

    class PlanServer(MCPServer):
        async def list_tools(self):
            # 直接发布注册表约束，避免 SDK 根据回调类型二次推断或注册未核权的处理器。
            return [Tool(name=spec.name, description=spec.description, input_schema=deepcopy(spec.parameters))]

        async def call_tool(self, name, arguments, context=None):
            return await invoke(name, arguments, context)

    server = PlanServer(
        "aitc",
        # SDK 会调用 basicConfig，不能因此在独立 Core 打开 INFO 流量明细。
        log_level="WARNING",
        instructions="AITC 只读诊断与查询。只能查证已有交通、配时及学习记录。",
    )
    plans.register_scope(server, SCOPE_URI, scoped.checked_scope)
    return server
