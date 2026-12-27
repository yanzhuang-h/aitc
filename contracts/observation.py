"""只读观测报文和参数约束。注册、范围授权、时间解析及处理器留在调用端。"""

from enum import Enum
import re


class DataKind(str, Enum):
    FLOW = "flow"
    QUEUE = "queue"
    STAGE = "stage"
    HEARTBEAT = "heartbeat"
    ONLINE = "online"
    LATEST = "latest"
    EXTEND = "extend"
    OVERFLOW_WARNING = "overflow_warning"
    RADAR = "radar"
    RADAR_EVENT = "radar_event"
    BOYAN = "boyan"
    HISTORY = "history"
    UNSUPPORTED = "unsupported"


FLOW_ID = re.compile(r"[0-9a-f]{32}")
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


def parameters(name):
    """从唯一的工具字段清单构造与传输方式无关的 JSON Schema。"""
    _, fields, required = TOOLS[name]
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
    return schema
