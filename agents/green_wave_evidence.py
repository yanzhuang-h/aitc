"""兼容原只读取证入口，所有调用共享同一模块和查询状态。"""

import sys as _sys
from core.queries import green_wave_evidence as _implementation

_sys.modules[__name__] = _implementation
