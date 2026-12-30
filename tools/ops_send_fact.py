"""兼容原入口。离线实现归入 evaluation.ops_send_fact。"""

import sys as _sys
from evaluation import ops_send_fact as _implementation

_sys.modules[__name__] = _implementation
