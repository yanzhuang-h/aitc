"""兼容旧观测入口。仅整包的本地查询需要加载历史取证和读仓实现。"""

from agent.ops_backend import read_handler, register_observations
from agent.ops_time import BJ, observation_moment as _moment
from contracts.tool_response import ToolResponse, _reply, plan_reply
from contracts.observation import (
    DataKind, FIELDS, FLOW_ID, GENERATED, KINDS, LATEST, LEARNING, MEMBER, PASSAGES, RAW,
    RECORD, SENT, TOOLS, parameters,
)


def register(registry, service=None, *, backend=None, plan_only=False):
    local = None
    if backend is None and not plan_only:
        from core.queries.observations import _local_handlers

        local = _local_handlers(service)
    register_observations(registry, backend=backend, plan_only=plan_only, local=local)
