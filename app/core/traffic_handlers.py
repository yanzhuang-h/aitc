"""单口试算与绿波旧接口的共用业务处理器，不依赖智能体或模型。"""

from __future__ import annotations

from typing import Any, Mapping


class TrafficHandlers:
    def __init__(self, signal_timing_tool=None, green_wave_service=None):
        self.signal_timing_tool = signal_timing_tool
        self.green_wave_service = green_wave_service

    @staticmethod
    def require_str(payload: Mapping[str, Any], key: str) -> str:
        value = payload.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} must be a non-empty string")
        return value.strip()

    def signal_timing(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """直连单路口方案工具（不经 LLM）。"""
        if self.signal_timing_tool is None:
            raise RuntimeError("signal timing tool is not configured")
        cross_id = self.require_str(payload, "cross_id")
        request_body = dict(payload)
        request_body.pop("cross_id", None)
        result = self.signal_timing_tool.generate(cross_id=cross_id, **request_body)
        return {"status": "success", "cross_id": cross_id, "result": result}

    def _green_wave(self) -> Any:
        if self.green_wave_service is None:
            raise RuntimeError("green wave service is not configured")
        return self.green_wave_service

    def green_wave_status(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._green_wave().status()

    def green_wave_config(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._green_wave().config(payload.get("corridor_id"))

    def green_wave_plan(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._green_wave().plan()

    def green_wave_list(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._green_wave().list_corridors(full=bool(payload.get("full", False)))

    def green_wave_get(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        corridor_id = self.require_str(payload, "corridor_id")
        return self._green_wave().get_corridor(corridor_id)

    def green_wave_validate(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._green_wave().validate_corridor(payload)

    def green_wave_update(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._green_wave().update_corridor(payload)

    def green_wave_delete(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        corridor_id = self.require_str(payload, "corridor_id")
        return self._green_wave().delete_corridor(corridor_id)

    def green_wave_enabled(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        corridor_id = self.require_str(payload, "corridor_id")
        enabled = bool(payload.get("enabled", False))
        return self._green_wave().set_corridor_enabled(corridor_id, enabled)
