"""兼容旧命令与对照测试。调用方全部改用 evaluation.ops_investigations 后方可移除。"""

import sys as _sys
from evaluation import ops_investigations as _implementation

_sys.modules[__name__] = _implementation
