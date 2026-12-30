"""整包的六项只读查询。宿主注入现有查询层，Core 负责筛选、摘要及回包。"""

from __future__ import annotations

from typing import Any, Mapping

from contracts.tool_response import ToolResponse


class StoreQueries:
    """读取运行记录、入仓结果、配置及经验，不创建存储或注册工具。"""

    DEFAULT_LIMIT = 20
    MAX_LIMIT = 100
    SUMMARY = "summary"
    FULL = "full"

    # 允许的查询单独列出。新增参数定义不能自动扩大只读权限。
    READ_QUERIES = frozenset({
        "query_recent_runtime_data", "query_runtime_history", "query_latest_results",
        "query_config", "query_config_pool", "query_experience_pool",
    })

    _DETAIL = {"type": "string", "enum": [SUMMARY, FULL]}
    _PAGE = {"limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT}, "detail": _DETAIL}
    READ_SCHEMAS = (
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
    )

    def __init__(self, query_service) -> None:
        self.query_service = query_service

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


def register_local_reads(registry, reader: StoreQueries):
    """整包先绑定九项诊断，再按只读清单绑定同一查询源上的六项数据查询。"""
    from .diagnostics import register_local_diagnostics

    register_local_diagnostics(registry, reader.query_service)
    for spec in StoreQueries.READ_SCHEMAS:
        if spec["name"] in StoreQueries.READ_QUERIES:
            registry.register(**spec, handler=getattr(reader, spec["name"]))
    return registry
