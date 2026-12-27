"""兼容旧 HTTP、单口服务及测试 patch。调用方全部改用 agent.ops_routing 后方可移除。"""

import sys as _sys
from agent import ops_routing as _implementation

_sys.modules[__name__] = _implementation
