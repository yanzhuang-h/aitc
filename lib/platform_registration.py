"""路口登记及实例快照。接管范围由调用方提供，不从传感器或时段表猜测。"""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType


def registered_platform_programs(settings):
    """整数条目仍是既有方案号覆盖；对象条目是新平台路口登记。"""
    return {road: entry["program_id"] for road, entry in settings.items()
            if isinstance(entry, dict) and "program_id" in entry}


def platform_additions(programs, existing, cross_info, road_info, detectors, aliases, *, platform_ids=None):
    from lib.control_functions.global_processors.phase_adapter import phase_bounds
    from lib.data_ANS.platform_phase_semantics import canonical_programs
    from lib.cross_info_functions import _normalize_cross_info

    additions, issues = {}, {}
    resolved_detectors = dict(detectors)
    requested = programs.keys() if platform_ids is None else platform_ids
    for road in sorted(set(requested) - set(existing)):
        try:
            if not road.isdecimal() or str(int(road)) != road:
                raise ValueError("路口编号须使用不带前导零的数字")
            if road in programs and (type(programs[road]) is not int or programs[road] < 0):
                raise ValueError("默认方案号须为非负整数")
            cross = _normalize_cross_info({"cross_info": cross_info.get(road)})
            states = canonical_programs(road, road_info[road])
            if not isinstance(states, dict) or not states:
                raise ValueError("没有已配置的相位方案")
            default = str(programs[road]) if road in programs else None
            if default in states:
                phase_bounds(states[default])
            else:
                # 平台可能已重编方案号。启动只登记收数，实际发放仍由生效时段校验。
                for state in states.values():
                    phase_bounds(state)
            mapping = {int(detector): (road, direction) for detector, direction in cross["jtll_ddbh"].items()}
            for detector, new in mapping.items():
                if detector in resolved_detectors:
                    owner, direction = resolved_detectors[detector]
                    if (str(aliases.get(str(owner), owner)), direction) != new:
                        raise ValueError(f"检测器 {detector} 已映射至 {owner}/{direction}")
        except (KeyError, TypeError, ValueError) as error:
            issues[road] = str(error)
            continue
        additions[road] = mapping
        resolved_detectors.update(mapping)
    return additions, issues


def platform_detectors(roads, cross_info, current, aliases):
    """只替换已接入平台口的检测器。冲突不能按遍历顺序决定归属。"""
    from lib.cross_info_functions import _normalize_cross_info

    retained = {detector: location for detector, location in current.items()
                if str(aliases.get(location[0], location[0])) not in roads}
    owners = {}
    issues = {}
    for road in sorted(roads):
        try:
            cross = _normalize_cross_info({"cross_info": cross_info.get(road)})
            detectors = cross["jtll_ddbh"]
        except (ValueError, TypeError, OverflowError):
            issues[road] = "invalid_cross_info"
            continue
        for detector, direction in detectors.items():
            key = int(detector)
            if key in retained:
                issues[road] = "detector_conflict"
                continue
            if key in owners:
                issues[owners[key][0]] = issues[road] = "detector_conflict"
                continue
            owners[key] = (road, direction)
    retained.update((key, value) for key, value in owners.items() if value[0] not in issues)
    return retained, issues


@dataclass(frozen=True)
class RoadRecord:
    road_id: str
    source: str
    input_kinds: frozenset[str]
    active: bool
    issue: str | None = None
    detectors: tuple[tuple[int, str], ...] = ()
    detector_issue: str | None = None


@dataclass(frozen=True)
class RoadRegistry:
    """同一编号只有一个入口。active 仅表示进入计算，不能代替发送复核。"""

    records: Mapping[str, RoadRecord]
    detector_routes: Mapping[int, tuple[str, str]]
    inputs: Mapping[str, tuple[str, ...]]
    aliases: Mapping[str, str]
    additions: tuple[str, ...]  # 旧输入适配和迁移核对
    revision: int

    @property
    def platform_ids(self):
        return frozenset(r.road_id for r in self.records.values() if r.source == "platform")

    @property
    def active_ids(self):
        return tuple(r.road_id for r in self.records.values() if r.active)

    @property
    def active_platform_ids(self):
        return self.platform_ids.intersection(self.active_ids)

    def legacy_inputs(self):
        """旧收数适配器仍需 list/dict。各实例自行持有，不共享可变对象。"""
        return (list(self.active_ids), {k: list(v) for k, v in self.inputs.items()},
                dict(self.detector_routes))

    def with_layout(self, routes, issues, *, revision=None):
        """换绑只更新传感器证据。缺测口仍可按原规则走参考或拒发。"""
        by_road = {}
        for key, (owner, direction) in routes.items():
            road = self.aliases.get(str(owner), str(owner))
            by_road.setdefault(road, []).append((key, direction))
        records = {road: replace(record, detectors=tuple(by_road.get(road, ())),
                                 detector_issue=issues.get(road))
                   for road, record in self.records.items()}
        return replace(self, records=MappingProxyType(records),
                       detector_routes=MappingProxyType(dict(routes)),
                       revision=self.revision + 1 if revision is None else revision)


def build_registry(existing, platform_ids, programs, cross_info, road_info, detectors, aliases,
                   inputs, *, revision=0, enrolled=None):
    """从已有输入模板与明确登记范围派生快照。旧启动入口保留对象登记条件。"""
    existing = tuple(existing)
    static_ids = set(existing)
    if len(static_ids) != len(existing):
        raise ValueError("duplicate intersection in static inputs")
    platform_ids = frozenset(platform_ids)
    requested = platform_ids if enrolled is None else platform_ids.intersection(enrolled)
    additions, issues = platform_additions(
        programs, static_ids, cross_info, road_info, detectors, aliases, platform_ids=requested,
    )
    routes = dict(detectors)
    for mapping in additions.values():
        routes.update(mapping)
    # 原始收数表可以包含不参加计算的设备编号。保留其原有顺序及分类。
    groups = {}
    kinds = {}
    for kind, ids in inputs.items():
        members = set(ids)
        groups[kind] = tuple(ids) + tuple(road for road in additions if road not in members)
        for road in groups[kind]:
            kinds.setdefault(road, set()).add(kind)
    records = {}
    for road in (*existing, *sorted(platform_ids - static_ids)):
        active = road in static_ids or road in additions
        records[road] = RoadRecord(
            road, "platform" if road in platform_ids else "static",
            frozenset(kinds.get(road, ())), active,
            None if active else issues.get(road, "missing_registration"),
        )
    registry = RoadRegistry(records, {}, MappingProxyType(groups), MappingProxyType(dict(aliases)),
                            tuple(additions), revision)
    return registry.with_layout(routes, {}, revision=revision)
