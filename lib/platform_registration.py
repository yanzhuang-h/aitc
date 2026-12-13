"""由接入记录和现有路口配置推导新平台路口。"""

def registered_platform_programs(settings):
    """整数条目仍是既有方案号覆盖；对象条目是新平台路口登记。"""
    return {road: entry["program_id"] for road, entry in settings.items()
            if isinstance(entry, dict) and "program_id" in entry}


def platform_additions(programs, existing, cross_info, road_info, detectors, aliases):
    from lib.control_functions.global_processors.phase_adapter import phase_bounds
    from lib.cross_info_functions import _normalize_cross_info

    additions, issues = {}, {}
    resolved_detectors = dict(detectors)
    for road in sorted(programs.keys() - set(existing)):
        try:
            if not road.isdecimal() or str(int(road)) != road:
                raise ValueError("路口编号须使用不带前导零的数字")
            if type(programs[road]) is not int or programs[road] < 0:
                raise ValueError("默认方案号须为非负整数")
            cross = _normalize_cross_info({"cross_info": cross_info.get(road)})
            states = road_info[road]
            if not isinstance(states, dict) or not states:
                raise ValueError("没有已配置的相位方案")
            default = str(programs[road])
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
            if any(str(int(key)) != key for key in detectors):
                raise ValueError("检测器编号须使用规范数字")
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
