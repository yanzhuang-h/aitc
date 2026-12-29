"""总控与 Core 的只读边界。进程内直接使用本地处理器，跨进程只传工具名和结构化参数。"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Mapping, Protocol

from contracts.observation import GENERATED, TOOLS, parameters
from contracts.tool_response import ToolResponse
from infra.tool_registry import ToolRegistry
from contracts.read_scope import ROUND_PARAMS, ROUND_TOOLS, ReadScope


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


def register_observations(registry, *, backend, plan_only=False, local=None):
    """整包提供本地处理器或远端后端。单口登录只能绑定远端的最新入仓方案。"""
    if backend is None:
        if plan_only:
            raise ValueError("独立试点缺少查询后端")
        if local is None:
            raise ValueError("缺少本地观测处理器")
    for name in (GENERATED,) if plan_only else TOOLS:
        schema = parameters(name)
        handler = local[name] if backend is None else None
        registry.register(name, TOOLS[name][0], schema, read_handler(name, schema, handler, backend))


def register_diagnostics(registry, service=None, *, backend: OpsReadBackend | ToolRegistry | None = None):
    """本地交给 Core。指定远端时仅按契约绑定，禁止读取本地证据。"""
    if backend is None:
        from core.queries.diagnostics import register_local_diagnostics

        return register_local_diagnostics(registry, service)
    register_observations(registry, backend=backend)
    for name, description in ROUND_TOOLS.items():
        registry.register(name, description, ROUND_PARAMS, read_handler(name, ROUND_PARAMS, None, backend))
    return registry


def __getattr__(name):
    # 只有旧整包明确请求服务端类型时才加载 Core。独立 Agent 不装 Core。
    if name in ("ScopedDiagnostics", "authorized_diagnostics"):
        from core.queries import diagnostics

        return getattr(diagnostics, name)
    raise AttributeError(name)
