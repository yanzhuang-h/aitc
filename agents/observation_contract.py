"""Core 本地与独立 Agent 共用的工具绑定、时间解析和答复。

保留旧常量入口，直到总控、单口桥和历史取证调用方都迁到 contracts。
"""

from datetime import date as Date, datetime
import re
from zoneinfo import ZoneInfo

from app.core.models.tool_response import ToolResponse, _reply, plan_reply
from contracts.observation import (
    DataKind, FIELDS, FLOW_ID, GENERATED, KINDS, LATEST, LEARNING, MEMBER, PASSAGES, RAW,
    RECORD, SENT, TOOLS, parameters,
)
from .ops_backend import read_handler

BJ = ZoneInfo("Asia/Shanghai")


def _moment(day, clock):
    if day is None and clock is None:
        return None
    if not day or not clock:
        raise ValueError("请同时给出北京时间的日期和时刻")
    if not re.fullmatch(r"[0-9]{2}:[0-9]{2}(?::[0-9]{2})?", clock):
        raise ValueError("北京时间格式 HH:MM 或 HH:MM:SS")
    return datetime.fromisoformat(f"{Date.fromisoformat(day)}T{clock}").replace(tzinfo=BJ)


def register(registry, service=None, *, backend=None, plan_only=False):
    # 独立 Agent 仅绑定后端。只在 Core 本地注册时导入读仓、历史文件等实现。
    if plan_only and backend is None:
        raise ValueError("独立试点缺少查询后端")
    if backend is None:
        from .observation_queries import _local_handlers

        methods = _local_handlers(service)
    for name in (GENERATED,) if plan_only else TOOLS:
        description = TOOLS[name][0]
        schema = parameters(name)
        local = methods[name] if backend is None else None
        registry.register(name, description, schema, read_handler(name, schema, local, backend))
