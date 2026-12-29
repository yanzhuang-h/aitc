"""只读交通取证工具。日期、文件范围及可见字段在宿主侧确定。"""

from datetime import date as Date, datetime, timedelta
import json
import os
from pathlib import Path
import re

from contracts.evidence_time import (
    BJ, SEND_EVIDENCE_NOTE, archive_window_end, local_stamp as _stamp, observation_moment as _moment,
)
from contracts.tool_response import ToolResponse, _reply, plan_reply
from core.queries import plans
from datahub.memory.manage import MemoryQueryLayer  # 保留旧模块对外可见的查询层类型。
from datahub.archive import day_snapshot, verified_day, archive_dirs, archives, daily_files as _files, read_rows
from datahub.archive_index import evidence_lines
from datahub.classifier import DataKind, classify_data
from datahub.flow_index import FLOW_ID, indexed_lines
from datahub.writer import RuntimeDataWriter
from infra.send_evidence import sent_timestamp, socket_timestamp
from contracts.observation import FIELDS, GENERATED, KINDS, LATEST, LEARNING, MEMBER, PASSAGES, RAW, RECORD, SENT, TOOLS
from infra.evidence_trace import step
from .plans import project_frame as _frame


def __getattr__(name):
    # 仅兼容显式请求原模块注册函数的整包调用者。Core 自身不装配 Agent。
    if name == "register":
        from agents.observation_contract import register

        return register
    raise AttributeError(name)


class RoadDirectoryError(ValueError):
    """路口目录无法判定时的公开提示。"""


def local_roads(configured):
    """日包优先。仅非日包读取允许使用宿主目录或当前配置。"""
    from app import paths

    root = Path(os.getenv("AITC_DIAGNOSTIC_LOG_DIR", paths.DATA_ROOT))
    if package := verified_day():
        file = day_snapshot(root, package, "config", "lib/cross_info.json")
        if not file:
            raise RoadDirectoryError("日包路口配置缺失或日内有变动，无法核实统一路口目录。")
    else:
        if configured is not None:
            return configured
        file = root / "cross_info.json"
        if not file.is_file():
            file = paths.CONFIG_BASE / "lib" / "cross_info.json"
    try:
        raw = json.loads(file.read_bytes())
        return {k: v.get("cross_name") or v.get("crossName") or "" for k, v in raw.items()}
    except (OSError, ValueError, AttributeError):
        raise RoadDirectoryError("无法核验路口目录，请检查当前归档的 cross_info.json。") from None


def _flow_rows(path, audit, lookup):
    with step("flow_lookup", date=path.name[:10]) as event:
        lines = None if verified_day() else indexed_lines(path, lookup)
        event["mode"] = "index" if lines is not None else "scan"
        yield from read_rows(path, audit, lines=lines)


def _road_rows(path, kind, road, audit, batch=None):
    with step("archive_lookup", kind=kind) as event:
        lines = None if verified_day() else evidence_lines(path, kind, road, batch=batch)
        event["mode"] = "scan" if lines is None else "index"
        yield from read_rows(path, audit, marker=batch.encode() if batch else None, lines=lines)


def _detectors(road, directory):
    if package := verified_day():
        config = day_snapshot(archive_dirs()[0], package, "config", "lib/cross_info.json")
        if not config:
            raise ValueError("日包缺少唯一的同期检测器映射，无法按路口核实报文")
        return set(json.loads(config.read_bytes()).get(road, {}).get("jtll_ddbh", {}))
    config = directory / "cross_info.json"
    if not config.is_file() and directory.name in RAW:
        config = directory.parent / "cross_info.json"
    if config.is_file():
        mapping = json.loads(config.read_bytes()).get(road, {}).get("jtll_ddbh", {})
        return set(mapping)
    import Lambdas

    return {
        str(k)
        for k, (r, _) in Lambdas.location_to_intersection_lambda.items()
        if str(Lambdas.aibi_to_xinkongji.get(r, r)) == road
    }


def _belongs(row, road, detectors):
    for field in ("CrossId", "Cross_id", "cross_id", "intersection_id"):
        if field in row:
            return str(row[field]) == road
    return str(row.get("jtll_ddbh")) in detectors


def _payload(kind, row):
    keys = (
        "jtll_ddbh",
        "ycsb_cdbh",
        "ycsb_xsfx",
        "curStageNo",
        "stagePlanNo",
        "curStageRemainLen",
        "curStageLen",
        "rid",
        "inter_id",
        "distance",
        "deviceNo",
        "deviceId",
        "eventType",
        "time",
        "ts",
        "start_time",
        "heartbeat",
        "AITC_FLOW_ID",
    )
    safe = {k: row[k] for k in keys if isinstance(row.get(k), (str, int, float))}
    if kind == "queue" and isinstance(row.get("car_nums"), list):
        safe["lane_count"] = len(row["car_nums"])
    return safe


def _flow_row(file, n, r):
    ts = datetime.fromtimestamp(int(r["ts"]) / 1000, BJ)
    log_time = _stamp(r.get("AITC_SYS_TS"))
    return dict(
        record=f"{file.name}#L{n}",
        observation_id=r.get("AITC_FLOW_ID"),
        event_at=ts.isoformat(timespec="milliseconds"),
        logged_at=log_time.isoformat() if log_time else None,
        **_payload("flow", r),
    )


def _complete(audit):
    return bool(audit) and all(v["state"] == "read_ok" and not v["invalid"] for v in audit.values())


def _flow_files(day, end):
    known = archives("flow")
    while day <= end:
        d = day.isoformat()
        yield known.get(d) or _files(d)["flow"]
        if day == end:
            break
        day += timedelta(days=1)


def archive_limit(day, archive_end):
    if package := verified_day(day=day.isoformat()):
        if archive_end and archive_end != package["day"]:
            raise ValueError("日包查询不能跨到其他归档日")
        return day
    return archive_window_end(day, archive_end)


def passages(date, time, cross_id=None, archive_end=None, all_roads=False):
    # ToolRegistry 也服务于独立 MCP 客户端。遗漏路口绝不能隐式扫描所有路口。
    if type(all_roads) is not bool or (cross_id is not None and all_roads):
        raise ValueError("请指定单个路口或明确查询全部路口")
    if not all_roads and not cross_id:
        return _reply(None, "clarify", "请补充路口编号，或明确要求查询全部路口。")
    start = _moment(date, time)
    end = start + timedelta(minutes=1)
    last = archive_limit(start.date(), archive_end)
    audit = {}
    hits = []
    late = []
    count = 0
    left, right = int(start.timestamp() * 1000), int(end.timestamp() * 1000)
    for file in _flow_files(start.date(), last):
        detectors = _detectors(cross_id, file.parent) if cross_id else set()
        for n, r in _flow_rows(file, audit, (left, right)):
            if cross_id and not _belongs(r, cross_id, detectors):
                continue
            try:
                stamp = int(r["ts"])
                if not left <= stamp < right:
                    continue
                record = _flow_row(file, n, r)
            except (KeyError, ValueError, TypeError, OSError, OverflowError):
                audit[str(file)]["invalid"] += 1
                continue
            count += 1
            if file.name[:10] > record["event_at"][:10] and len(late) < 5:
                late.append(record)
            if len(hits) < 50:
                hits.append(record)
    complete = _complete(audit)
    if verified_day():
        complete = False
    needed = [p for p, v in audit.items() if v["state"] != "read_ok" or v["invalid"]]
    if verified_day():
        needed.append("仅核对本日包，无法排除后续日期迟到记录")
    text = (
        f"按北京时间过车时间 ts，在 {start:%F %T} 起的一分钟内查到 {count} 条。"
        if complete
        else f"已确认 {count} 条，归档不完整，请补齐或核查 {'、'.join(needed)}。"
    )
    examples = {r["record"]: r for r in (late + hits[:5])}
    for row in list(examples.values())[:5]:
        text += f"{row['record']} 过车 {row['event_at']}，日志记录时间 {row['logged_at']}。"

    return _reply(
        cross_id,
        "partial" if not complete else "matched" if count else "no_match",
        ("统计范围为整个归档的全部路口。" if all_roads else "") + text,
        records=hits,
        late_examples=late,
        verified=count,
        total=count if complete else None,
        needed=needed,
        sources=audit,
    )


class ObservationQueries:
    def __init__(self, service=None):
        self.service = service

    def latest(self, cross_id, date=None, time=None, kind=None):
        cutoff = _moment(date, time)
        kinds = (kind,) if kind else KINDS
        if kind and kind not in KINDS:
            raise ValueError("不支持的报文类型")
        checked = []
        best = None

        def consider(k, at, payload, source, field):
            nonlocal best
            if not at or (cutoff and at > cutoff):
                return
            rank = (field == "received_at", at)
            if best is None or rank > (best[1]["time_field"] == "received_at", best[0]):
                best = (
                    at,
                    dict(
                        kind=k,
                        source=source,
                        time_field=field,
                        at=at.isoformat(),
                        payload=_payload(k, payload),
                    ),
                )

        package = verified_day(day=date)
        if self.service is not None and not package:
            if self.service.datahub is not None:
                view = self.service.datahub.query(cross_id, kind=kind, include_snapshot=False)
                checked.append("DataHub")
                for event in view.events:
                    if event.kind.value in kinds:
                        consider(
                            event.kind.value,
                            _stamp(event.received_at),
                            event.payload,
                            "DataHub/" + event.source.value,
                            "received_at",
                        )
            if self.service.has_runtime_history:
                checked.append("runtime_history")
                for k in kinds:
                    row = self.service.latest_received(k, cross_id, cutoff)
                    if row:
                        consider(
                            k,
                            _stamp(row["received_at"]),
                            row["payload"],
                            "runtime_history/" + row["source"],
                            "received_at",
                        )
        searched = list(kinds) if checked else []
        audit = {}
        if best is None:
            hub = self.service.datahub if self.service and not package else None
            for k in kinds:
                category = RuntimeDataWriter.category(DataKind(k))
                for day, file in sorted(archives(category).items(), reverse=True):
                    if cutoff and day > str(cutoff.date()):
                        continue
                    if best and day < str(best[0].date()):
                        break
                    if k not in searched:
                        searched.append(k)
                    det = _detectors(cross_id, file.parent) if k in RAW else set()
                    for n, row in read_rows(file, audit):
                        if (
                            category in ("online", "radar")
                            and classify_data(
                                row, source="http" if category == "radar" else "tcp"
                            ).kind.value
                            != k
                        ):
                            continue
                        if k in RAW or package:
                            matches = _belongs(row, cross_id, det)
                        else:
                            if hub is None:
                                import Lambdas
                                from datahub.service import TrafficDataHub

                                hub = TrafficDataHub(lambdas_module=Lambdas)
                            matches = cross_id in hub.resolve_intersection_ids(DataKind(k), row)
                        if matches:
                            received = _stamp(row.get("received_at"))
                            logged = _stamp(row.get("AITC_SYS_TS"))
                            if not received and not logged:
                                audit[str(file)]["invalid"] += 1
                                continue
                            consider(
                                k,
                                received or logged,
                                row,
                                f"{file}#L{n}",
                                "received_at" if received else "AITC_SYS_TS",
                            )
        if not best:
            return _reply(
                cross_id,
                "partial"
                if audit and not _complete(audit)
                else "no_match"
                if checked or audit
                else "file_missing",
                "在可查材料中未找到匹配上报。",
                kinds=searched,
                sources={"checked": checked, "archives": audit},
            )
        _, row = best
        meaning = "系统接收时间" if row["time_field"] == "received_at" else "日志记录时间"
        return _reply(
            cross_id,
            "latest" if not audit or _complete(audit) else "partial",
            f"已查 {', '.join(searched)}。最近可核验的 {row['kind']} 报文来自 {row['source']}，北京时间{meaning} {row['at']}，内容 {row['payload']}。",
            report=row,
            kinds=searched,
            sources={"checked": checked, "archives": audit},
        )

    def generated(self, cross_id):
        # 兼容原取证和工具入口。日包边界由宿主核实，Core 只读注入的同一结果仓。
        result = plans.latest_plan(self.service, cross_id, archived=bool(verified_day()))
        return plan_reply(cross_id, *result)

    def sent(self, cross_id, date=None, time=None):
        verified_day(day=date)
        cutoff = _moment(date, time)
        audit = {}
        best = None
        for day, file in sorted(archives("send").items(), reverse=True):
            if cutoff and day > str(cutoff.date()):
                continue
            if best and day < str(best[0].date()):
                break
            for n, r in _road_rows(file, "send", cross_id, audit):
                extra = r.get("additional")
                frame = extra.get("tlLogic") if isinstance(extra, dict) else None
                if not isinstance(frame, dict) or not isinstance(frame.get("phase"), list):
                    audit[str(file)]["invalid"] += 1
                    continue
                if str(frame.get("id")) != cross_id:
                    continue
                at = _stamp(sent_timestamp(r))
                if not at or any(
                    not isinstance(v, dict) or type(v.get("duration")) not in (float, int)
                    for v in frame["phase"]
                ):
                    audit[str(file)]["invalid"] += 1
                    continue
                if at and (not cutoff or at <= cutoff) and (not best or at >= best[0]):
                    field = "AITC_SOCKET_SENT_AT_MS" if socket_timestamp(r) is not None else "AITC_SYS_TS"
                    best = (at, _frame(frame), r.get("AITC_DECISION_BATCH_ID"), f"{file.name}#L{n}", field)
        if not best:
            return _reply(
                cross_id,
                "file_missing" if not audit else "no_match" if _complete(audit) else "partial",
                "未找到可核验的发送记录。",
                sources=audit,
            )
        at, plan, batch, ref, field = best
        label = "本机写入完成时间" if field == "AITC_SOCKET_SENT_AT_MS" else "日志记录时间"
        return _reply(
            cross_id,
            "sent" if _complete(audit) else "partial",
            f"发送日志 {ref}，{label}为北京时间 {at.isoformat()}，方案 {plan['program']}，各阶段 {plan['greens']} 秒。"
            + SEND_EVIDENCE_NOTE,
            at=at.isoformat(),
            plan=plan,
            time_field=field,
            batch_id=batch,
            sources=audit,
        )


def _membership_decision(road, batch, day, audit):
    """按决策日查完整的同批记录。跨午夜的 FLOW 仍按接收标识独立查找。"""
    package = verified_day(day=day)
    if package:
        day = package["day"]
    paths = [_files(day)["trace"]] if day else []
    for root in ([] if package else archive_dirs()):
        for file in sorted(root.glob("server.log*")):
            # 未轮转的 server.log 可能包含多日，仍须按记录时间过滤。
            if file.name != "server.log":
                if not re.fullmatch(r"server\.log\.\d{4}-\d{2}-\d{2}", file.name):
                    continue
                if day and file.name != f"server.log.{day}":
                    continue
            paths.append(file)
    found = None
    basis = issue = None
    for file in dict.fromkeys(paths):
        for _, row in _road_rows(file, "trace", road, audit, batch=batch):
            if (row.get("event") != "aitc.decision" or row.get("intersection_id") != road
                    or row.get("batch_id") != batch):
                continue
            stamp = _stamp(row.get("input_timestamp"))
            if day and stamp and stamp.date().isoformat() != day:
                issue = "同批决策时间与所查日期不符，请核对日期和批次"
                continue
            if day and not stamp:
                # 旧记录没有时间时，只接受日切文件或有同日文件佐证的分日目录。
                folder = file.parent
                dated = (file.name == f"server.log.{day}" or (
                    folder.name in {f"{int(day[5:7])}.{int(day[8:])}", f"{day[5:7]}.{day[8:]}"}
                    and (folder / f"{day}_flow.txt").is_file()
                ))
                if row.get("input_timestamp") is not None:
                    return None, None, "有效的同批决策时间，原记录时刻无法解析"
                if not dated:
                    issue = "可核实所查日期的同批决策时间或分日归档"
                    continue
            if found is not None and row != found:
                return None, None, "同路口同批存在冲突的决策记录，请补充唯一决策 Trace"
            found = row
            basis = "input_timestamp" if stamp else "archive_day" if day else "batch_id"
        if audit[str(file)]["state"] in ("parse_failed", "read_failed"):
            return None, None, "完整可读的同批决策日志"
    return found, basis, None if found else issue or "该路口和批次的决策 Trace"


def membership(cross_id, batch_id, observation_id, date=None):
    if not isinstance(batch_id, str) or not re.fullmatch(r"[\w-]{1,128}", batch_id):
        raise ValueError("请提供批次 ID")
    if not isinstance(observation_id, str):
        raise ValueError("请提供 FLOW 标识或文件行号")
    locator = RECORD.fullmatch(observation_id)
    if not locator and not FLOW_ID.fullmatch(observation_id):
        raise ValueError("FLOW 标识应为接收标识或 YYYY-MM-DD_flow.txt#L行号")
    day = Date.fromisoformat(date).isoformat() if date else None
    audit = {}
    with step("batch_link", cross_id=cross_id, batch_id=batch_id) as event:
        decision, basis, issue = _membership_decision(cross_id, batch_id, day, audit)
        event["decision_trace_id"] = (decision or {}).get("trace_id")
    raw = None
    files = archives("flow")
    if locator:
        d = Date.fromisoformat(locator[1]).isoformat()
        files = {d: files.get(d) or _files(d)["flow"]}
    if not locator and day in files:
        files = {day: files[day], **files}
    lookup = int(locator[2]) if locator else observation_id
    for f in files.values():
        det = _detectors(cross_id, f.parent)
        for n, r in _flow_rows(f, audit, lookup):
            if (
                n == int(locator[2]) if locator else r.get("AITC_FLOW_ID") == observation_id
            ) and _belongs(r, cross_id, det):
                try:
                    raw = _flow_row(f, n, r)
                except (KeyError, ValueError, TypeError, OSError, OverflowError):
                    audit[str(f)]["state"] = "parse_failed"
                break
            if locator and n >= int(locator[2]):
                break
        if raw:
            break
    dec = decision or {}
    snapshot = dec.get("traffic_snapshot") or dec.get("input_request") or {}
    vector = snapshot.get("traffic_vector")
    windows = dec.get("flow_evidence") or {}
    identifier = (raw or {}).get("observation_id") if locator else observation_id
    status = "unknown"
    matched = []
    checked = {}
    for name, window in windows.items():
        if not isinstance(window, dict) or not isinstance(window.get("ids"), list):
            continue
        if name not in ("primary", "secondary"):
            continue
        if identifier and identifier in window["ids"]:
            matched.append(name)
        checked[name] = {
            k: window.get(k)
            for k in ("window_seconds", "cutoff_ms", "event_window_applied", "unidentified", "accepted")
        }
    complete = all(
        k in checked
        and checked[k]["unidentified"] == 0
        and checked[k]["accepted"] == len(windows[k]["ids"])
        for k in ("primary", "secondary")
    )
    if matched:
        status = "included"
    elif identifier and complete and raw:
        status = "excluded"
    needed = []
    if issue:
        needed.append(issue)
    if not raw:
        needed.append("该条 FLOW 的带行号或接收标识的原始记录")
    if decision and status == "unknown":
        needed.append("可关联该条报文的当批两个流量窗口逐条计入明细")
    known = f"原始过车 {raw['record']}，北京时间 {raw['event_at']}。" if raw else ""
    if basis == "archive_day":
        known += f"按 {day} 归档定位同批，缺少决策时刻。"
    if isinstance(vector, list) and all(type(x) is int for x in vector):
        known += f"当批主窗口汇总 {sum(vector)} 辆。"
    conclusion = {
        "unknown": "是否计入无法确定",
        "included": "已计入当批流量输入",
        "excluded": "完整当批明细证明未计入",
    }[status]
    return _reply(
        cross_id,
        status,
        f"批次 {batch_id}。{known}{conclusion}。" + ("需补：" + "、".join(needed) if needed else ""),
        batch_id=batch_id,
        decision={"trace_id": dec.get("trace_id"), "time_basis": basis},
        raw=raw,
        traffic_vector=vector,
        windows=checked,
        matched_windows=matched,
        needed=needed,
        sources=audit,
    )


def learning(date, cross_id=None, batch_id=None, review_id=None, all_roads=False):
    """HTTP 与 MCP 共享同一范围约束。目录仅由宿主指定，查询不得写入学习状态。"""
    from datahub.learning_evidence import learning_evidence

    if type(all_roads) is not bool or (all_roads and (cross_id or batch_id)):
        return _reply(None, "clarify", "请指定单个路口和批次，或只查询全部路口。")
    if not cross_id and not all_roads:
        return _reply(None, "clarify", "请补充路口编号，或明确查询全部路口。")
    for key, value in (("cross_id", cross_id), ("batch_id", batch_id), ("review_id", review_id)):
        if value is not None and (not isinstance(value, str) or not re.fullmatch(FIELDS[key]["pattern"], value)
                                  or ".." in value):
            raise ValueError("请核对路口、批次或复核任务编号")
    if Date.fromisoformat(date).isoformat() != date:
        raise ValueError("请指定学习来源日 YYYY-MM-DD")
    with step("learning.evidence", cross_id=cross_id, source_date=date) as event:
        modes = {}
        data = learning_evidence(archive_dirs()[0], day=date, road=cross_id, batch_id=batch_id,
                                 review_id=review_id, lookup_modes=modes)
        if modes:
            event["lookup_modes"] = ", ".join(f"{kind}={mode}" for kind, mode in modes.items())
        event.update(result_status=data["status"], run_status=data.get("run_status"),
                     table_updated=data.get("table_updated"), source_count=len(data.get("sources", [])),
                     requires_chronological_rebuild=data.get("requires_chronological_rebuild"))
    data.update(cross_id=cross_id, date=date)
    label = cross_id or "全部路口"
    if batch_id:
        label += " 按配时日期定位批次，同日学习记录仅供对照，不能据此认定该轮使用了当天的经验。"
    return ToolResponse.ok(summary=f"{label} {data.pop('summary')}", data=data).to_dict()


def _local_handlers(service):
    api = ObservationQueries(service)
    return {
        LATEST: api.latest,
        GENERATED: api.generated,
        SENT: api.sent,
        PASSAGES: passages,
        MEMBER: membership,
        LEARNING: learning,
    }
