"""兼容 app.core.tools.signal_timing 的历史导入，实际实现归 core.signal_timing。"""

import sys as _sys
from core import signal_timing as _implementation

_sys.modules[__name__] = _implementation
