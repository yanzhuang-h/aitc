"""从已通过 daily_package.verify 的日包按真实批次分段，不加载宿主配置。"""
from bisect import bisect_right
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
import sqlite3
from tempfile import NamedTemporaryFile

from contracts import unique_keys
from infra.logging import plan_fingerprint
from infra.send_evidence import sent_timestamp, socket_timestamp

from tools.daily_logs import CONFIG, PREFIX, _clock, context_id
from tools.daily_sources import _plain, _stamp


# 常规日志固定按 event、schema_version、trace_id（如有）、batch_id 输出。
# 每个路口可能附带很大的输入快照，只读头部。旧字段顺序回退到逐条 JSON 读取。
_HEADER = re.compile(rb'\{\s*"event"\s*:\s*"aitc\.(decision(?:_batch)?)"\s*,\s*'
                     rb'(?:"schema_version"\s*:\s*\d+\s*,\s*)?(?:"trace_id"\s*:\s*"[\w.-]+"\s*,\s*)?'
                     rb'"batch_id"\s*:\s*"([\w.-]+)"')
_KEYS = ("boot_id", "config_id", "experience_id", "commit")
_MAX_LINE = 16 * 1024 * 1024


@dataclass(slots=True)
class _Batch:
    boot: str
    first: float
    at: float | None = None
    refs: tuple | None = None
    inputs: int = 0
    decided: bool = False
    conflict: bool = False


def _record(line):
    if b'"aitc.decision' not in line:
        if b"aitc.config_batch batch_id=" not in line:
            return None
        binding = CONFIG.search(line)
        if not binding:
            raise ValueError
        batch, config, experience = (value.decode("ascii") for value in binding.groups())
        return batch, "config", (config, experience, context_id(line))
    offset = line.index(b"{")
    match = _HEADER.match(line, offset)
    if match:
        return match[2].decode("ascii"), match[1].decode("ascii"), None
    row = json.loads(line[offset:], object_pairs_hook=unique_keys)
    if isinstance(row, dict) and row.get("event") in ("aitc.decision", "aitc.decision_batch"):
        return row["batch_id"], row["event"][5:], None


def _lines(path):
    before = _stamp(path)
    with path.open("rb") as stream:
        while line := stream.readline(_MAX_LINE):
            if len(line) == _MAX_LINE and not line.endswith(b"\n"):
                while line and not line.endswith(b"\n"):
                    line = stream.readline(_MAX_LINE)
                yield None
            else:
                yield line
    if before != _stamp(path):
        raise ValueError("扫描期间日志发生变化")


def _scan(path, boot, day, batches, selected):
    invalid = 0
    for line in _lines(path):
        try:
            if line is None:
                raise ValueError
            record = _record(line)
            if not record:
                continue
            identity, kind, refs = record
            if selected is not None and selected != identity:
                continue
            prefix = PREFIX.match(line)
            if not _plain(identity) or not prefix or prefix[1].decode() != day:
                raise ValueError
            batch = batches.get(identity)
            if batch is None:
                batch = batches[identity] = _Batch(boot, _clock(prefix[0].decode()))
            if batch.boot != boot:
                batch.conflict = True
            if kind == "config":
                if batch.at is not None:
                    batch.conflict = True
                else:
                    batch.at, batch.refs = _clock(prefix[0].decode()), refs
            elif kind == "decision_batch":
                batch.inputs += 1
            else:
                batch.decided = True
        except (ValueError, TypeError, KeyError, RecursionError):
            invalid += 1
    return invalid


def select_batches(root: Path, manifest: dict, start: float, end: float,
                   batch_id: str | None = None, *, activations=None) -> tuple[list[dict], list[str]]:
    """按锁内聚合前的配置绑定时刻筛选 [start, end)，同刻按原日志顺序。"""
    root = Path(root).absolute()
    day, files, points = manifest["day"], manifest["files"], manifest["timeline"]
    midnight = _clock(day + "T00:00:00")
    if not midnight <= start < end <= midnight + 86400:
        raise ValueError("批次筛选范围须在日包当日内")
    if batch_id is not None and not _plain(batch_id):
        raise ValueError("批次 ID 异常")
    times = [point["at_ns"] for point in points]
    batches, logs, gaps = {}, {}, []
    for boot in manifest["boot_ids"]:
        if not _plain(boot):
            raise ValueError("启动段 ID 异常")
        paths = logs[boot] = []
        for part in ("", "part2/"):
            name = f"server_logs/{boot}/{part}server.log.{day}"
            if name not in files:
                continue
            paths.append(name)
            if count := _scan(root / name, boot, day, batches, None if activations is not None else batch_id):
                gaps.append(f"{name} 有 {count} 条批次记录超限、损坏或日期不符")
        if not paths:
            gaps.append(f"{boot} 缺少当日运行日志")

    groups = []
    last = previous_point = None
    for identity, batch in batches.items():
        stamp = batch.at if batch.at is not None else batch.first
        issue = None
        index = bisect_right(times, round(stamp * 1_000_000) * 1000) - 1
        point = points[index] if index >= 0 else {}
        key = tuple(point.get(k) for k in _KEYS)
        boot, config, experience, commit = key
        context = batch.refs[2] if batch.refs else "unknown"
        if batch.conflict or batch.inputs > 1:
            issue = "批次重复或跨启动段冲突"
        elif not batch.refs or not batch.decided or not batch.inputs:
            issue = "缺少同批配置绑定、输入或决策"
        elif (boot != batch.boot or batch.refs[:2] != (config, experience) or not commit
              or f"config_versions/{config}/manifest.json" not in files
              or f"experience_history/{experience}/manifest.json" not in files):
            issue = "启动段、配置或经验与生效时间线不符或引用缺失"
        elif context not in ("legacy", "disabled") and (
                context == "unknown" or f"decision_materials/{context}.json" not in files):
            issue = "核准底数或布局版本缺失，禁止借用当前配置"
        # --batch 或时间筛选只限制要复算的批次。预热仍需看到同启动段更早的首轮生效证据。
        # Core 在发布生效后写 config_batch，决策缺失不等于当时没有刷新映射。
        if (activations is not None and not batch.conflict and batch.at is not None
                and boot == batch.boot and batch.refs and config and batch.refs[0] == config
                and f"config_versions/{config}/manifest.json" in files):
            activations[index] = min(stamp, activations.get(index, stamp))
        if not start <= stamp < end or (batch_id is not None and batch_id != identity):
            continue
        if not issue and groups and stamp < groups[-1]["decision_times"][-1]:
            issue = "批次起点逆序，无法按原顺序回放"
        if issue:
            gaps.append(f"{identity} {issue}")
            last = None
            continue
        # 同一摘要 A → B → A，中间即使没有一轮决策也不能延续上一段的缓存。
        if previous_point is not None and index != previous_point:
            last = None
        previous_point = index
        if (key, context) != last:
            groups.append(dict(zip(_KEYS, key), decision_times=[], batch_ids=[],
                               context_id=context, server_files=logs[boot]))
            last = key, context
        groups[-1]["decision_times"].append(stamp)
        groups[-1]["batch_ids"].append(identity)
    if not groups and not gaps:
        gaps.append("所选时段或批号未找到历史批次")
    return groups, gaps


def _label(value):
    # 不回显例外文本中的现场路径、请求或未识别的结构。
    if isinstance(value, str) and re.fullmatch(r"[\w. :+-]{1,128}", value):
        return value


def _digest(value):
    return value if isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value) else None


def _summary(row):
    def fingerprint(key):
        return plan_fingerprint(row[key]) if row.get(key) is not None else None

    formatted = row.get("formatted_plan")
    reasons = row.get("fallback_reason")
    dispatch = row.get("flow_dispatch")
    if not isinstance(reasons, list) or any(_label(reason) is None for reason in reasons):
        reasons = None
    return dict(
        candidate_sha256=fingerprint("candidate_legacy"), candidate_signal_sha256=fingerprint("candidate_signal_plan"),
        final_sha256=fingerprint("final_legacy"), final_signal_sha256=fingerprint("final_signal_plan"),
        status=_label(row.get("status")), publication_target=_label(row.get("publication_target")),
        plan_sha256=plan_fingerprint(formatted) if isinstance(formatted, dict) else _digest(row.get("plan_sha256")),
        fallback_reason=reasons,
        dispatch_mode=_label(dispatch.get("mode")) if isinstance(dispatch, dict) else None,
        dispatch_reason=_label(dispatch.get("reason")) if isinstance(dispatch, dict) else None,
        send_allowed=row.get("send_allowed") if type(row.get("send_allowed")) is bool else None,
        send_reason=_label(row.get("send_reason")),
        send_plan_sha256=_digest(row.get("send_plan_sha256")),
    )


def _targets(db, groups, output, tongzhou=None):
    logs, selected = {}, {}
    for index, group in enumerate(groups, 1):
        if not group:
            continue
        path = output / f"{index:04d}/replay/batch_evidence.jsonl"
        if not path.exists():
            continue
        if path.resolve() != path:
            raise ValueError("复算输出路径包含链接")
        boot = group["boot_id"]
        expected = dict(zip(group["batch_ids"], group["decision_times"], strict=True))
        for name in group["server_files"]:
            logs[name] = boot
        with path.open("rb") as stream:
            for line in stream:
                row = json.loads(line)
                batch = row["historical_batch_id"]
                if (not _plain(batch) or batch not in expected or row["decision_time"] != expected[batch]
                        or batch in selected):
                    raise ValueError("复算批次与历史分段不一致")
                selected[batch] = boot
                if tongzhou:
                    # 保留同批历史存在、复算未登记的口。仅供逐口取证，不进入原历史对照。
                    missing = tongzhou.replay(row["roads"])
                    db.executemany("INSERT INTO pairs(batch,road,stamp,conflict) VALUES(?,?,?,0)",
                                   ((batch, road, row["decision_time"]) for road in missing))
                for road, trace in row["roads"].items():
                    if not _plain(road):
                        raise ValueError("复算路口标识异常")
                    db.execute("INSERT INTO pairs VALUES(?,?,?,?,NULL,0)",
                               (batch, road, row["decision_time"], json.dumps(_summary(trace))))
    return logs, selected


def _index_history(db, root, logs, selected, send_path, stats, observe_plan, tongzhou=None):
    # 每个启动段只扫一次。仅把复算所选批次、路口的摘要写入临时索引。
    for name, boot in list(logs.items()) + ([(send_path, None)] if send_path else []):
        path = root / name
        if not path.is_relative_to(root):
            raise ValueError("证据路径越界")
        for line in _lines(path):
            try:
                if line is None:
                    raise ValueError
                if boot is not None:
                    if (tongzhou and b"flow_control {" in line
                            and line.partition(b"{")[0].endswith(b"flow_control ")):
                        tongzhou.historical_flow(line, boot, selected)
                        continue
                    if b'"aitc.decision"' not in line:
                        continue
                    record = _record(line)
                    if not record or record[1] != "decision" or record[0] not in selected:
                        continue
                    row = json.loads(line[line.index(b"{"):], object_pairs_hook=unique_keys)
                    batch = row["batch_id"]
                    if (row["event"] != "aitc.decision" or batch != record[0]
                            or selected.get(batch) != boot):
                        raise ValueError
                    if tongzhou:
                        tongzhou.historical_decision(row)
                    summary = json.dumps(_summary(row))
                    hit = db.execute("""UPDATE pairs SET conflict=conflict OR (history IS NOT NULL AND history != ?),
                                     history=? WHERE batch=? AND road=?""",
                                     (summary, summary, batch, str(row["intersection_id"])))
                    plan = row.get("formatted_plan")
                else:
                    row = json.loads(line, object_pairs_hook=unique_keys)
                    batch = row["AITC_DECISION_BATCH_ID"]
                    if batch not in selected:
                        continue
                    plan = row["additional"]["tlLogic"]
                    road = str(plan["id"])
                    stamp = _clock(sent_timestamp(row))
                    if not math.isfinite(stamp):
                        raise ValueError
                    basis = "AITC_SOCKET_SENT_AT_MS" if socket_timestamp(row) is not None else "AITC_SYS_TS"
                    hit = db.execute("""INSERT INTO sends SELECT ?,?,?,?,?
                                     WHERE EXISTS(SELECT 1 FROM pairs WHERE batch=? AND road=?)""",
                                     (batch, road, plan_fingerprint(plan), stamp, basis, batch, road))
            except (KeyError, ValueError, TypeError, AttributeError, RecursionError, OverflowError):
                stats["invalid_lines"] += 1
                continue
            if observe_plan and hit.rowcount and isinstance(plan, dict):
                observe_plan(batch, plan, boot is None)


def _report(db, target, stats, tongzhou=None):
    for batch, road, stamp, replay, history, conflict in db.execute("SELECT * FROM pairs ORDER BY rowid"):
        replay = json.loads(replay) if replay is not None else None
        historical = json.loads(history) if history and not conflict else None
        # 多连接广播和同批重发均保留记录数。日志时间不可冒充 socket 成功时刻。
        sends = []
        omitted = 0
        send_mismatch = False
        historical_plan = (historical or {}).get("plan_sha256")
        published_matches_send = True
        for digest, basis, count, first, last in db.execute(
            """SELECT digest,basis,count(*),min(stamp),max(stamp) FROM sends
               WHERE batch=? AND road=? GROUP BY digest,basis ORDER BY min(stamp),digest,basis""", (batch, road)
        ):
            if replay is not None:
                stats["send_records"] += count
                send_mismatch |= digest != replay["send_plan_sha256"]
            published_matches_send &= digest == historical_plan
            if len(sends) < 16:
                sends.append(dict(plan_sha256=digest, basis=basis, records=count, first=first, last=last))
            else:
                omitted += 1
        differences, unknown = [], []
        item = dict(batch_id=batch, intersection_id=road, decision_time=stamp, historical=historical,
                    replay=replay, actual_send=sends or None, conflicting_decisions=bool(conflict),
                    historical_plan_matches_send=published_matches_send if sends and historical_plan else None,
                    differences=differences, unknown=unknown, omitted_send_groups=omitted)
        if tongzhou:
            tongzhou.joined(item)
        if replay is None:
            continue
        stats["rows"] += 1
        stats["conflicting_decisions" if conflict else "compared" if historical else "missing_decisions"] += 1
        for key, value in replay.items():
            prior = (historical or {}).get(key)
            if value is None or prior is None:
                unknown.append(key)
            elif value != prior:
                differences.append(key)
        if not sends:
            unknown.append("actual_send")
        elif replay["send_allowed"] is False:
            differences.append("send_observed_despite_replay_block")
        elif replay["send_plan_sha256"] is None:
            unknown.append("actual_send_plan")
        elif send_mismatch:
            differences.append("actual_send_plan")
        if differences:
            stats["changed"] += 1
            stats["differences"].update(differences)
        target.write(json.dumps(item, ensure_ascii=False, allow_nan=False) + "\n")


def compare_history(root: Path, groups: list[dict], output: Path, send_path: str | None,
                    *, observe_plan=None, tongzhou=None) -> dict:
    """只接收已验日包及其分段。历史发送与虚拟时钟下的准入判断分别报告。"""
    root, output = Path(root).absolute(), Path(output).absolute()
    stats = dict(file="history.jsonl", rows=0, compared=0, changed=0, missing_decisions=0,
                 conflicting_decisions=0, send_records=0, invalid_lines=0, differences=Counter())
    with NamedTemporaryFile(dir=output, suffix=".sqlite") as temp, closing(sqlite3.connect(temp.name)) as db:
        db.executescript("""
            PRAGMA journal_mode=OFF;
            CREATE TABLE pairs(batch, road, stamp, replay, history, conflict, PRIMARY KEY(batch,road));
            CREATE TABLE sends(batch, road, digest, stamp, basis);
            CREATE INDEX by_pair ON sends(batch,road);
        """)
        logs, selected = _targets(db, groups, output, tongzhou)
        if selected:
            _index_history(db, root, logs, selected, send_path, stats, observe_plan, tongzhou)
        with (output / stats["file"]).open("x", encoding="utf-8") as target:
            _report(db, target, stats, tongzhou)
    return stats
