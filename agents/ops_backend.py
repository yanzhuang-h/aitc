"""总控与 Core 的只读边界。进程内直接使用本地处理器，跨进程只传工具名和结构化参数。"""

from __future__ import annotations

from typing import Any, Mapping, Protocol

from app.core.models import ToolResponse


class OpsReadBackend(Protocol):
    """实现方返回 ToolResponse.to_dict()，在数据所属进程校验权限、查仓和读归档。"""

    def invoke(self, name: str, arguments: Mapping[str, Any]) -> dict[str, Any]: ...


def read_handler(name, schema, local, backend: OpsReadBackend | None):
    """工具名由只读注册表绑定。指定后端不可用时不能改查当前进程的缓存或文件。"""
    if backend is None:
        return local

    from jsonschema import Draft202012Validator

    validator = Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)

    def read(**arguments):
        if not validator.is_valid(arguments):
            raise ValueError("只读查询参数不符合工具契约")
        reply = backend.invoke(name, arguments)
        if not isinstance(reply, dict) or reply.get("status") != "ok":
            return ToolResponse.error("只读数据服务查询失败。").to_dict()
        data, summary = reply.get("data"), reply.get("summary")
        if not isinstance(data, dict) or not isinstance(data.get("status"), str) or not isinstance(summary, str):
            return ToolResponse.error("只读数据服务响应不完整。").to_dict()
        # 查询 Trace、会话和授权由当前宿主管理，不接收后端透传的 meta。
        return ToolResponse.ok(summary, data).to_dict()

    return read
