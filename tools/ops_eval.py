"""兼容旧命令与对照测试。调用方全部改用 evaluation.ops_eval 后方可移除。"""

import sys as _sys
from evaluation import ops_eval as _implementation

if __name__ == "__main__":
    raise SystemExit(_implementation.main())

_sys.modules[__name__] = _implementation
