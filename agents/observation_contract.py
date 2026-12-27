"""Core 本地与独立 Agent 共用的工具绑定、时间解析和答复。

保留旧常量入口，直到总控、单口桥和历史取证调用方都迁到 contracts。
"""

from datetime import date as Date, datetime
import re
from zoneinfo import ZoneInfo

from app.core.models import ToolResponse
from contracts.observation import (
    DataKind, FIELDS, FLOW_ID, GENERATED, KINDS, LATEST, LEARNING, MEMBER, PASSAGES, RAW,
    RECORD, SENT, TOOLS, parameters,
)
from .ops_backend import read_handler

BJ = ZoneInfo("Asia/Shanghai")


def _reply(road, status, message, **data):
    return ToolResponse.ok(
        summary=f"{road or '所查归档'} {message}", data=dict(cross_id=road, status=status, **data)
    ).to_dict()


def plan_reply(cross_id, status, batch=None, plan=None):
    if status == "partial":
        return _reply(cross_id, "partial", "日包不读取当前结果仓，请按批次核对归档决策。")
    if status == "published":
        return _reply(
            cross_id,
            "published",
            f"当前结果仓批次 {batch}，方案 {plan['program']}，各阶段 {plan['greens']} 秒。"
            "仅核实入仓，未查同批发送。请按批次核对发送日志。",
            batch_id=batch,
            plan=plan,
            sources={"plan": "result_warehouse"},
        )
    return _reply(
        cross_id,
        status,
        "当前结果仓无可核验方案。",
        sources={"plan": "result_warehouse" if status == "no_match" else None},
    )


def _moment(day, clock):
    if day is None and clock is None:
        return None
    if not day or not clock:
        raise ValueError("请同时给出北京时间的日期和时刻")
    if not re.fullmatch(r"[0-9]{2}:[0-9]{2}(?::[0-9]{2})?", clock):
        raise ValueError("北京时间格式 HH:MM 或 HH:MM:SS")
    return datetime.fromisoformat(f"{Date.fromisoformat(day)}T{clock}").replace(tzinfo=BJ)


def register(registry, service=None, *, backend=None):
    # 独立 Agent 仅绑定后端。只在 Core 本地注册时导入读仓、历史文件等实现。
    if backend is None:
        from .observation_queries import _local_handlers

        methods = _local_handlers(service)
    for name, (description, _, _) in TOOLS.items():
        schema = parameters(name)
        local = methods[name] if backend is None else None
        registry.register(name, description, schema, read_handler(name, schema, local, backend))
