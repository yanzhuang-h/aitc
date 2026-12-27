"""已验证底数的可选读取。原平台表始终保留，配置变更使旧底数自然失效。"""
import hashlib
import json
import os

from lib.controller_timetable import validate_fixed_reference
from lib.intersection_strategy import get_platform_scope
from lib.decision_materials import approved_document
from lib.instance_roads import TONGZHOU


def fine_turn_roads():
    """通州平台路口全部启用方向底数。

    旧环境变量 AITC_FINE_TURN_SCOPE 不再收窄范围。
    """
    return TONGZHOU | get_platform_scope().dynamic_ids


def uses_fine_turn(road):
    if str(road) not in fine_turn_roads():
        return False
    # 分配器读取运行配置时也会用到时段表，延迟导入避免模块初始化循环。
    from lib.data_ANS.flow_allocator_shadow import uses_live_flow_allocator
    return uses_live_flow_allocator(road)


def reference_signature(parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def approved_slot(road, slot, minute, signature, lows, highs, period, band):
    """只有指定了审核版本，且配置指纹、时段及原安全边界同时匹配才生效。"""
    slot = {**slot, "base_signature": signature}
    path = os.getenv("AITC_APPROVED_FINE_TURN_PATH")
    try:
        document = approved_document(path)
        if document is None:
            return slot
        if document.get("status") != "approved" or not document.get("version"):
            return {**slot, "baseline_issue": "底数版本未核准"}
        half = minute[:3] + ("00" if minute[3:] < "30" else "30")
        record = document.get("roads", {}).get(road, {}).get(signature, {}).get(half)
        if record is None:
            return slot
        greens = record["phase_times"]
        if (not isinstance(greens, list) or len(greens) != len(lows)
                or any(type(v) is not int for v in greens)):
            raise ValueError("invalid baseline phase times")
        validate_fixed_reference(greens, lows, highs)
        if band == "peak" and any(g < b for g, b in zip(greens, period["phase_times"])):
            raise ValueError("approved baseline below peak reference")
        if "max_total_green" in period and sum(greens) > period["max_total_green"]:
            raise ValueError("baseline exceeds total green limit")
        end_hour = int(half[:2]) + (half[3:] == "30")
        end = f"{end_hour:02d}:" + ("00" if half[3:] == "30" else "30")
        return {**slot, "start": max(period["start"], half), "end": min(period["end"], end),
                "phase_times": greens, "platform_phase_times": slot["phase_times"],
                "baseline_version": document["version"]}
    except (KeyError, TypeError, ValueError, OSError, AttributeError) as error:
        return {**slot, "baseline_issue": f"使用平台底数: {type(error).__name__}"}
