"""只读范围与工具报文约定。请求身份、授权来源及读前读后的有效性检查由宿主负责。"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import math
import re
from types import MappingProxyType
from typing import Mapping

from .observation import FIELDS, GENERATED, TOOLS


SEND = "query_round_send"
WHY = "diagnose_round"
WAVE = "query_round_green_wave"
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
    WAVE: "仅限明确询问绿波或干线协调时核实同批绿波建议，不代表实际执行。",
    SEND: "按发送时刻读取服务器发往平台的出站报文，列出方案号、各阶段时长（含零秒）及发送日志质量。查询发出的内容到此即可。",
    WHY: "按决策时间查配时计算的轮次和批次，列出候选及采纳、回退依据。同一时段有多批时返回批次供选择，可关联同批发送记录。",
}
DIAGNOSTICS = TOOLS.keys() | ROUND_TOOLS.keys()


@dataclass(frozen=True)
class ReadScope:
    """由数据所属 Core 按当前主体生成。revision 应覆盖配置和本次读取的归档版本。"""

    source: str
    revision: str
    roads: Mapping[str, str]
    tools: frozenset[str]
    all_roads: bool = False

    def __post_init__(self):
        if (not all(isinstance(x, str) and x.strip() for x in (self.source, self.revision))
                or not isinstance(self.roads, Mapping) or type(self.all_roads) is not bool
                or not all(isinstance(k, str) and re.fullmatch("[0-9]{1,16}", k)
                           and isinstance(v, str) for k, v in self.roads.items())
                or not isinstance(self.tools, (set, frozenset)) or not self.tools <= DIAGNOSTICS):
            raise ValueError("Core 只读范围无效")
        object.__setattr__(self, "roads", MappingProxyType(dict(self.roads)))
        object.__setattr__(self, "tools", frozenset(self.tools))

    @property
    def ref(self):
        payload = [self.source, self.revision, dict(self.roads), sorted(self.tools), self.all_roads]
        return sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

    def permits(self, name, args):
        if name not in self.tools:
            return False
        if args.get("all_roads") is True:
            return self.all_roads and "cross_id" not in args
        return args.get("cross_id") in self.roads


SCOPE_URI = "aitc://core/read-scope"
SCOPE_META = "aitc/scope-ref"
PLAN_HOST = "127.0.0.1"
PLAN_RESPONSE_LIMIT = 65536


def plan_scope(scope):
    """只校验 plan-v1 的单口字段形状。通过格式校验不能赋予读取资格。"""
    if type(scope) is not ReadScope or scope.tools != {GENERATED} or scope.all_roads or len(scope.roads) != 1:
        raise PermissionError("需要单口结果仓查询授权")
    return scope


def check_plan_token(token):
    if not isinstance(token, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{43,128}", token):
        raise ValueError("需要独立高熵的 Core 访问凭据")


def check_plan_limits(port, max_clients, timeout):
    if (type(port) is not int or not 0 <= port <= 65535 or type(max_clients) is not int
            or not 1 <= max_clients <= 32 or not math.isfinite(timeout) or not 0 < timeout <= 30):
        raise ValueError("回环端口、并发或时限无效")
