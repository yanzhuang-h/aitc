"""兼容 datahub.validation 的历史导入，实际实现归 core.datahub.validation。"""

import sys as _sys
from core.datahub import validation as _implementation

_sys.modules[__name__] = _implementation
