"""日包中的运行证据。保留输入字节和同秒顺序，绝不启动采集或从当前版本补证。"""
from collections import Counter, defaultdict
from datetime import date, datetime, time
from hashlib import blake2b, sha256
import json
import math
from os import urandom
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from infra.send_evidence import sent_timestamp
from tools.daily_sources import _checked, _plain, _runs, _stamp


ZONE = ZoneInfo("Asia/Shanghai")
INPUTS = ("flow", "extend", "send", "shadow", "queue", "stage", "online", "radar",
          "boyan", "overflowWarning", "heartbeat", "flow_pre", "queue_pre")
COORDINATION = ("input", "snapshot", "corridor", "region", "scope", "region_link", "link_evidence",
                "arbitration", "execution_evidence", "replay_starts", "feedback", "permits")
PREFIX = re.compile(rb"^(\d{4}-\d\d-\d\d) \d\d:\d\d:\d\d(?:[,.]\d+)?")
CONFIG = re.compile(rb"aitc\.config_batch batch_id=(\S+) config_snapshot_id=([a-f0-9]{64}) experience_id=([a-f0-9]{64})(?:\s|$)")
PRIVATE = re.compile(rb'(?i)"(?:ycsb_cthphm|plate(?:number|no)?|license_plate|car_plate|id_card|phone|authorization|password|api_key|access_token)"\s*:\s*(?!\s*(?:null|""|"unknown")\s*[,}])')


def context_id(line):
    fields = re.findall(rb"(?:^|\s)context_id=(\S*)", line)
    if not fields:
        return "legacy"
    if len(fields) != 1 or not re.fullmatch(rb"disabled|[a-f0-9]{64}", fields[0]):
        return "unknown"
    return fields[0].decode("ascii")


def decision_materials(root, identity):
    """只打开本批内容指纹指定的普通文件，既不接受文件名也不解释绝对路径。"""
    if not re.fullmatch("[a-f0-9]{64}", identity):
        raise ValueError("无效决策材料标识")
    path = root / "decision_materials" / (identity + ".json")
    if _stamp(path)[2] > 32 * 1024 * 1024:
        raise ValueError("单份决策材料超限")
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != identity:
        raise ValueError("决策材料散列不匹配")
    value = json.loads(raw)
    if (not isinstance(value, dict) or set(value) != {"approved", "learning_layout"}
            or not isinstance(value["learning_layout"], dict)):
        raise ValueError("决策材料结构异常")
    return value


def _clock(value):
    if isinstance(value, str) and not value.isdecimal():
        stamp = datetime.fromisoformat(value)
        return (stamp if stamp.tzinfo else stamp.replace(tzinfo=ZONE)).timestamp()
    if isinstance(value, bool):
        raise ValueError
    stamp = float(value)
    return stamp / 1000 if stamp >= 100_000_000_000 else stamp


def _iso(stamp):
    return datetime.fromtimestamp(stamp, ZONE).isoformat(timespec="milliseconds")


def _holes(slots, start):
    """只报告未观测的十分钟区间，非空窗口不等于设备全量供数。"""
    ranges = []
    for i in range(144):
        if i not in slots:
            if ranges and ranges[-1][1] == i:
                ranges[-1][1] += 1
            else:
                ranges.append([i, i + 1])
    return [[_iso(start + a * 600), _iso(start + b * 600)] for a, b in ranges]


def _inspect(raw):
    if PRIVATE.search(raw):
        raise ValueError("日志含未经授权的敏感字段，禁止交付，须先在受控环境审查副本")


def _server_matches(path, day):
    """先找目标日首条，避免仅含翌日数据的活动文件生成空分段。"""
    with path.open("rb") as stream:
        return any(line.startswith(day.encode() + b" ") for line in stream)


def travel_confident(value):
    # 旧日志兼容数字字符串，JSON true 不能换算成置信度 1。
    if isinstance(value, bool):
        return False
    score = float(value)
    return math.isfinite(score) and score >= 0.8


def _travel_key(payload, day, identifiers, salt):
    # 同一天同一车辆按首次出现顺序编号。仅在内存保存临时摘要，不导出原值或跨日可关联的摘要。
    plate = payload.get("ycsb_cthphm")
    if not isinstance(plate, str) or len(plate.strip()) < 7 or plate.strip().upper() == "UNKNOWN":
        return
    try:
        if not travel_confident(payload.get("ycsb_cpzxd")):
            return
    except (TypeError, ValueError, OverflowError):
        return
    key = blake2b(plate.encode(), key=salt, digest_size=16).digest()
    payload["AITC_TRAVEL_ID"] = f"{day}/{identifiers.setdefault(key, len(identifiers) + 1)}"


def collect(shared: Path, day: str, add, gap) -> dict:
    start = int(datetime.combine(date.fromisoformat(day), time(), ZONE).timestamp())
    end = start + 86400
    logs = _checked(shared / "logs_data")
    runs = [r for r in _runs(shared, start * 10**9, end * 10**9, gap) if r["started_ns"] < end * 10**9]
    identifiers, salt = {}, urandom(16)
    files, events, batches, slots = {}, Counter(), defaultdict(set), defaultdict(set)

    contexts = set()

    def enabled(name, default=False):
        return any(str(r["flags"].get(name, default)).lower() not in {"false", "off", "0", "no", ""}
                   for r in runs)

    def stream(path, relative, kind):
        before = _stamp(path)
        info = files[relative] = dict(kind=kind, records=0, invalid_lines=0, invalid_examples=[],
                                      source_lines=0, outside_day=0, backwards=0, time_basis=Counter())
        if kind == "flow":
            info["travel_id_format"] = "day-ordinal-v1"
        previous = previous_road = previous_batch = None
        latest_by_road = {}
        selected = False
        channel = kind if kind in ("tcp", "http") else None

        def observe(stamp, basis, series, row):
            nonlocal previous, previous_road, previous_batch
            info["time_basis"][basis] += 1
            # EXTEND 混写多个路口。旁路在计算前取时、计算后才加锁写盘，
            # 同批不同路口的完成顺序未必等于观测顺序。仍按原始行序归档。
            road = batch_id = None
            if kind == "extend":
                road = row.get("CrossId", row.get("interId"))
            elif kind == "shadow":
                road, batch_id = row.get("road_id"), row.get("batch_id")
            if road is not None:
                road = str(road) if str(road).isdigit() else None
            if previous is not None and stamp < previous:
                info["backwards"] += 1
                if (road and previous_road and road != previous_road
                        and (kind == "extend" or (_plain(batch_id) and batch_id == previous_batch))):
                    info["interleaved"] = info.get("interleaved", 0) + 1
            if road:
                if stamp < latest_by_road.get(road, stamp):
                    info["road_clock_backwards"] = info.get("road_clock_backwards", 0) + 1
                latest_by_road[road] = stamp
            previous, previous_road, previous_batch = stamp, road, batch_id
            if not info["records"]:
                info["first"] = _iso(stamp)
            info["records"] += 1
            slots[series].add(int((stamp - start) // 600))

        def transform(line):
            nonlocal selected
            info["source_lines"] += 1
            series = kind
            row = None
            match = PREFIX.match(line) if kind == "server" else None
            if kind == "server" and not match:
                if not selected:
                    return b""
                _inspect(line)
                return line
            try:
                if kind == "server":
                    selected = match[1].decode() == day
                    if not selected:
                        info["outside_day"] += 1
                        return b""
                    if b"HTTP " in line and ("HTTP 访问".encode() in line or b"HTTP/1." in line):
                        info["excluded_requests"] = info.get("excluded_requests", 0) + 1
                        selected = False
                        return b""
                    stamp, basis = _clock(match[0].decode()), "server_time"
                    if b"aitc.config_batch batch_id=" in line:
                        binding = CONFIG.search(line)
                        if binding is None:
                            raise ValueError
                        batches["config"].add(binding[1].decode())
                        contexts.add(context_id(line))
                        events["aitc.config_batch"] += 1
                    elif (b'"aitc.decision' in line or b'"aitc.green_wave_shadow"' in line
                          or b'"aitc.strategy_shadow"' in line or b"flow_control " in line
                          or b"flow_control_final " in line):
                        row = json.loads(line[line.index(b"{"):])
                        series = row.get("event") or ("flow_control_final" if b"flow_control_final " in line else "flow_control")
                        if not _plain(row.get("batch_id")):
                            raise ValueError
                        batches[series].add(row["batch_id"])
                        events[series] += 1
                        if series == "aitc.decision":
                            events["withheld"] += int(row.get("status") == "withheld")
                else:
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        raise ValueError
                    if channel and (row.get("source") != channel or not isinstance(row.get("payload"), dict)):
                        raise ValueError
                    if kind == "send":
                        basis = "AITC_SOCKET_SENT_AT_MS" if "AITC_SOCKET_SENT_AT_MS" in row else "AITC_SYS_TS"
                        stamp = _clock(sent_timestamp(row))
                    else:
                        basis = ("observed_at" if kind == "shadow" else
                                 "received_at" if "received_at" in row else "AITC_SYS_TS")
                        stamp = _clock(row[basis])
                    if not channel and not start <= stamp < end:
                        info["outside_day"] += 1
                        return b""
                    if kind in ("shadow", "send"):
                        batch = row.get("batch_id" if kind == "shadow" else "AITC_DECISION_BATCH_ID")
                        if _plain(batch):
                            batches[kind].add(batch)
                        else:
                            info["missing_batch"] = info.get("missing_batch", 0) + 1
                if not line.endswith(b"\n"):
                    raise ValueError
                observe(stamp, basis, series, row)
            except (ValueError, TypeError, AttributeError, OverflowError, KeyError, OSError, RecursionError):
                info["invalid_lines"] += 1
                if len(info["invalid_examples"]) < 20:
                    info["invalid_examples"].append(info["source_lines"])
                return b""
            if kind == "flow" or channel:
                # 道路、原始双时钟和 AITC_FLOW_ID 保持不变。仅交付副本清空车牌。
                payload = row["payload"] if channel else row
                # 不信任上游同名字段。只有 FLOW 文件生成日内行程编号，镜像只清空车牌。
                changed = "AITC_TRAVEL_ID" in payload
                payload.pop("AITC_TRAVEL_ID", None)
                if payload.get("ycsb_cthphm") not in (None, ""):
                    if kind == "flow":
                        _travel_key(payload, day, identifiers, salt)
                    changed = True
                    payload["ycsb_cthphm"] = ""
                    info["plates_removed"] = info.get("plates_removed", 0) + 1
                if changed:
                    line = json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
            _inspect(line)
            return line

        add(path, relative, transform=transform)
        if before != _stamp(path):
            raise ValueError(f"{relative} 导出期间发生变化")
        if previous is not None:
            info["last"] = _iso(previous)
        if (info["invalid_lines"] or info.get("missing_batch") or not info["records"]
                or (info["outside_day"] and kind != "server")):
            gap(f"{relative} 空文件、坏行、缺批次或日期不符")
        if info["backwards"] > info.get("interleaved", 0) or info.get("road_clock_backwards"):
            gap(f"{relative} 接收或记录时钟逆序，保留原顺序")

    for run in runs:
        boot = run["boot_id"]
        folder = shared / "server_logs" / boot
        count = 0
        for name in (f"server.log.{day}", "server.log"):
            path = _checked(folder / name)
            if not path.is_file() or not _server_matches(path, day):
                continue
            part = "" if count == 0 else "part2/"
            stream(path, f"server_logs/{boot}/{part}server.log.{day}", "server")
            count += 1
        if not count:
            gap(f"{boot} 缺当日 server.log 分段")
    if not runs:
        gap("缺当日启动段")
    for identity in sorted(contexts - {"legacy", "disabled"}):
        name = "decision_materials/" + identity + ".json"
        try:
            decision_materials(shared, identity)
        except (ValueError, OSError, RecursionError):
            gap("批次决策材料缺失或异常 " + identity)
            continue
        add(shared / name, name)
    known = batches["aitc.decision_batch"]
    if not known or known != batches["aitc.decision"] or known != batches["config"]:
        gap("批次输入、配置绑定和决策批号不齐")
    if known - batches["flow_control"]:
        gap("缺少同批 flow_control")
    if enabled("AITC_GREEN_WAVE_SHADOW_ENABLED") and known - batches["aitc.green_wave_shadow"]:
        gap("缺少已启用的绿波旁路记录")

    required = {"flow", "extend", "aitc.decision_batch"}
    if enabled("AITC_FLOW_ALLOCATOR_SHADOW_ENABLED", True):
        required.add("shadow")
    for kind in INPUTS:
        name = f"flow_time_allocator_{day}.jsonl" if kind == "shadow" else f"{day}_{kind}.txt"
        sources = [p for p in (logs / kind / name, logs / name) if _checked(p).is_file()]
        if not sources:
            state = "missing" if kind in required else "not_observed"
            if kind == "send":
                state = "withheld_only" if events["aitc.decision"] and events["withheld"] == events["aitc.decision"] else "unknown"
                if state == "unknown":
                    gap("无 SEND，尚不能区分未发送与断档")
            if kind == "shadow" and kind not in required:
                state = "disabled" if runs else "unknown"
            files[name] = dict(kind=kind, state=state)
        for index, path in enumerate(sources):
            if index:
                gap(f"{name} 存在不同来源，需核对重复区段")
            stream(path, name if not index else f"segments/flat/{name}", kind)
    for kind in ("shadow", "send"):
        if batches[kind] - known:
            gap(f"{kind} 缺同批决策，需核实跨日上下文")
    missing_windows = {kind: _holes(slots[kind], start) for kind in sorted(required)}
    for kind, holes in missing_windows.items():
        if holes:
            gap(f"{kind} 存在未观测的十分钟窗口")

    def document(path, relative, kind, batch=None):
        before = _stamp(path)
        info = files[relative] = dict(kind=kind, mtime_ns=before[3], records=0)
        if before[2] > 32 * 1024 * 1024:
            # 预测是完整 JSON 对象，不能按 JSONL 逐行拆。超限显式报缺，原件不变。
            info["state"] = "oversize_document"
            gap(f"{relative} 单份 JSON 超出 32 MiB 检查上限，未交付")
            return
        raw = path.read_bytes()
        _inspect(raw)
        try:
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError
            if batch and value.get("batch_id", batch) != batch:
                raise ValueError
            if kind == "prediction":
                windows = set()
                for key in value:
                    dt = datetime.strptime(key, "%Y-%m-%d-%H:%M")
                    if dt.date().isoformat() != day or dt.minute % 10:
                        raise ValueError
                    windows.add(dt.hour * 6 + dt.minute // 10)
                info.update(records=len(value), empty_windows=sum(v == [] for v in value.values()),
                            missing_windows=_holes(windows, start))
                if info["missing_windows"]:
                    gap(f"{relative} 缺预测时段")
            else:
                info["records"] = 1
        except (ValueError, TypeError, RecursionError):
            info["state"] = "damaged"
            gap(f"{relative} JSON 或日期、批次异常")
            return
        add(path, relative)
        if before != _stamp(path):
            raise ValueError(f"{relative} 导出期间发生变化")

    for category in ("flow", "queue"):
        relative = f"{category}_predictions/{category}_predictions_{day}.json"
        path = _checked(logs / relative)
        if path.is_file():
            document(path, relative, "prediction")
        elif enabled("AITC_ENABLE_PREDICTION_SCHEDULER"):
            files[relative] = {"state": "missing"}
            gap(f"{relative} 已启用却缺文件")
        else:
            files[relative] = {"state": "not_observed"}

    snapshots = _checked(logs / "control_snapshots")
    controls = sorted(snapshots.glob(f"control_{day.replace('-', '')}_*.json"))
    if enabled("AITC_CONTROL_SNAPSHOT_ENABLED") and len(controls) < len(known):
        gap("已启用控制快照但数量少于决策批次")
    for path in controls:
        if re.fullmatch(r"control_\d{8}_\d{6}_\d{6}\.json", path.name):
            document(path, f"control_snapshots/{path.name}", "control")

    # 仅接收授权目录下与决策同批的证据；不扫描采集服务、探针或日期相近的镜像。
    for role in ("capture", "coordination"):
        names = ("tcp.jsonl", "http.jsonl") if role == "capture" else tuple(f"{k}.json" for k in COORDINATION)
        seen = set()
        for base in (shared, logs):
            folder = _checked(base / role)
            for group in sorted(folder.iterdir()) if folder.is_dir() else ():
                if group.name not in known or not _checked(group).is_dir():
                    continue
                if group.name in seen:
                    gap(f"{role}/{group.name} 出现重叠来源，无法合并")
                    continue
                seen.add(group.name)
                for name in names:
                    path = _checked(group / name)
                    relative = f"{role}/{group.name}/{name}"
                    if not path.is_file():
                        if role == "capture":
                            gap(f"{relative} 缺少同批镜像通道")
                    elif role == "capture":
                        stream(path, relative, path.stem)
                    else:
                        document(path, relative, "coordination", group.name)
        events[f"{role}_directories"] = len(seen)
    return dict(files=files, events=dict(events), batches=len(known), missing_windows=missing_windows,
                coverage="十分钟区间及批次交叉核验，不能证明全部设备连续上报或执行")
