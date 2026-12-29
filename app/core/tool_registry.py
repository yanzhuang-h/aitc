"""兼容旧导入，复用 infra.tool_registry 的实现。"""

import sys as _sys
from infra import tool_registry as _implementation

_sys.modules[__name__] = _implementation
