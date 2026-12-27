"""Agent 访问数据底座的只读工具契约。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Mapping

from app.core.models import ToolResponse
from app.core.tool_registry import ToolRegistry
from .observation_contract import FIELDS, register as register_observations
from .ops_backend import OpsReadBackend, read_handler

if TYPE_CHECKING:
    from datahub import MemoryQueryLayer


class DataQueryTools:
    """为 Agent 提供受限的运行数据、结果和配置查询能力。"""

    DEFAULT_LIMIT = 20
    MAX_LIMIT = 100
    SUMMARY = "summary"
    FULL = "full"

    ROUND_PARAMS = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "cross_id": FIELDS["cross_id"],
            "date": {**FIELDS["date"], "description": "YYYY-MM-DD"},
            "time": {**FIELDS["time"], "description": "北京时间 HH:MM 或 HH:MM:SS"},
            "batch_id": FIELDS["batch_id"],
            "platform_greens": {
                "type": "array", "minItems": 1, "maxItems": 10, "items": {"type": "integer", "minimum": 0},
            },
        },
        "required": ["cross_id", "date", "time"],
    }
    ROUND_TOOLS = {
        "query_round_green_wave": "仅限明确询问绿波或干线协调时核实同批绿波建议，不代表实际执行。",
        "query_round_send": "按发送时刻读取服务器发往平台的出站报文，列出方案号、各阶段时长（含零秒）及发送日志质量。查询发出的内容到此即可。",
        "diagnose_round": "按决策时间查配时计算的轮次和批次，列出候选及采纳、回退依据。同一时段有多批时返回批次供选择，可关联同批发送记录。",
    }
    _DETAIL = {"type": "string", "enum": [SUMMARY, FULL]}
    _PAGE = {"limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT}, "detail": _DETAIL}
    _TOOL_SCHEMAS = [
        {
            "name": "query_recent_runtime_data",
            "action": "runtime.recent",
            "description": "查询指定类型的近期运行数据窗口。",
            "parameters": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "description": "数据类型，例如 flow、queue、radar。"},
                    **_PAGE,
                },
                "required": ["kind"],
            },
        },
        {
            "name": "query_runtime_history",
            "action": "runtime.history",
            "description": "按数据类型、路口和接收时间范围查询持久化运行记录。",
            "parameters": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string"},
                    "intersection_id": {"type": "string"},
                    "start_at": {"type": "string", "description": "ISO 8601 起始时间。"},
                    "end_at": {"type": "string", "description": "ISO 8601 结束时间。"},
                    **_PAGE,
                },
                "required": ["kind"],
            },
        },
        {
            "name": "query_latest_results",
            "action": "results.latest",
            "description": "查询当前最新的路口决策结果，可按路口筛选。",
            "parameters": {
                "type": "object",
                "properties": {
                    "cross_id": {"type": "string", "minLength": 1},
                    **_PAGE,
                },
            },
        },
        {
            "name": "query_config",
            "action": "config.get",
            "description": "查询配置；路口级配置需要提供 cross_id。",
            "parameters": {
                "type": "object",
                "properties": {
                    "resource": {"type": "string", "description": "配置资源名称。"},
                    "cross_id": {"type": "string"},
                    "detail": _DETAIL,
                },
                "required": ["resource"],
            },
        },
        {
            "name": "query_config_pool",
            "description": "查询长期记忆中的持久化配置池，可按命名空间或键读取。",
            "parameters": {
                "type": "object",
                "properties": {
                    "namespace": {"type": "string"},
                    "key": {"type": "string"},
                    "detail": _DETAIL,
                },
            },
        },
        {
            "name": "query_experience_pool",
            "description": "查询长期记忆中的经验池，可按分类或键读取。",
            "parameters": {
                "type": "object",
                "properties": {
                    "category": {"type": "string"},
                    "key": {"type": "string"},
                    **_PAGE,
                },
            },
        },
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

    # 主控用 register_diagnostics。旧版查询和 stdio 还支持这六项数据读取。
    READ_QUERIES = frozenset({
        "query_recent_runtime_data", "query_runtime_history", "query_latest_results",
        "query_config", "query_config_pool", "query_experience_pool",
    })

    def __init__(self, query_service: MemoryQueryLayer, signal_timing_tool: Any | None = None,
                 *, read_only: bool = False) -> None:
        self.query_service = query_service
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

    @classmethod
    def register_diagnostics(cls, registry, service=None, *, backend: OpsReadBackend | ToolRegistry | None = None):
        """HTTP 和只读 MCP 共用。远端查询只绑定诊断契约，不导入远端其他工具。"""
        register_observations(registry, service, backend=backend)
        for name, description in cls.ROUND_TOOLS.items():
            handler = read_handler(name, cls.ROUND_PARAMS, getattr(cls, name), backend)
            registry.register(name, description, cls.ROUND_PARAMS, handler)
        return registry

    @staticmethod
    def query_round_send(cross_id, date, time, batch_id=None, platform_greens=None):
        return DataQueryTools._round_result(cross_id, date, time, batch_id, platform_greens, "send")

    @staticmethod
    def query_round_green_wave(cross_id, date, time, batch_id=None, platform_greens=None):
        return DataQueryTools._round_result(cross_id, date, time, batch_id, platform_greens, "green_wave")

    @staticmethod
    def diagnose_round(cross_id, date, time, batch_id=None, platform_greens=None):
        return DataQueryTools._round_result(cross_id, date, time, batch_id, platform_greens, "why")

    @staticmethod
    def _round_result(cross_id, date, time, batch_id, platform_greens, question):
        from .round_diagnosis import diagnose_round, operator_summary

        data = diagnose_round(cross_id, date, time, batch_id, platform_greens, question)
        return ToolResponse.ok(summary=operator_summary(data), data=data).to_dict()

    def query_recent_runtime_data(
        self,
        kind: str,
        limit: int = DEFAULT_LIMIT,
        detail: str = SUMMARY,
    ) -> dict[str, Any]:
        """查询实时窗口数据。"""
        try:
            records = self.query_service.get_runtime_data(kind, limit=self._limit(limit))
            normalized_detail = self._detail(detail)
            return self._success(
                f"已获取 {len(records)} 条 {kind} 实时数据。",
                self._format_records(records, normalized_detail),
                {"kind": kind, "source": "runtime_cache", "detail": normalized_detail},
            )
        except (ValueError, RuntimeError) as error:
            return self._error(str(error))

    def query_runtime_history(
        self,
        kind: str,
        intersection_id: str | None = None,
        start_at: str | None = None,
        end_at: str | None = None,
        limit: int = DEFAULT_LIMIT,
        detail: str = SUMMARY,
    ) -> dict[str, Any]:
        """查询持久化运行记录。"""
        try:
            records = self.query_service.get_runtime_history(
                kind,
                limit=self._limit(limit),
                intersection_id=intersection_id,
                start_at=start_at,
                end_at=end_at,
            )
            normalized_detail = self._detail(detail)
            return self._success(
                f"已获取 {len(records)} 条 {kind} 历史数据。",
                self._format_records(records, normalized_detail),
                {
                    "kind": kind,
                    "intersection_id": intersection_id,
                    "start_at": start_at,
                    "end_at": end_at,
                    "source": "runtime_repository",
                    "detail": normalized_detail,
                },
            )
        except (ValueError, RuntimeError) as error:
            return self._error(str(error))

    def query_latest_results(
        self,
        limit: int = DEFAULT_LIMIT,
        detail: str = SUMMARY,
        cross_id: str | None = None,
    ) -> dict[str, Any]:
        """限定路口后再截取最新结果。兼容入仓帧和旧版平面记录。"""
        try:
            results = self.query_service.get_latest_results()
            if cross_id is not None:
                def same_road(row):
                    frame = (row.get("additional") or {}).get("tlLogic") or {}
                    roads = {str(value) for value in (
                        frame.get("id"), row.get("Cross_id"), row.get("CrossId"),
                        row.get("cross_id"), row.get("intersection_id"),
                    ) if value is not None}
                    return roads == {cross_id}

                results = [r for r in results if same_road(r)]
            results = results[-self._limit(limit):]
            normalized_detail = self._detail(detail)
            return self._success(
                f"已获取 {len(results)} 条最新决策结果。",
                self._format_records(results, normalized_detail),
                {"source": "result_warehouse", "detail": normalized_detail},
            )
        except (ValueError, RuntimeError) as error:
            return self._error(str(error))

    def query_config(
        self,
        resource: str,
        cross_id: str | None = None,
        detail: str = SUMMARY,
    ) -> dict[str, Any]:
        """查询配置。"""
        try:
            data = self.query_service.get_config_snapshot(resource, cross_id=cross_id)
            normalized_detail = self._detail(detail)
            return self._success(
                f"已获取 {resource} 配置。",
                self._format_config(data, normalized_detail),
                {
                    "resource": resource,
                    "cross_id": cross_id,
                    "source": "config_service",
                    "detail": normalized_detail,
                },
            )
        except (ValueError, RuntimeError) as error:
            return self._error(str(error))

    def query_config_pool(
        self,
        namespace: str | None = None,
        key: str | None = None,
        detail: str = SUMMARY,
    ) -> dict[str, Any]:
        """查询长期记忆中的持久化配置池。"""
        try:
            data = self.query_service.get_config_pool(key=key, namespace=namespace)
            normalized_detail = self._detail(detail)
            if isinstance(data, list):
                formatted = self._format_config_pool_records(data, normalized_detail)
                count = len(data)
            else:
                formatted = data if normalized_detail == self.FULL else self._format_config(data, normalized_detail)
                count = 0 if data is None else 1
            return self._success(
                f"已获取 {count} 条配置池数据。",
                formatted,
                {
                    "namespace": namespace,
                    "key": key,
                    "source": "config_pool",
                    "detail": normalized_detail,
                },
            )
        except (ValueError, RuntimeError) as error:
            return self._error(str(error))

    def query_experience_pool(
        self,
        category: str | None = None,
        key: str | None = None,
        limit: int = DEFAULT_LIMIT,
        detail: str = SUMMARY,
    ) -> dict[str, Any]:
        """查询长期记忆中的经验池。"""
        try:
            data = self.query_service.get_experience(key=key, category=category)
            normalized_detail = self._detail(detail)
            if isinstance(data, list):
                data = data[-self._limit(limit):]
                formatted = self._format_experience_records(data, normalized_detail)
                count = len(data)
            else:
                formatted = data if normalized_detail == self.FULL else self._format_config(data, normalized_detail)
                count = 0 if data is None else 1
            return self._success(
                f"已获取 {count} 条经验池数据。",
                formatted,
                {
                    "category": category,
                    "key": key,
                    "source": "experience_pool",
                    "detail": normalized_detail,
                },
            )
        except (ValueError, RuntimeError) as error:
            return self._error(str(error))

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

    @classmethod
    def _limit(cls, value: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("limit must be an integer")
        if not 1 <= value <= cls.MAX_LIMIT:
            raise ValueError(f"limit must be between 1 and {cls.MAX_LIMIT}")
        return value

    @classmethod
    def _detail(cls, value: str) -> str:
        if value not in {cls.SUMMARY, cls.FULL}:
            raise ValueError("detail must be summary or full")
        return value

    @classmethod
    def _format_records(cls, records: list[dict[str, Any]], detail: str) -> Any:
        if detail == cls.FULL:
            return records
        return {
            "count": len(records),
            "items": [cls._record_summary(record) for record in records],
        }

    @staticmethod
    def _record_summary(record: Mapping[str, Any]) -> dict[str, Any]:
        payload = record.get("payload")
        source = payload if isinstance(payload, Mapping) else record
        identifiers = {
            key: source[key]
            for key in ("Cross_id", "CrossId", "cross_id", "intersection_id", "inter_id", "deviceNo", "deviceId", "jtll_ddbh")
            if key in source
        }
        return {
            "kind": record.get("kind"),
            "intersection_id": record.get("intersection_id") or identifiers.get("intersection_id"),
            "source": record.get("source"),
            "received_at": record.get("received_at"),
            "identifiers": identifiers,
            "fields": sorted(source.keys()),
        }

    @classmethod
    def _format_config(cls, data: Any, detail: str) -> Any:
        if detail == cls.FULL:
            return data
        if isinstance(data, Mapping):
            return {"type": "object", "key_count": len(data), "keys": sorted(map(str, data.keys()))[:20]}
        if isinstance(data, list):
            return {"type": "list", "item_count": len(data)}
        return {"type": type(data).__name__, "value": data}

    @classmethod
    def _format_experience_records(cls, records: list[dict[str, Any]], detail: str) -> Any:
        if detail == cls.FULL:
            return records
        return {
            "count": len(records),
            "items": [
                {
                    "key": record.get("key"),
                    "category": record.get("category"),
                    "updated_at": record.get("updated_at"),
                    "value_fields": sorted(record.get("value", {}).keys()) if isinstance(record.get("value"), Mapping) else [],
                }
                for record in records
            ],
        }

    @classmethod
    def _format_config_pool_records(cls, records: list[dict[str, Any]], detail: str) -> Any:
        if detail == cls.FULL:
            return records
        return {
            "count": len(records),
            "items": [
                {
                    "key": record.get("key"),
                    "namespace": record.get("namespace"),
                    "updated_at": record.get("updated_at"),
                    "value_fields": sorted(record.get("value", {}).keys()) if isinstance(record.get("value"), Mapping) else [],
                }
                for record in records
            ],
        }

    @staticmethod
    def _success(summary: str, data: Any, meta: dict[str, Any]) -> dict[str, Any]:
        return ToolResponse.ok(summary, data, meta).to_dict()

    @staticmethod
    def _error(message: str) -> dict[str, Any]:
        return ToolResponse.error(message).to_dict()
