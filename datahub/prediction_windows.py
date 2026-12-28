"""兼容预测脚本的旧导入。"""

import sys as _sys
from core.datahub import prediction_windows as _implementation

_sys.modules[__name__] = _implementation
