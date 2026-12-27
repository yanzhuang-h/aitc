"""总控的 LangChain 接口。仅在需要模型查证时导入，缓存不持有会话和服务实例。"""

from functools import lru_cache
from uuid import uuid4

from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware
from langchain.tools import ToolRuntime, tool
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.messages.tool import tool_call
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.runtime import get_runtime
from pydantic import ConfigDict

from .ops_agent import _Investigation


def _read_tool(name, description):
    # 模型只能选名字。查询参数取自当前请求及同批证据，模型不可覆盖。
    @tool(name, description=description)
    def read(runtime: ToolRuntime[_Investigation]) -> str:
        return runtime.context.execute(name, runtime.tool_call_id)

    return read


class _ApprovedTools(AgentMiddleware):
    """共用编译后的程序，按本轮已确认步骤缩小模型可见的工具集合。"""

    def wrap_model_call(self, request, handler):
        run = request.runtime.context
        if not run.host.planning:  # 冻结基线没有确认协议
            return handler(request)
        allowed = {step["tool"] for step in run.steps}
        return handler(request.override(tools=[t for t in request.tools if t.name in allowed]))


class _EvidenceModel(BaseChatModel):
    """兼容仅返回 JSON 动作的端点，将已经校验的单个动作交给 ToolNode。"""

    # Cython 编译后方法类型不同，不能让 Pydantic 将 bind_tools 当作模型字段。
    model_config = ConfigDict(ignored_types=(type(_read_tool),))

    @property
    def _llm_type(self):
        return "aitc-diagnostic-gateway"

    def bind_tools(self, tools, **kwargs):
        return self.bind(tool_names=tuple(item.name for item in tools))

    def _generate(self, messages, stop=None, run_manager=None, *, tool_names, **kwargs):
        run = get_runtime(_Investigation).context
        name = run.next_tool(after_tool=isinstance(messages[-1], ToolMessage))
        calls = []
        if name:
            if name not in tool_names:
                raise ValueError("未绑定的诊断工具")
            # JSON 动作协议没有服务端 call ID，同一个 ID 贯穿 ToolNode 和业务追踪。
            calls.append(tool_call(name=name, args={}, id=uuid4().hex))
        message = AIMessage(content="", tool_calls=calls)
        return ChatResult(generations=[ChatGeneration(message=message)])


@lru_cache(maxsize=1)
def evidence_agent(descriptions):
    """只按只读工具签名复用编译结果。处理器、预算和证据经每次 invoke 的 context 注入。"""
    tools = [_read_tool(name, description) for name, description in descriptions]
    return create_agent(_EvidenceModel(cache=False), tools=tools, context_schema=_Investigation,
                        middleware=[_ApprovedTools()])
