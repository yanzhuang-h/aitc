"""存量平台策略与当前实例的追加范围。调度号、方案号和接管授权互相独立。"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
from types import MappingProxyType
from pathlib import Path

from app.paths import PLATFORM_ONLY
from lib.platform_registration import registered_platform_programs
from lib.instance_roads import TONGZHOU

# 旧版部署已接入的路口也须经过平台下发校验，即使本地登记缺失。
PLATFORM_PHASE_ROAD_IDS = TONGZHOU

from app.config_store import config_path

_PLAN_OVERRIDES_PATH = config_path("lib/plan_id_overrides.json", Path(__file__).resolve().parent / "plan_id_overrides.json")
_PLAN_OVERRIDES_CACHE = {"signature": None, "data": {}}


@dataclass(frozen=True)
class PlatformScope:
    platform_ids: frozenset[str]
    schedule_ids: MappingProxyType
    zero_ids: frozenset[str]
    revision: str
    dynamic_ids: frozenset[str] = frozenset()


_SCOPE = ContextVar("platform_scope", default=PlatformScope(frozenset(), MappingProxyType({}), frozenset(), ""))


def get_platform_scope():
    return _SCOPE.get()


@contextmanager
def platform_scope(platform_ids, *, schedule_ids=None, zero_ids=(), revision="", dynamic_ids=()):
    """由实例绑定已核验的身份；身份本身不授予计算或发送权限。"""
    roads = frozenset(map(str, platform_ids))
    selected = {str(road): str(value) for road, value in (schedule_ids or {}).items()}
    if not selected.keys() <= roads or any(not value.isdecimal() for value in selected.values()):
        raise ValueError("invalid selection for platform scope")
    zero = frozenset(map(str, zero_ids))
    if not zero <= roads:
        raise ValueError("zero stage outside platform scope")
    # 受信源只补充新口能力，不能改变存量策略或单独产生路口身份。
    dynamic = frozenset(map(str, dynamic_ids)) - PLATFORM_PHASE_ROAD_IDS
    if not dynamic <= roads:
        raise ValueError("dynamic capability outside platform scope")
    scope = PlatformScope(roads, MappingProxyType(selected), zero, str(revision), dynamic)
    token = _SCOPE.set(scope)
    try:
        yield scope
    finally:
        _SCOPE.reset(token)


def uses_platform_phase_timing(road_id):
    return str(road_id) in PLATFORM_PHASE_ROAD_IDS or str(road_id) in _SCOPE.get().platform_ids


def requires_schedule(road_id):
    """仅实例追加的新口须有时段依据。原登记口保留已有人工和自适应兼容路径。"""
    return str(road_id) in _SCOPE.get().platform_ids and str(road_id) not in PLATFORM_PHASE_ROAD_IDS


def uses_lane_coverage(road_id):
    """采用方向底数的存量及新增标准口都须复核车道掩码，未测的零槽不当成零流量。"""
    return str(road_id) in TONGZHOU or requires_schedule(road_id)


def selected_schedule_id(road_id):
    road = str(road_id)
    return _SCOPE.get().schedule_ids.get(road, CONTROLLER_SCHEDULE_IDS.get(road, "1"))


def permits_leading_zero(road_id):
    return str(road_id) in TONGZHOU or str(road_id) in _SCOPE.get().zero_ids


def timetable_policy():
    """影响编译的输入，参与 Nacos 去重；不把每轮批次号当作配置变化。"""
    scope = _SCOPE.get()
    return [sorted(PLATFORM_PHASE_ROAD_IDS | scope.platform_ids),
            sorted({**CONTROLLER_SCHEDULE_IDS, **scope.schedule_ids}.items()),
            sorted(TONGZHOU | scope.zero_ids)]



def supports_online_experience_growth(road_id):
    """平台配时路口统一使用通过质量检查的在线经验。"""
    return uses_platform_phase_timing(road_id)


def _load_plan_overrides():
    if PLATFORM_ONLY:
        return {}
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
    if requires_schedule(road_id):
        return default
    entry = _load_plan_overrides().get(str(road_id), default)
    return entry.get("program_id", default) if isinstance(entry, dict) else entry


def resolve_output_program_id(road_id, program_id):
    """平台候选携带已选方案号，包含有效的 0 号方案。"""
    if uses_platform_phase_timing(road_id) and type(program_id) is int and program_id >= 0:
        return program_id
    return program_id_override(road_id, program_id)
