"""单口入仓证据。查询层提供一次快照，帧与批次来自同一读取。"""


def project_frame(frame):
    if not frame:
        return None
    return {
        "program": frame.get("programID"),
        "greens": [p.get("duration") for p in frame.get("phase", [])],
    }


def latest_plan(service, cross_id, *, archived):
    """返回证据状态、批次和方案投影。日包不读取当前仓。"""
    if archived:
        return "partial", None, None
    from datahub.memory.manage import MemoryQueryLayer

    if isinstance(service, MemoryQueryLayer):
        results, batch = service.result_snapshot(cross_id)
    else:
        # 旧宿主可能仅实现无参快照契约。
        results, batch = service.result_snapshot() if service else ([], None)
    for row in results:
        frame = (row.get("additional") or {}).get("tlLogic") or {}
        if str(frame.get("id")) == cross_id:
            return "published", batch, project_frame(frame)
    return "no_match" if service else "unavailable", None, None
