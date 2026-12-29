"""宿主绑定的只读注册表。单口读取只使用注入的查询层，不装配客户端或新业务仓。"""

from contracts.tool_response import ToolResponse, plan_reply
from infra.tool_registry import ToolRegistry
from contracts.observation import GENERATED, TOOLS, parameters
from contracts.read_scope import DIAGNOSTICS, ROUND_PARAMS, ROUND_TOOLS, SEND, WAVE, WHY, ReadScope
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

    return register_local_diagnostics(registry, service, allowed=allowed)


def query_round_send(cross_id, date, time, batch_id=None, platform_greens=None):
    return _round_result(cross_id, date, time, batch_id, platform_greens, "send")


def query_round_green_wave(cross_id, date, time, batch_id=None, platform_greens=None):
    return _round_result(cross_id, date, time, batch_id, platform_greens, "green_wave")


def diagnose_round(cross_id, date, time, batch_id=None, platform_greens=None):
    return _round_result(cross_id, date, time, batch_id, platform_greens, "why")


def _round_result(cross_id, date, time, batch_id, platform_greens, question):
    from .round_diagnosis import diagnose_round, operator_summary

    data = diagnose_round(cross_id, date, time, batch_id, platform_greens, question)
    return ToolResponse.ok(summary=operator_summary(data), data=data).to_dict()


_ROUND_HANDLERS = {SEND: query_round_send, WAVE: query_round_green_wave, WHY: diagnose_round}


def register_local_diagnostics(registry, service=None, *, allowed=DIAGNOSTICS):
    """整包已有查询层提供本地证据。未授权的工具不绑定处理器。"""
    if allowed & TOOLS.keys():
        from .observations import _local_handlers

        handlers = _local_handlers(service)
        for name in TOOLS:
            if name in allowed:
                registry.register(name, TOOLS[name][0], parameters(name), handlers[name])
    for name, description in ROUND_TOOLS.items():
        if name in allowed:
            registry.register(name, description, ROUND_PARAMS, _ROUND_HANDLERS[name])
    return registry
