"""Agent 与 Core 共用的只读报文、工具参数和返回格式。"""

from datetime import date as Date, datetime
import re
from zoneinfo import ZoneInfo

from app.core.models import ToolResponse
from datahub.classifier import DataKind
from datahub.flow_index import FLOW_ID
from .ops_backend import read_handler

BJ = ZoneInfo("Asia/Shanghai")
LATEST = "query_latest_report"
GENERATED = "query_latest_plan"
SENT = "query_latest_send"
PASSAGES = "query_flow_passages"
LEARNING = "query_learning_evidence"
MEMBER = "query_flow_membership"
KINDS = tuple(k.value for k in DataKind if k not in (DataKind.UNSUPPORTED, DataKind.HISTORY))
RAW = ("flow", "extend", "stage", "queue")
RECORD = re.compile(r"(\d{4}-\d{2}-\d{2})_flow\.txt#L([1-9]\d*)")
FIELDS = {
    "cross_id": {"type": "string", "pattern": "^[0-9]{1,16}$"},
    "kind": {"type": "string", "enum": list(KINDS)},
    "date": {"type": "string", "format": "date"},
    "time": {"type": "string", "pattern": r"^(?:[01][0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9])?$"},
    "archive_end": {"type": "string", "format": "date"},
    "all_roads": {"type": "boolean", "description": "明确查询整个归档时设为 true，不能同时指定 cross_id。"},
    "batch_id": {"type": "string", "pattern": "^[a-zA-Z0-9_-]{1,128}$"},
    "observation_id": {"type": "string", "pattern": f"^(?:{FLOW_ID.pattern}|{RECORD.pattern})$"},
    "review_id": {"type": "string", "pattern": r"^(?!.*\.\.)[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,127}$"},
}
TOOLS = {
    LATEST: ("查询最近上报及接收时间", ("cross_id", "date", "time", "kind"), ("cross_id",)),
    GENERATED: ("查看当前结果仓最新生成的方案", ("cross_id",), ("cross_id",)),
    SENT: ("仅查询最新或截至某时的最后一次发送，可能早于指定分钟。指定时刻的实际发送用 query_round_send。", ("cross_id", "date", "time"), ("cross_id",)),
    PASSAGES: (
        "按车辆经过路口的时间查一分钟内的过车明细和车辆数，适用于查车流，不用于统计配时计算批次。",
        ("cross_id", "date", "time", "archive_end", "all_roads"),
        ("date", "time"),
    ),
    LEARNING: (
        "查当天学习样本是否达标、经验池更新、补训和顺序重建。指定批次时核查经验是否影响最终绿时。",
        ("cross_id", "date", "batch_id", "review_id", "all_roads"),
        ("date",),
    ),
    MEMBER: (
        "核查 FLOW 是否计入指定批次的交通输入",
        ("cross_id", "date", "batch_id", "observation_id"),
        ("cross_id", "batch_id", "observation_id"),
    ),
}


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
    for name, (description, fields, required) in TOOLS.items():
        schema = {
            "type": "object",
            "properties": {k: FIELDS[k] for k in fields},
            "required": list(required),
            "additionalProperties": False,
        }
        if name in (LATEST, SENT):
            schema["dependentRequired"] = {"date": ["time"], "time": ["date"]}
        if name in (PASSAGES, LEARNING):
            # 单口可显式传 all_roads=false。两项同时命中时 oneOf 拒绝混用范围。
            schema["oneOf"] = [
                {"required": ["cross_id"]},
                {"required": ["all_roads"], "properties": {"all_roads": {"const": True}}},
            ]
        if name == LEARNING:
            schema["dependentRequired"] = {"batch_id": ["cross_id"]}
        local = methods[name] if backend is None else None
        registry.register(name, description, schema, read_handler(name, schema, local, backend))
