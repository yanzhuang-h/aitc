"""兼容旧导入，复用 contracts.tool_response 的实现。"""

import sys as _sys
from contracts import tool_response as _implementation

_sys.modules[__name__] = _implementation
