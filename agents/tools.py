"""整包的工具装配。按原顺序绑定诊断、只读数据查询和可选单口试算。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Mapping

from contracts.tool_response import ToolResponse as ToolResponse
from infra.tool_registry import ToolRegistry
from contracts import read_scope
from contracts.observation import FIELDS as FIELDS
from agent.ops_backend import register_diagnostics
from core.queries import diagnostics
from core.queries.store import StoreQueries

if TYPE_CHECKING:
    from datahub import MemoryQueryLayer


class DataQueryTools(StoreQueries):
    """为 Agent 提供受限的运行数据、结果和配置查询能力。"""

    ROUND_PARAMS = read_scope.ROUND_PARAMS
    ROUND_TOOLS = read_scope.ROUND_TOOLS
    _TOOL_SCHEMAS = [
        *StoreQueries.READ_SCHEMAS,
        {
            "name": "generate_single_intersection_signal_timing",
            "action": "signal.timing.single",
            "description": "调用既有 DQN_Select 算法生成单个路口的放行时间。",
            "parameters": {
                "type": "object",
                "properties": {
                    "cross_id": {"type": "string", "description": "路口编号。"},
                    "traffic_vector": {"type": "array", "description": "路口交通流向量。"},
                    "queue_vector": {"type": "object", "description": "路口排队长度数据。"},
                    "traffic_vector_duration2": {"type": "array", "description": "指定时间窗内的交通流向量。"},
                    "flow_map": {"type": "object", "description": "路口流量时序数据。"},
                    "queue_map": {"type": "object", "description": "路口排队时序数据。"},
                    "stage_map": {"type": "object", "description": "路口相位阶段数据。"},
                    "extend_map": {"type": "object", "description": "路口扩展数据。"},
                    "overflow_map": {"type": "object", "description": "路口溢出预警数据。"},
                    "radar_map": {"type": "object", "description": "路口雷达事件数据。"},
                    "boyan_map": {"type": "object", "description": "路口博研数据。"},
                    "flow_prediction": {"type": "object", "description": "当前流量预测数据。"},
                    "queue_prediction": {"type": "object", "description": "当前排队预测数据。"},
                },
                "required": ["cross_id"],
            },
        },
    ]

    def __init__(self, query_service: MemoryQueryLayer, signal_timing_tool: Any | None = None,
                 *, read_only: bool = False) -> None:
        super().__init__(query_service)
        self.signal_timing_tool = signal_timing_tool
        self.registry = ToolRegistry()
        self._register_tools(read_only)

    def _register_tools(self, read_only: bool) -> None:
        """只读实例使用正向清单，新增计算工具不能自动对模型开放。"""
        self.register_diagnostics(self.registry, self.query_service)
        for spec in self._TOOL_SCHEMAS:
            if not read_only or spec["name"] in self.READ_QUERIES:
                self.registry.register(**spec, handler=getattr(self, spec["name"]))

    def actions(self) -> dict[str, str]:
        """返回符号路由动作名到工具名的映射。"""
        return self.registry.actions()

    def tool_schemas(self) -> list[dict[str, Any]]:
        """返回可交给 Qwen 或其他工具调用框架的工具定义。"""
        return self.registry.tool_schemas()

    def invoke(self, name: str, arguments: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """按工具名称调用，供模型工具调用适配层使用。"""
        if name not in self.registry:
            return self._error(f"unknown tool: {name}")
        try:
            return self.registry.invoke(name, arguments)
        except (TypeError, ValueError, RuntimeError) as error:
            return self._error(str(error))

    # 旧 HTTP、stdio 与显式导入共用同一份只读实现。
    register_diagnostics = staticmethod(register_diagnostics)
    query_round_send = staticmethod(diagnostics.query_round_send)
    query_round_green_wave = staticmethod(diagnostics.query_round_green_wave)
    diagnose_round = staticmethod(diagnostics.diagnose_round)
    _round_result = staticmethod(diagnostics._round_result)

    def generate_single_intersection_signal_timing(
        self,
        cross_id: str,
        **context: Any,
    ) -> dict[str, Any]:
        """调用既有 DQN_Select 算法生成单路口放行时间。"""
        if self.signal_timing_tool is None:
            return self._error("signal timing tool is not configured")
        try:
            result = self.signal_timing_tool.generate(cross_id=cross_id, **context)
            return self._success(
                f"已生成路口 {cross_id} 的放行时间。",
                result,
                {"cross_id": cross_id, "source": "lib.DQN_Select.DQN_select"},
            )
        except (ValueError, RuntimeError) as error:
            return self._error(str(error))
