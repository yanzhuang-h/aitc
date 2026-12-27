"""兼容旧模型客户端及测试 patch。调用方全部改用 agent.models.openai_compatible 后方可移除。"""

import sys as _sys
from agent.models import openai_compatible as _implementation

_sys.modules[__name__] = _implementation
