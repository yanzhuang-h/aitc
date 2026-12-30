"""学习证据的只读投影。只用传入的记录，不查文件、版本或当前经验池。"""

LEARNING_LABELS = {
    "invalid_queue": "排队记录异常，暂缓采样",
    "missing_lane_mapping": "缺车道映射", "no_eligible_lanes": "无可学习的受控车道",
    "missing_detector": "缺检测器映射", "no_stable_windows": "无稳定周期窗口",
    "no_usable_flow": "无有效过车记录", "no_observations": "无方向观测", "no_qualified_samples": "观测未产生达标样本",
    "qualified": "有达标样本", "rebuild_required": "需按日期重建",
}


def matched_experience_seconds(decisions):
    """方向阈值命中。冷启动和超容量分支也可能填入正秒数。"""
    if not isinstance(decisions, dict):
        return {}
    return {
        direction: row["table_green_time"] for direction, row in decisions.items()
        if direction in ("L", "R", "U", "D", "LTL", "RTL", "UTL", "DTL")
        and isinstance(row, dict) and row.get("status") == "matched_capacity_threshold"
        and type(row.get("requested_flow")) is int and row["requested_flow"] > 0
        and type(row.get("table_green_time")) is int and row["table_green_time"] > 0
        and not row.get("fallback_source")
    }


def daily_roads(report, roads):
    """按路口读取当日训练记录。未记录的覆盖与样本数保持未知。"""
    coverage = report.get("learning_coverage", {})
    collected = report.get("pool_collection_road_ids", report.get("target_road_ids"))
    covered = set(collected or ()) | coverage.keys()
    result = {}
    for road in roads:
        item = coverage.get(road, {})
        status = item.get("status")
        result[road] = {
            "covered": road in covered if collected is not None or road in coverage else None,
            "missing_cross": road in report.get("missing_crosses", []),
            "requires_chronological_rebuild": (
                status == "rebuild_required" or road in report.get("rebuild_required_roads", [])
            ),
            "learning_status": status,
            "stable_windows": item.get("stable_windows"),
            "observations": item.get("observations"),
            "accepted_flow": item.get("accepted_flow"),
            "invalid_lane": item.get("invalid_lane"),
            "missing_lane_directions": item.get("missing_lane_directions"),
            "qualified_samples": item.get("candidate_count"),
        }
    return result
