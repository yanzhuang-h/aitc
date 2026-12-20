"""绿时边界的实际检查证据。只描述已发生的检查，不参与安全判断。"""

from collections import Counter, defaultdict
import re


def bounds_check(checked, missing, road_info, zero_minimum, *, combined=None):
    """接收校验循环记录的阶段下标。时段规则已合并上下限，单独标记来源。"""
    if not checked:
        status = "missing" if missing else "not_applicable"
        source = "missing" if missing else "none"
    else:
        status = "incomplete" if missing else "checked"
        if combined:
            source = combined
        elif not road_info:
            source = "intersection_result_config"
        else:
            source = "road_info" if road_info == checked else "mixed"
    return {
        "status": status, "source": source,
        "checked_indexes": checked, "missing_indexes": missing,
        "road_info_indexes": road_info, "zero_minimum_indexes": zero_minimum,
    }


def read_bounds_check(report):
    """回放与只读查询共用。旧日志只能保留明确来源，不按当前配置补写历史。"""
    unknown = dict(bounds_check([], [], [], []), status="unknown", source="unknown")
    if not isinstance(report, dict):
        return unknown
    if report.get("safety_status") == "no_action":
        return bounds_check([], [], [], [])
    if "bounds_check" not in report:
        message = report.get("msg")
        if isinstance(report.get("controller_period"), dict) and report["controller_period"]:
            unknown["source"] = "controller_period"
        elif message == "OK (road_info fallback)":
            unknown["source"] = "road_info"
        elif (message == "Intersection missing in config" and report.get("check_status") == 1
              or isinstance(message, str) and re.fullmatch(r"Plan [0-9]+ not found for this intersection", message)
              and report.get("check_status") == 2):
            unknown.update(source="missing", status="missing")
        return unknown

    data = report["bounds_check"]
    if not isinstance(data, dict):
        return unknown
    # 日志可能损坏或来自别的版本。只接受无重叠、来源自洽的下标，不透传自由文本。
    checked, missing, road, zero = groups = [
        data.get(key) for key in ("checked_indexes", "missing_indexes", "road_info_indexes", "zero_minimum_indexes")
    ]
    for group in groups:
        if (not isinstance(group, list) or len(group) > 9
                or any(type(i) is not int or not 0 <= i <= 8 for i in group)
                or group != sorted(set(group))):
            return unknown
    combined = data.get("source")
    if combined not in ("controller_period", "platform_timetable"):
        combined = None
    if (set(checked).intersection(missing) or not set(road + zero).issubset(checked)
            or (combined and road)):
        return unknown
    result = bounds_check(checked, missing, road, zero, combined=combined)
    if result["status"] != data.get("status") or result["source"] != data.get("source"):
        return unknown
    return result


class PublishedBounds:
    """按路口和批次统计入仓方案的实际检查。独立配置缺项仍由 safety_gaps 记录。"""

    def __init__(self):
        self.counts = defaultdict(Counter)
        self.gaps = Counter()
        self.first_line = {}

    def observe(self, trace, *, line=None):
        if trace.get("status") != "published":
            return
        check = read_bounds_check(trace.get("safety_report"))
        source, status = check["source"], check["status"]
        self.counts[source][status] += 1
        # 旧记录可能只标了兜底来源，不能据此判定哪些阶段已查或漏查。
        if status in ("missing", "incomplete"):
            plan = trace.get("final_signal_plan")
            program = plan.get("program_id") if isinstance(plan, dict) else None
            if isinstance(program, float) and program.is_integer():
                program = int(program)
            program = str(program) if str(program).isdecimal() else "unknown"
            key = (trace["intersection_id"], program, source, status, tuple(check["missing_indexes"]))
            self.gaps[key] += 1
            if line is not None:
                self.first_line.setdefault(key, line)

    def summary(self):
        gaps = []
        for key, count in sorted(self.gaps.items()):
            road, program, source, status, indexes = key
            gap = {"intersection_id": road, "program_id": program, "source": source,
                   "status": status, "missing_indexes": list(indexes), "count": count}
            if key in self.first_line:
                gap["first_line"] = self.first_line[key]
            gaps.append(gap)
        return {"counts": {source: dict(counts) for source, counts in self.counts.items()}, "gaps": gaps}
