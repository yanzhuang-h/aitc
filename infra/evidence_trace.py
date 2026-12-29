"""按调用上下文转交只读取证步骤，未绑定时不创建追踪或加载客户端。"""

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar

_observer = ContextVar("evidence_observer", default=None)


@contextmanager
def observe_with(factory):
    token = _observer.set(factory)
    try:
        yield
    finally:
        _observer.reset(token)


def step(name, **fields):
    observer = _observer.get()
    if observer is None:
        return nullcontext({"name": name, "status": "ok", **fields})
    return observer(name, **fields)
