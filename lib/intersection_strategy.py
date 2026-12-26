"""路口运行策略；上线批次只用于标注，策略由本地onboard登记。"""

import json
from pathlib import Path

from lib.platform_registration import registered_platform_programs
from lib.road_groups import TONGZHOU

# 旧版部署已接入的路口也须经过平台下发校验，即使本地登记缺失。
PLATFORM_PHASE_ROAD_IDS = TONGZHOU

from app.config_store import config_path

_PLAN_OVERRIDES_PATH = config_path("lib/plan_id_overrides.json", Path(__file__).resolve().parent / "plan_id_overrides.json")
_PLAN_OVERRIDES_CACHE = {"signature": None, "data": {}}


def uses_platform_phase_timing(road_id):
    return str(road_id) in PLATFORM_PHASE_ROAD_IDS


def supports_online_experience_growth(road_id):
    """平台配时路口统一使用通过质量检查的在线经验。"""
    return uses_platform_phase_timing(road_id)


def _load_plan_overrides():
    try:
        stat = _PLAN_OVERRIDES_PATH.stat()
    except OSError:
        return {}
    signature = (str(_PLAN_OVERRIDES_PATH), stat.st_mtime_ns, stat.st_size)
    if signature != _PLAN_OVERRIDES_CACHE["signature"]:
        try:
            data = json.loads(_PLAN_OVERRIDES_PATH.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            data = {}
        _PLAN_OVERRIDES_CACHE["data"] = data if isinstance(data, dict) else {}
        _PLAN_OVERRIDES_CACHE["signature"] = signature
    return _PLAN_OVERRIDES_CACHE["data"]


_REGISTRATIONS = _load_plan_overrides()
PLATFORM_ROAD_PROGRAMS = registered_platform_programs(_REGISTRATIONS)
CONTROLLER_SCHEDULE_IDS = {road: str(entry["schedule_id"]) for road, entry in _REGISTRATIONS.items()
                           if isinstance(entry, dict) and "schedule_id" in entry}
PLATFORM_PHASE_ROAD_IDS |= frozenset(PLATFORM_ROAD_PROGRAMS)


def program_id_override(road_id, default=None):
    """读取现有方案号覆盖或单文件登记中的默认方案号。"""
    entry = _load_plan_overrides().get(str(road_id), default)
    return entry.get("program_id", default) if isinstance(entry, dict) else entry


def resolve_output_program_id(road_id, program_id):
    """平台候选携带已选方案号，包含有效的 0 号方案。"""
    if uses_platform_phase_timing(road_id) and type(program_id) is int and program_id >= 0:
        return program_id
    return program_id_override(road_id, program_id)
