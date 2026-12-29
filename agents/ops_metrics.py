"""兼容整包旧入口及测试 patch，和 agent.ops_metrics 共用实现。"""

import sys as _sys
from agent import ops_metrics as _implementation

_sys.modules[__name__] = _implementation
