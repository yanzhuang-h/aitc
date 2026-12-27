"""AITC 只读 MCP 服务器。

默认提供兼容的数据读取及诊断。仅需诊断的宿主请加 --diagnostics-only。
独立进程使用自己的缓存，读取 Core 实时结果需由 Core 注入查询服务。

启动方式（stdio，默认，WSL `.venv`）::

    .venv/bin/python agents/mcp_server.py

外部 MCP 客户端配置示例（mcp.json / claude_desktop_config.json）::

    {
      "mcpServers": {
        "aitc": {
          "command": "<项目根目录>/.venv/bin/python",
          "args": ["agents/mcp_server.py"],
          "cwd": "<项目根目录>"
        }
      }
    }
"""

from __future__ import annotations

import copy
import inspect
import json
import logging
import sys
from pathlib import Path
from typing import Any

# 以独立进程启动时，保证能 import 项目根目录的顶层模块（Lambdas 等）。
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if __name__ == "__main__" and sys.path[0] == str(Path(__file__).resolve().parent):
    sys.path.pop(0)  # 独立脚本的 agents/tools.py 会遮蔽顶层 tools 命名空间。
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))


from agents.ops_agent import OpsAgent
from agents.ops_routing import DIAGNOSTICS, missing_fields
from agents.tools import DataQueryTools
from app.config import RuntimeSettings
from app.core.tool_registry import ToolRegistry
from datahub import (
    ConfigService,
    DataKind,
    DataQualityMonitor,
    LongTermMemory,
    MemoryQueryLayer,
    ResultWarehouse,
    ShortTermMemory,
)

logger = logging.getLogger("aitc.mcp")

#: JSON Schema 类型到 Python 注解的映射，用于生成 MCP 工具参数签名。
_TYPE_MAP: dict[str, type] = {
    "string": str,
    "number": float,
    "integer": int,
    "boolean": bool,
    "array": list,
    "object": dict,
}


def build_unified_registry(settings: RuntimeSettings | None = None) -> ToolRegistry:
    """保留旧客户端读取接口，独立启动时不装配控制策略。"""
    settings = (settings or RuntimeSettings.from_environment(optional_model=True)).validate_core()
    cache = ShortTermMemory({
        DataKind.FLOW: 600, DataKind.QUEUE: 240, DataKind.STAGE: 600,
        DataKind.EXTEND: 600, DataKind.ONLINE: 1800, DataKind.LATEST: 1800,
        DataKind.RADAR: 600, DataKind.BOYAN: 600,
    })
    config_service = ConfigService()
    warehouse = ResultWarehouse()
    repository = LongTermMemory(root=settings.runtime_data_dir)
    quality_monitor = DataQualityMonitor()
    query_service = MemoryQueryLayer(
        short_term_memory=cache,
        result_warehouse=warehouse,
        config_service=config_service,
        long_term_memory=repository,
        quality_monitor=quality_monitor,
    )
    return DataQueryTools(query_service, read_only=True).registry


def _tool_callable(spec, registry: ToolRegistry, diagnostics: OpsAgent):
    """把 ToolSpec 转成 MCPServer 可注册的调用函数（携带生成 schema 的签名）。"""

    def _diagnose(**kwargs):
        # SDK 为同步函数安排工作线程并传播 ContextVar，归档扫描不能阻塞 stdio 主循环。
        try:
            return diagnostics.run({k: v for k, v in kwargs.items() if v is not None}, known=spec.name)
        except ValueError as exc:
            # 入参校验仅返回宿主提示，工具内部异常已在 OpsAgent 脱敏。
            return {"status": "error", "message": str(exc)}
        except Exception as exc:
            return {"status": "error", "message": type(exc).__name__}

    async def _legacy(**kwargs):
        try:
            result = registry.invoke(spec.name, {k: v for k, v in kwargs.items() if v is not None})
        except Exception as exc:
            logger.exception("MCP 工具调用失败: %s", spec.name)
            return {"status": "error", "message": f"{type(exc).__name__}: {exc}"}
        return result if isinstance(result, dict) else {"status": "ok", "data": result}

    _invoke = _diagnose if spec.name in DIAGNOSTICS else _legacy
    # 部分旧工具只有 **kwargs。签名仅供 SDK 绑定参数，描述和约束直接使用注册表。
    required = spec.parameters.get("required", ())
    _invoke.__signature__ = inspect.Signature(
        inspect.Parameter(key, inspect.Parameter.KEYWORD_ONLY,
                          default=inspect.Parameter.empty if key in required else None,
                          annotation=_TYPE_MAP.get(info.get("type"), Any))
        for key, info in spec.parameters.get("properties", {}).items()
    )
    return _invoke


def create_mcp_server(registry: ToolRegistry | None = None, *, plan_scope_provider=None):
    """拒绝包含未授权能力的注册表，不自动向外提供新工具。"""
    from jsonschema import Draft202012Validator
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError

    scoped = None
    if plan_scope_provider is not None:
        from anyio import to_thread
        from mcp.types import CallToolResult, TextContent
        from agents.observation_queries import GENERATED
        from agents.ops_backend import ScopedDiagnostics, current_scope
        from agents.ops_mcp import SCOPE_META, SCOPE_URI, plan_scope

        if registry is None or registry.names() != [GENERATED]:
            raise ValueError("受限试点只允许单口结果仓查询")
        scoped = ScopedDiagnostics(registry, lambda: plan_scope(plan_scope_provider()))

    registry = registry if registry is not None else build_unified_registry()
    if set(registry.names()) - DIAGNOSTICS - DataQueryTools.READ_QUERIES:
        raise ValueError("MCP 只允许已登记的只读工具")
    # SDK 从 Python 类型推断的签名缺少范围约束，直接发布并校验注册表契约。
    diagnostics = OpsAgent(registry=registry)
    validators = {
        spec.name: Draft202012Validator(
            spec.parameters, format_checker=Draft202012Validator.FORMAT_CHECKER if spec.name in DIAGNOSTICS else None,
        )
        for spec in registry.all_specs()
    }

    class RegistryServer(MCPServer):
        async def list_tools(self):
            tools = await super().list_tools()
            for tool in tools:
                tool.input_schema = copy.deepcopy(validators[tool.name].schema)
            return tools

        async def call_tool(self, name, arguments, context=None):
            if scoped is not None:
                # 请求只携带预期的授权版本。实际主体和查询层均由 Core 宿主绑定。
                try:
                    meta = context.request_context.meta or {}
                    result = await to_thread.run_sync(
                        lambda: scoped.invoke_scoped(name, arguments, expected_scope=meta.get(SCOPE_META))
                    )
                    body = json.dumps(result, ensure_ascii=False, allow_nan=False)
                except Exception:
                    raise ToolError("Core 授权核对或查询失败") from None
                return CallToolResult(content=[TextContent(type="text", text=body)])
            if name in validators:
                error = next(validators[name].iter_errors(arguments), None)
                if error:
                    if name in DIAGNOSTICS:
                        # 缺少查询范围由宿主补问并记录 Trace，不推断为全量查询。
                        if error.validator == "oneOf":
                            if missing_fields(name, arguments):
                                return await super().call_tool(name, arguments, context)
                            raise ToolError(f"{name} 请指定单个 cross_id 或 all_roads=true，不可同时指定")
                        if error.validator == "dependentRequired":
                            raise ToolError(f"{name} {missing_fields(name, arguments) or '请补齐联动的参数'}")
                        raise ToolError(f"{name} {error.json_path} 参数不符合约束 {error.validator}")
                    raise ToolError(f"{name} {error.json_path}: {error.message}")
            return await super().call_tool(name, arguments, context)

    server = RegistryServer(
        "aitc",
        # SDK 会调用 basicConfig，未装日志的独立 Core 不能因此开启 INFO 流量明细。
        log_level="WARNING" if scoped is not None else "INFO",
        instructions="AITC 只读诊断与查询。只能查证已有交通、配时及学习记录。",
    )
    if scoped is not None:
        @server.resource(SCOPE_URI, mime_type="application/json")
        def read_scope():
            scope = current_scope(scoped)
            return dict(source=scope.source, revision=scope.revision, roads=dict(scope.roads),
                        tools=sorted(scope.tools), all_roads=scope.all_roads)

    for spec in registry.all_specs():
        server.add_tool(
            _tool_callable(spec, registry, diagnostics),
            name=spec.name,
            description=spec.description,
        )
    logger.info("MCP 服务器已注册 %d 个工具：%s", len(registry), registry.names())
    return server


def main() -> None:
    """以 stdio 方式启动 MCP 服务器。"""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    registry = DataQueryTools.register_diagnostics(ToolRegistry()) if "--diagnostics-only" in sys.argv else None
    create_mcp_server(registry).run()


if __name__ == "__main__":
    main()
