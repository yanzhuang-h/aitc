"""数据底座配置服务门面。

当前阶段继续复用旧配置接口的校验、兼容和文件锁逻辑，先把配置能力
从服务入口中隔离出来。后续可以在本模块内替换为 Redis、数据库或配置中心。
"""

from __future__ import annotations

import copy
import logging
from enum import StrEnum
from typing import Any

from lib.config_api import handle_config_request
from lib.floating_value import (
    # 新版 lib 未公开浮动值读取接口，适配层复用其无缓存读取函数（只读，不改 lib）
    _read_floating_value_uncached,
    replace_floating_value_records,
    validate_and_save_floating_value,
)
from lib.road_state import (
    get_road_state_config,
    replace_road_state_config,
    validate_and_save_road_state,
)
from phase_check import (
    get_intersection_result_config,
    replace_intersection_result_config,
)
from time_schedule.nacos_schedule_config import (
    apply_time_schedule_config,
    load_time_schedule_config,
    load_time_schedule_manifest,
    save_time_schedule_manifest,
)


LOGGER = logging.getLogger(__name__)


class ConfigResource(StrEnum):
    """当前配置服务支持的资源类型。"""

    ROAD_INFO = "road_info"
    CROSS_INFO = "cross_info"
    ROAD_STATE = "road_state"
    FLOATING_VALUE = "floating_value"
    INTERSECTION_RESULT = "intersection_result"
    TIME_SCHEDULE = "time_schedule"


_HTTP_RESOURCES = {
    ConfigResource.ROAD_INFO,
    ConfigResource.CROSS_INFO,
}


class ConfigService:
    """统一提供配置查询和写入能力。"""

    registration_changed = None

    def handle_request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]] | None:
        """处理一次配置请求，返回状态码和响应体。

        路径不属于配置接口时返回 ``None``，由上层 HTTP 服务继续处理。
        """
        result = handle_config_request(method, path, body)
        if (self.registration_changed and result is not None and str(method).upper() in ("POST", "DELETE")
                and result[0] == 200 and result[1].get("saved")):
            self.registration_changed()
        if result is not None and str(method).upper() == "POST":
            code, payload = result
            request = body if isinstance(body, dict) else {}
            LOGGER.info(
                "config_write path=%s cross_id=%s plan_id=%s http_status=%s status=%s saved=%s reason=%s",
                path.split("?")[0][:128], str(request.get("Cross_id", ""))[:32],
                str(request.get("Change_id", ""))[:32], code,
                payload.get("status"), payload.get("saved"),
                str(payload.get("reason", ""))[:300],
            )
        return result

    def query(self, resource: ConfigResource | str, cross_id: str) -> dict[str, Any]:
        """按资源和路口编号查询配置，供 HTTP 之外的调用方复用。"""
        resource_name = self._resource_name(resource)
        if ConfigResource(resource_name) not in _HTTP_RESOURCES:
            raise ValueError(f"resource does not support HTTP query: {resource_name}")
        outcome = self.handle_request("GET", f"/{resource_name}/{cross_id}")
        if outcome is None:
            raise ValueError(f"unsupported config resource: {resource_name}")
        _, payload = outcome
        return payload

    def write(
        self,
        resource: ConfigResource | str,
        operation: str,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        """写入配置，沿用旧接口的 add/update 校验和状态码。"""
        resource_name = self._resource_name(resource)
        if ConfigResource(resource_name) not in _HTTP_RESOURCES:
            raise ValueError(f"resource does not support HTTP write: {resource_name}")
        outcome = self.handle_request(
            "POST",
            f"/{resource_name}/{operation}",
            payload,
        )
        if outcome is None:
            raise ValueError(f"unsupported config resource: {resource_name}")
        return outcome

    def get_road_state(self) -> dict[str, Any]:
        """读取完整的路况状态配置。"""
        return get_road_state_config()

    def update_road_state(
        self,
        payload: dict[str, Any],
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """校验或更新单条路况状态规则。"""
        return validate_and_save_road_state(payload, dry_run=dry_run)

    def replace_road_state(self, data: dict[str, Any]) -> dict[str, Any]:
        """校验并替换完整的路况状态配置。"""
        return replace_road_state_config(data)

    def get_floating_value(self) -> list[dict[str, Any]]:
        """读取完整的浮动值配置。"""
        return _read_floating_value_uncached()

    def update_floating_value(
        self,
        payload: dict[str, Any],
        dry_run: bool = False,
        allow_create_intersection: bool = False,
        check_rules: bool = True,
    ) -> dict[str, Any]:
        """校验或更新单条浮动值规则。"""
        return validate_and_save_floating_value(
            payload,
            dry_run=dry_run,
            allow_create_intersection=allow_create_intersection,
            check_rules=check_rules,
        )

    def replace_floating_value(
        self,
        data: list[dict[str, Any]],
        check_rules: bool = True,
    ) -> None:
        """校验并替换完整的浮动值配置。"""
        replace_floating_value_records(data, check_rules=check_rules)

    def get_intersection_result_config(self) -> dict[str, Any]:
        """读取路口结果相位约束配置的快照。"""
        return copy.deepcopy(get_intersection_result_config())

    def replace_intersection_result_config(
        self,
        data: dict[str, Any],
    ) -> dict[str, Any]:
        """校验并替换路口结果相位约束配置。"""
        return replace_intersection_result_config(data)

    def get_time_schedule(self, cross_id: str) -> dict[str, Any] | None:
        """读取单个路口的工作日和周末时段方案。"""
        return load_time_schedule_config(cross_id)

    def save_time_schedule(self, data: dict[str, Any]) -> dict[str, Any]:
        """校验并保存单个路口的时段方案。"""
        return apply_time_schedule_config(data)

    def get_time_schedule_manifest(self) -> dict[str, Any]:
        """读取时段方案清单。"""
        return load_time_schedule_manifest()

    def save_time_schedule_manifest(self, data: dict[str, Any]) -> dict[str, Any]:
        """校验并保存时段方案清单。"""
        return save_time_schedule_manifest(data)

    @staticmethod
    def _resource_name(resource: ConfigResource | str) -> str:
        resource_name = str(resource)
        if isinstance(resource, ConfigResource):
            resource_name = resource.value
        if resource_name not in {item.value for item in ConfigResource}:
            raise ValueError(f"unsupported config resource: {resource_name}")
        return resource_name
