"""AITC 工具注册中心 MCP 服务器（方向A：自身封装为 MCP 服务器）。

把 unified ToolRegistry（DataQueryTools 数据查询 + ControlFunctionTools 信号控制，
两者合并）动态封装为 MCP server：外部 MCP 客户端（VS Code / Claude Desktop /
Cursor 等）可通过 stdio 启动本模块，执行 ``list_tools`` / ``call_tool``
调用 AITC 的数据查询与放行控制工具。

新增工具只需在 registry 注册，MCP 层自动暴露，无需修改本文件。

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
import logging
import sys
from pathlib import Path
from typing import Annotated, Any

# 以独立进程启动时，保证能 import 项目根目录的顶层模块（Lambdas 等）。
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if __name__ == "__main__" and sys.path[0] == str(Path(__file__).resolve().parent):
    sys.path.pop(0)  # 独立脚本的 agents/tools.py 会遮蔽顶层 tools 命名空间。
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

import Lambdas

from agents.ops_agent import OpsAgent
from agents.ops_routing import DIAGNOSTICS, missing_fields
from agents.tools import DataQueryTools
from app.config import RuntimeSettings
from app.core.tools import SingleIntersectionSignalTimingTool
from app.core.tools.control_function_tools import ControlFunctionTools
from app.core.tool_registry import ToolRegistry
from datahub import (
    ConfigService,
    DataKind,
    DataQualityMonitor,
    LongTermMemory,
    MemoryQueryLayer,
    ResultWarehouse,
    RuntimeDataProcessor,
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
    """构造统一工具注册中心（数据查询 + 信号控制），不启动任何网络服务器。

    装配与 ``runtime/application.py`` 保持一致，但只保留工具层依赖，
    供 MCP 服务器与其他进程复用。
    """
    settings = (settings or RuntimeSettings.from_environment()).validate()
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
    overflow_warning_map = copy.deepcopy(Lambdas.map_lambda)
    radar_event_map = {key: {} for key in Lambdas.radar_event_list}
    signal_timing_tool = SingleIntersectionSignalTimingTool()
    data_tools = DataQueryTools(query_service, signal_timing_tool=signal_timing_tool)
    control_processor = RuntimeDataProcessor(cache, Lambdas)
    control_tools = ControlFunctionTools(
        data_processor=control_processor,
        overflow_warning_map=overflow_warning_map,
        radar_event_map=radar_event_map,
        flow_duration_seconds=settings.flow_duration_seconds,
    )
    control_tools.merge_into(data_tools.registry)
    return data_tools.registry


def _tool_callable(spec, registry: ToolRegistry, diagnostics: OpsAgent):
    """把 ToolSpec 转成 MCPServer 可注册的调用函数（携带生成 schema 的签名）。"""

    async def _invoke(**kwargs: Any) -> dict[str, Any]:
        # 工具注册的可选参数以 None 表示未传，由工具使用其默认值。
        arguments = {key: value for key, value in kwargs.items() if value is not None}
        if spec.name in DIAGNOSTICS:
            try:
                return diagnostics.run(arguments, known=spec.name)
            except ValueError as exc:
                # 入参校验仅返回宿主提示，工具内部异常已在 OpsAgent 脱敏。
                return {"status": "error", "message": str(exc)}
            except Exception as exc:
                return {"status": "error", "message": type(exc).__name__}
        try:
            result = registry.invoke(spec.name, arguments)
        except Exception as exc:  # noqa: BLE001 - 外部调用，统一兜底
            logger.exception("MCP 工具调用失败: %s", spec.name)
            return {"status": "error", "message": f"{type(exc).__name__}: {exc}"}
        return result if isinstance(result, dict) else {"status": "ok", "data": result}

    _invoke.__name__ = spec.name
    _invoke.__doc__ = spec.description
    properties = spec.parameters.get("properties", {})
    required = set(spec.parameters.get("required", []))
    parameters = []
    for param_name, info in properties.items():
        annotation = _TYPE_MAP.get(info.get("type"), Any)
        description = info.get("description") or ""
        if description:
            annotation = Annotated[annotation, description]
        default = inspect.Parameter.empty if param_name in required else None
        parameters.append(
            inspect.Parameter(
                param_name,
                inspect.Parameter.KEYWORD_ONLY,
                default=default,
                annotation=annotation,
            )
        )
    _invoke.__signature__ = inspect.Signature(parameters)
    return _invoke


def create_mcp_server(registry: ToolRegistry | None = None):
    """创建 MCP 服务器，自动把 registry 全部工具注册为 MCP tools。"""
    from jsonschema import Draft202012Validator
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError

    registry = registry if registry is not None else build_unified_registry()
    # The SDK infers a schema from Python types; publish and validate the original registry contract.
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
        instructions=("AITC 只读诊断。只能查询已有交通、配时与学习证据，不提供放行控制。"
                      if set(registry.names()) <= DIAGNOSTICS else "AITC 交通信号控制系统：运行数据查询与放行控制工具。"),
    )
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
