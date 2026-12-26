"""总控与 Core 的只读边界。进程内直接使用本地处理器，跨进程只传工具名和结构化参数。"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from types import MappingProxyType
from typing import Any, Mapping, Protocol

from app.core.models import ToolResponse
from app.core.tool_registry import ToolRegistry


@dataclass(frozen=True)
class ReadScope:
    """由数据所属 Core 按当前主体生成。revision 应覆盖配置和本次读取的归档版本。"""

    source: str
    revision: str
    roads: Mapping[str, str]
    tools: frozenset[str]
    all_roads: bool = False

    def __post_init__(self):
        from .ops_routing import DIAGNOSTICS

        if (not all(isinstance(x, str) and x.strip() for x in (self.source, self.revision))
                or not isinstance(self.roads, Mapping) or type(self.all_roads) is not bool
                or not all(isinstance(k, str) and re.fullmatch("[0-9]{1,16}", k)
                           and isinstance(v, str) for k, v in self.roads.items())
                or not isinstance(self.tools, (set, frozenset)) or not self.tools <= DIAGNOSTICS):
            raise ValueError("Core 只读范围无效")
        object.__setattr__(self, "roads", MappingProxyType(dict(self.roads)))
        object.__setattr__(self, "tools", frozenset(self.tools))

    @property
    def ref(self):
        payload = [self.source, self.revision, dict(self.roads), sorted(self.tools), self.all_roads]
        return sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

    def permits(self, name, args):
        if name not in self.tools:
            return False
        if args.get("all_roads") is True:
            return self.all_roads and "cross_id" not in args
        return args.get("cross_id") in self.roads


class OpsReadBackend(Protocol):
    """远端适配器必须在同一授权会话取目录和读数据。业务侧再次检查范围。"""

    def scope(self) -> ReadScope: ...

    def invoke_scoped(self, name: str, arguments: Mapping[str, Any], *, expected_scope: str) -> dict: ...


def current_scope(backend):
    # ToolRegistry 是既有进程内调用。其他来源缺少权限信息时绝不回读本机目录。
    if backend is None or isinstance(backend, ToolRegistry):
        return None
    try:
        scope = backend.scope()
        if type(scope) is ReadScope:
            return scope
    except Exception:
        # 授权服务的异常可包含内部地址和凭据。
        pass
    raise ValueError("无法核实 Core 路口目录与授权，请重新查询。")


class ScopedDiagnostics:
    """Core 侧契约实现。由宿主绑定同一数据源的只读注册表与动态授权提供方。"""

    def __init__(self, registry: ToolRegistry, scope):
        from jsonschema import Draft202012Validator

        self._registry, self.scope = registry, scope
        self._validators = {
            spec.name: Draft202012Validator(spec.parameters, format_checker=Draft202012Validator.FORMAT_CHECKER)
            for spec in registry.all_specs()
        }

    def invoke_scoped(self, name, arguments, *, expected_scope):
        # 不能假设请求一定来自已经校验过参数的 Agent。
        validator = self._validators.get(name)
        if validator is None or not validator.is_valid(arguments):
            raise ValueError("Core 查询参数不符合只读工具契约")
        scope = current_scope(self)
        if scope.ref != expected_scope or not scope.permits(name, arguments):
            raise PermissionError("Core 只读范围已变化")
        reply = self._registry.invoke(name, arguments)
        if current_scope(self).ref != expected_scope:
            raise PermissionError("查询期间 Core 只读范围已变化")
        return reply


# 工具 Schema 不携带权限字段。只在同步 registry.invoke 栈内传递宿主核实的版本。
_expected = ContextVar("ops_expected_scope", default=None)


@contextmanager
def bind_scope(ref):
    token = _expected.set(ref)
    try:
        yield
    finally:
        _expected.reset(token)


def read_handler(name, schema, local, backend: OpsReadBackend | ToolRegistry | None):
    """工具名由只读注册表绑定。指定后端不可用时不能改查当前进程的缓存或文件。"""
    if backend is None:
        return local

    from jsonschema import Draft202012Validator

    validator = Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)

    def read(**arguments):
        if not validator.is_valid(arguments):
            raise ValueError("只读查询参数不符合工具契约")
        scope = current_scope(backend)
        expected = _expected.get()
        if expected is not None and (scope is None or expected != scope.ref):
            raise PermissionError("Core 授权或配置已变化")
        if scope is None:
            reply = backend.invoke(name, arguments)
        elif scope.permits(name, arguments):
            reply = backend.invoke_scoped(name, arguments, expected_scope=scope.ref)
        else:
            raise PermissionError("超出 Core 只读范围")
        if not isinstance(reply, dict) or reply.get("status") != "ok":
            return ToolResponse.error("只读数据服务查询失败。").to_dict()
        data, summary = reply.get("data"), reply.get("summary")
        if not isinstance(data, dict) or not isinstance(data.get("status"), str) or not isinstance(summary, str):
            return ToolResponse.error("只读数据服务响应不完整。").to_dict()
        # 查询 Trace、会话和授权由当前宿主管理，不接收后端透传的 meta。
        return ToolResponse.ok(summary, data).to_dict()

    return read


def authorized_diagnostics(service, *, allowed_tools):
    """供 Core 将宿主授权的只读子集传给 create_mcp_server，不接受客户端工具定义。

    service 应为 Core 在用的查询层，便于读取同一个结果仓。会话鉴权由挂载方负责。
    """
    from .ops_routing import DIAGNOSTICS
    from .tools import DataQueryTools

    allowed = frozenset(allowed_tools)
    if service is None or not allowed <= DIAGNOSTICS:
        raise ValueError("需要 Core 查询层和已授权的诊断工具")
    local = DataQueryTools.register_diagnostics(ToolRegistry(), service)
    registry = ToolRegistry()
    for spec in local.all_specs():
        if spec.name in allowed:
            registry.register(spec.name, spec.description, spec.parameters, spec.handler)
    return registry
