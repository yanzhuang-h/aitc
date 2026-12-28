"""兼容 runtime.input_diagnostics 的历史导入，实际实现归 core.runtime.input_diagnostics。"""

import sys as _sys
from core.runtime import input_diagnostics as _implementation

_sys.modules[__name__] = _implementation
