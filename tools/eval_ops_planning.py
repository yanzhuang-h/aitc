"""兼容原入口。离线实现归入 evaluation.eval_ops_planning。"""

import sys as _sys
from evaluation import eval_ops_planning as _implementation

if __name__ == "__main__":
    raise SystemExit(_implementation.main())

_sys.modules[__name__] = _implementation
