"""协调策略调度。review_batch 只读核对入仓结果，decide 保留原有分组接口。"""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, Future, wait
from copy import deepcopy
from dataclasses import dataclass
import logging
from threading import Lock, Thread
import time
from typing import Any

from .coordination_shadow import arbitrate_shadow


@dataclass(frozen=True)
class RegionScope:
    """由接入方登记区域成员和版本，建议方不得自行扩展范围。"""

    region_id: str
    config_version: str
    members: tuple[str, ...]
    max_feedback_age_seconds: int
    enabled: bool = False

    def __post_init__(self):
        if (type(self.enabled) is not bool or type(self.max_feedback_age_seconds) is not int
                or self.max_feedback_age_seconds <= 0 or not isinstance(self.members, tuple)
                or not self.members or not all(isinstance(s, str) and s.strip()
                                               for s in (self.region_id, self.config_version, *self.members))
                or len(set(self.members)) != len(self.members)):
            raise ValueError("区域范围、版本、灯态有效期或启用标记无效")


def _now_ms():
    return int(time.time() * 1000)


class SynergyScheduler:
    """多路口协同调度判断。"""

    def __init__(
        self,
        green_wave_controller: Any | None = None,
        emergency_controller: Any | None = None,
        logger: logging.Logger | None = None,
        *, region_controller=None,
    ) -> None:
        self.green_wave = green_wave_controller
        self.region = region_controller
        # 超时不取消正在运行的 Python 代码。每种策略最多占一个槽，旧结果不会流入下一批。
        self._slots = {"green_wave": Lock(), "region": Lock()}
        self.emergency = emergency_controller
        self.logger = logger or logging.getLogger("aitc.control.scheduler")

    def decide(
        self,
        cross_ids: list[str],
        context: dict[str, Any],
    ) -> dict[str, Any]:
        """为一批路口做调度决策。

        返回:
            {
              "direct": [走单点直发的路口],
              "green_wave": [[成组走绿波的路口], ...],
              "emergency": [走应急控制的路口],
            }

        骨架实现：默认全部直发，绿波/应急条件接入后按需分流。
        """
        emergency_ids: list[str] = []
        if self.emergency is not None:
            emergency_ids = self.emergency.detect(context)

        green_wave_groups: list[list[str]] = []
        if self.green_wave is not None and self.green_wave.should_apply(cross_ids, context):
            green_wave_groups.append(list(cross_ids))

        emergency_set = set(emergency_ids)
        green_wave_set = {c for group in green_wave_groups for c in group}
        direct = [c for c in cross_ids if c not in emergency_set and c not in green_wave_set]
        return {
            "direct": direct,
            "green_wave": green_wave_groups,
            "emergency": emergency_ids,
        }

    def review_batch(self, batch, corridor, *, deadline_ms, decisions, finals, region=None, logger=None):
        """入仓后只读。仅把独立快照给策略，接收时钟由总控记录，各批的 Future 互不复用。"""
        jobs = [(corridor.corridor_id, "green_wave", self.green_wave, corridor)]
        if region is not None:
            if region.region_id == corridor.corridor_id or not set(region.members) <= batch["roads"].keys():
                raise ValueError("区域编号重复或超出采集范围")
            jobs.append((region.region_id, "region", self.region, region))
        results = {key: None for key, *_ in jobs}
        pending, arrivals = {}, {}

        def review():
            return arbitrate_shadow(batch, {corridor.corridor_id: corridor}, results, {
                "as_of_ms": _now_ms(), "deadline_ms": deadline_ms, "received_at_ms": arrivals,
                "decisions": decisions, "flow_control_final": finals,
            }, region=region, clock_ms=_now_ms)

        def skip(key, kind, scope, reason):
            results[key] = {
                "batch_id": batch["batch_id"], "config_version": scope.config_version,
                "region_id" if kind == "region" else "corridor_id": key,
                "status": "skipped", "reason": reason,
            }

        def compute(strategy, scope, slot, future):
            try:
                snapshot = deepcopy(batch)
                started = _now_ms()
                if started >= deadline_ms:
                    result = None, None  # 调度排队或快照复制已耗尽预算，不调用策略。
                else:
                    proposal = strategy.recommend(snapshot, scope, evaluated_at_ms=started)
                    result = deepcopy(proposal), _now_ms()
            except Exception as error:
                slot.release()
                future.set_exception(error)
            else:
                slot.release()
                future.set_result(result)

        for key, kind, strategy, scope in jobs:
            if not scope.enabled or strategy is None:
                continue
            elif _now_ms() >= deadline_ms:
                skip(key, kind, scope, "timeout")
            elif not self._slots[kind].acquire(blocking=False):
                skip(key, kind, scope, "strategy_busy")
            else:
                future = Future()
                pending[future] = (key, kind, scope)
                thread = Thread(target=compute, args=(strategy, scope, self._slots[kind], future),
                                daemon=True, name=f"aitc-{kind}-shadow")
                try:
                    thread.start()
                except RuntimeError as error:
                    self._slots[kind].release()
                    future.set_exception(error)
        wait_until = deadline_ms
        while pending:
            done, _ = wait(pending, timeout=max(0, wait_until - _now_ms()) / 1000,
                           return_when=FIRST_COMPLETED)
            if not done:
                for key, kind, scope in pending.values():
                    skip(key, kind, scope, "timeout")
                break
            for future in done:
                key, kind, scope = pending.pop(future)
                if (error := future.exception()) is not None:
                    (logger or self.logger).warning("corridor_review_failed batch_id=%s strategy=%s error=%s",
                                                    batch["batch_id"], kind, type(error).__name__)
                    skip(key, kind, scope, "strategy_error")
                    continue
                results[key], received = future.result()
                if received is None:
                    skip(key, kind, scope, "timeout")
                    continue
                arrivals[key] = received
                if received >= deadline_ms:
                    skip(key, kind, scope, "late_result")
            if pending:
                # 仅已通过预检的建议可缩短另一方的等待。按先到期的有效期或总截止，
                # 留出剩余时间的 20%（最多 50ms）给调度唤醒和复核，最终仍以实际时钟裁决。
                first = review()
                for item in (*first["corridors"].values(), first.get("region")):
                    if item and not item["issues"]:
                        end = min(deadline_ms, item["valid_until_ms"])
                        wait_until = end - min(50, max(1, (end - first["as_of_ms"]) // 5))
        return review()
