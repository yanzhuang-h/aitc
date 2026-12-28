"""宿主绑定的只读注册表。单口读取只使用注入的查询层，不装配客户端或新业务仓。"""

from app.core.models.tool_response import plan_reply
from app.core.tool_registry import ToolRegistry
from contracts.observation import GENERATED, TOOLS, parameters
from contracts.read_scope import DIAGNOSTICS, ReadScope
from . import plans


class ScopedDiagnostics:
    """Core 侧契约实现。由宿主绑定同一数据源的只读注册表与动态授权提供方。"""

    def __init__(self, registry: ToolRegistry, scope):
        from jsonschema import Draft202012Validator

        self._registry, self.scope = registry, scope
        self._validators = {
            spec.name: Draft202012Validator(spec.parameters, format_checker=Draft202012Validator.FORMAT_CHECKER)
            for spec in registry.all_specs()
        }

    def checked_scope(self):
        try:
            current = self.scope()
            if type(current) is ReadScope:
                return current
        except Exception:
            # 不能将宿主内部错误或凭据返回调用端。
            pass
        raise ValueError("无法核实 Core 路口目录与授权，请重新查询。")

    def invoke_scoped(self, name, arguments, *, expected_scope):
        # 不能假设请求一定来自已经校验过参数的 Agent。
        validator = self._validators.get(name)
        if validator is None or not validator.is_valid(arguments):
            raise ValueError("Core 查询参数不符合只读工具契约")
        scope = self.checked_scope()
        if scope.ref != expected_scope or not scope.permits(name, arguments):
            raise PermissionError("Core 只读范围已变化")
        reply = self._registry.invoke(name, arguments)
        if self.checked_scope().ref != expected_scope:
            raise PermissionError("查询期间 Core 只读范围已变化")
        return reply


def authorized_diagnostics(service, *, allowed_tools):
    """供 Core 将宿主授权的只读子集传给 create_mcp_server，不接受客户端工具定义。

    service 应为 Core 在用的查询层，便于读取同一个结果仓。会话鉴权由挂载方负责。
    """
    allowed = frozenset(allowed_tools)
    if service is None or not allowed <= DIAGNOSTICS:
        raise ValueError("需要 Core 查询层和已授权的诊断工具")
    registry = ToolRegistry()
    if allowed == {GENERATED}:
        def generated(cross_id):
            from datahub.archive import verified_day

            return plan_reply(cross_id, *plans.latest_plan(service, cross_id, archived=bool(verified_day())))

        registry.register(GENERATED, TOOLS[GENERATED][0], parameters(GENERATED), generated)
        return registry

    # 保留原整包及历史 stdio 宿主按清单选择其他诊断的能力。
    from agents.tools import DataQueryTools

    local = DataQueryTools.register_diagnostics(ToolRegistry(), service)
    for spec in local.all_specs():
        if spec.name in allowed:
            registry.register(spec.name, spec.description, spec.parameters, spec.handler)
    return registry
