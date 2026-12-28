"""兼容原导入。独立安装仅含客户端，显式请求 PlanBridge 时才需要 Core。"""
from agent.plan_backend import PlanBackend, checked_reply


def __getattr__(name):
    if name == "PlanBridge":
        from core.mcp.bridge import PlanBridge

        return PlanBridge
    raise AttributeError(name)
