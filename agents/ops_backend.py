"""保留原导入和绑定上下文，服务端类型由旧调用者显式按需访问。"""

import sys as _sys
from agent import ops_backend as _implementation

_sys.modules[__name__] = _implementation
