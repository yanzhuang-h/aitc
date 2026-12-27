"""总控模型端点的进程内熔断。锁仅保护准入和结果记账。"""

from dataclasses import dataclass
import math
import os
from threading import Lock
from time import monotonic

from agent.models.errors import ModelRequestError, ModelTimeoutError, ModelUnavailableError
from agent.models.usage import endpoint_id


def endpoint_fault(exc):
    if isinstance(exc, (TimeoutError, ConnectionError, ModelTimeoutError)):
        return True
    if isinstance(exc, ModelUnavailableError):
        code = exc.status_code
        return code is None or code == 408 or 500 <= code < 600
    return False


class CircuitOpen(RuntimeError):
    """冷却中，或已有半开探测在途。"""


@dataclass
class State:
    mode: str = "closed"
    failures: int = 0
    generation: int = 0
    retry_at: float = 0


class EndpointBreakers:
    def __init__(self, threshold=3, cooldown=20.0, clock=monotonic):
        if type(threshold) is not int or threshold < 1 or not math.isfinite(cooldown) or cooldown <= 0:
            raise ValueError("熔断阈值需为正整数，冷却秒数需为有限正数")
        self.threshold = threshold
        self.cooldown = cooldown
        self.clock = clock
        self.lock = Lock()
        self.states = {}

    def invoke(self, gateway, request, event):
        key = endpoint_id(gateway)
        event.update(endpoint_id=key, probe=False, network_attempted=False)
        if key is None:
            event.update(breaker_before="local", breaker_after="local", invoked=True)
            return gateway.invoke_sync(request)

        with self.lock:
            state = self.states.setdefault(key, State())
            event["breaker_before"] = state.mode
            if state.mode == "open" and self.clock() >= state.retry_at:
                state.mode = "half_open"
                event["probe"] = True
            elif state.mode != "closed":
                event.update(
                    breaker_after=state.mode,
                    failures=state.failures,
                    skipped="probe_in_flight" if state.mode == "half_open" else "cooldown",
                )
                raise CircuitOpen()
            generation = state.generation
            event.update(breaker_admitted=state.mode, network_attempted=True, invoked=True)
        succeeded = False
        fault = False
        try:
            response = gateway.invoke_sync(request)
            succeeded = True
            return response
        except ModelRequestError:
            event.update(invoked=False, network_attempted=False)
            raise
        except Exception as exc:
            fault = endpoint_fault(exc)
            event["endpoint_fault"] = fault
            raise
        finally:
            with self.lock:
                if generation != state.generation:
                    event["stale_completion"] = True
                elif succeeded:
                    state.mode = "closed"
                    state.failures = 0
                elif fault:
                    state.failures += 1
                    if event["probe"] or state.failures >= self.threshold:
                        state.mode = "open"
                        state.generation += 1
                        state.retry_at = self.clock() + self.cooldown
                elif event["probe"]:
                    # 业务错误不能证明探测成功，也不追加故障或再罚一个冷却窗口。
                    state.mode = "open"
                    state.retry_at = self.clock()
                    state.generation += 1
                event.update(breaker_after=state.mode, failures=state.failures)


_shared = None
_shared_lock = Lock()


def shared_breakers():
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = EndpointBreakers(
                int(os.getenv("AITC_OPS_BREAKER_THRESHOLD", "3")),
                float(os.getenv("AITC_OPS_BREAKER_COOLDOWN_SECONDS", "20")),
            )
        return _shared
