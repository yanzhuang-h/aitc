"""兼容原入口。离线实现归入 evaluation.eval_ops_agent。"""

import sys as _sys
from evaluation import eval_ops_agent as _implementation

# 独立安装程序只读取此行核对 git archive 来源，不导入评测依赖。
ARCHIVE_COMMIT = "$Format:%H$"

if __name__ == "__main__":
    raise SystemExit(_implementation.main())

_sys.modules[__name__] = _implementation
