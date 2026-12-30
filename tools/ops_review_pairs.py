"""兼容原入口。离线实现归入 evaluation.ops_review_pairs。"""

import sys as _sys
from evaluation import ops_review_pairs as _implementation

if __name__ == "__main__":
    raise SystemExit(_implementation.main())

_sys.modules[__name__] = _implementation
