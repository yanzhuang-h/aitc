"""兼容旧导入，复用 infra.schema_types 的实现。"""

import sys as _sys
from infra import schema_types as _implementation

_sys.modules[__name__] = _implementation
