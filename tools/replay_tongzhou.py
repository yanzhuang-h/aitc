"""日包的通州逐口取证。只统计通过已有批次校验的样本，不导出原始报文。"""
from collections import Counter
from contextlib import contextmanager
import json
import logging

from contracts import unique_keys
from lib.road_groups import TONGZHOU


def _candidate(row):
    # flow_control 是协调阶段的结果，还要经过安全、写仓、逐帧许可。
    if row.get("success") is True and row.get("timing_source") == "fine_turn":
        return "fine_turn"
    if (row.get("success") is True and row.get("timing_source") == "phase_service"
            and row.get("base_timing_source") == "fine_turn"):
        return "fine_turn_then_phase_service"
    if row.get("timing_source") == "withheld":
        return "withheld"
    if row.get("success") is True and isinstance(row.get("timing_source"), str) and row["timing_source"]:
        return "other"
    return "unknown"


def _observe(table, key, value):
    if table.setdefault(key, value) != value:
        table[key] = "conflict"


class _FlowCapture(logging.Handler):
    """仅驻留在一次性复算进程。一批清一次，缺日志时不由许可或秒数反推。"""

    def __init__(self):
        super().__init__()
        self.candidates = {}

    def emit(self, record):
        if record.msg != "flow_control %s":
            return
        try:
            row = json.loads(record.args[0])
            _observe(self.candidates, (row["batch_id"], row["cross_id"]), _candidate(row))
        except (IndexError, KeyError, ValueError, TypeError, RecursionError):
            # 未识别的日志只能留下未知来源，不能使原决策失败。
            return

    def attach(self, item, admission):
        from lib.fine_turn_reference import uses_fine_turn

        with admission.dispatch_scope():
            for road in TONGZHOU.intersection(item["roads"]):
                row = item["roads"][road]
                row["fine_turn_enabled"] = uses_fine_turn(road)
                row["coordinator_source"] = self.candidates.get((item["replay_batch_id"], road), "unknown")
        self.candidates.clear()


@contextmanager
def observe_flow():
    logger = logging.getLogger("FlowControl")
    level = logger.level
    capture = _FlowCapture()
    logger.addHandler(capture)
    logger.setLevel(logging.INFO)
    try:
        yield capture.attach
    finally:
        logger.setLevel(level)
        logger.removeHandler(capture)
        capture.close()


def _flag(value):
    return "yes" if value is True else "no" if value is False else "unknown"


def _state(row):
    state = row.get("status")
    return state if state in ("published", "withheld") else "unknown"


def _send(item):
    bases = {group["basis"] for group in item["actual_send"] or []}
    if "AITC_SOCKET_SENT_AT_MS" in bases:
        return "socket_sent"
    if item["omitted_send_groups"]:
        return "incomplete"
    return "log_only" if "AITC_SYS_TS" in bases else "unknown"


class TongzhouEvidence:
    """按历史批次和路口关联。重复广播只算一次，缺证与冲突分列。"""

    def __init__(self):
        self.rounds = 0
        self.invalid_candidates = 0
        self.conflicts = 0
        self.inconsistent = set()
        self.candidates = {}
        self.roads = {road: dict(
            replay=dict(registered_batches=0, fine_turn_enabled=Counter(), coordinator_source=Counter(),
                        approved_lookup=Counter(), warehouse=Counter(), send_allowed=Counter()),
            historical=dict(fine_turn_enabled=None, coordinator_source=Counter(), warehouse=Counter(), send_allowed=Counter(),
                            send=Counter(), published_matches_send=Counter(), platform_receipt=None,
                            controller_execution=None),
        ) for road in sorted(TONGZHOU)}

    def replay(self, roads):
        self.rounds += 1
        for road in TONGZHOU.intersection(roads):
            row = roads[road]
            out = self.roads[road]["replay"]
            out["registered_batches"] += 1
            out["fine_turn_enabled"][_flag(row.get("fine_turn_enabled"))] += 1
            out["coordinator_source"][row.get("coordinator_source", "unknown")] += 1
            out["approved_lookup"][(row.get("approved_lookup") or {}).get("status", "unknown")] += 1
            out["warehouse"][_state(row)] += 1
            out["send_allowed"][_flag(row.get("send_allowed"))] += 1
        return TONGZHOU.difference(roads)

    def historical_flow(self, line, boot, selected):
        try:
            row = json.loads(line[line.index(b"{"):], object_pairs_hook=unique_keys)
            batch, road = row["batch_id"], row["cross_id"]
            if batch in selected and road in TONGZHOU:
                if selected[batch] != boot:
                    raise ValueError
                _observe(self.candidates, (batch, road), _candidate(row))
        except (KeyError, ValueError, TypeError, RecursionError):
            self.invalid_candidates += 1

    def historical_decision(self, row):
        # 旧记录可能省略目标字段。显式的空目标、异口帧不能作为入仓证明。
        road = str(row["intersection_id"])
        if road not in TONGZHOU:
            return
        target = row.get("publication_target", "result_warehouse")
        frame = row.get("formatted_plan")
        if ((row.get("status") == "published" and target != "result_warehouse")
                or (row.get("status") == "withheld" and row.get("publication_target") is not None)
                or (isinstance(frame, dict) and str(frame.get("id", road)) != road)):
            self.inconsistent.add((row["batch_id"], road))

    def joined(self, item):
        road = item["intersection_id"]
        if road not in self.roads:
            return
        key = (item["batch_id"], road)
        out = self.roads[road]["historical"]
        row = item["historical"] or {}
        state = "conflict" if item["conflicting_decisions"] or key in self.inconsistent else _state(row)
        source = self.candidates.pop(key, "unknown")
        permitted = match = "conflict" if state == "conflict" else "unknown"
        if state == "published":
            permitted = _flag(row.get("send_allowed"))
            match = _flag(item["historical_plan_matches_send"])
        elif state == "withheld":
            permitted = "conflict" if row.get("send_allowed") is True else _flag(row.get("send_allowed"))
        out["coordinator_source"][source] += 1
        out["warehouse"][state] += 1
        out["send_allowed"][permitted] += 1
        out["send"][_send(item)] += 1
        out["published_matches_send"][match] += 1
        if "conflict" in (source, state, permitted):
            self.conflicts += 1

    def gaps(self):
        gaps = []
        if self.invalid_candidates:
            gaps.append("存在无法解析或跨启动段的历史 flow_control 候选记录")
        if self.conflicts:
            gaps.append(f"通州 {self.conflicts} 条逐口历史批次存在来源、入仓或许可冲突")
        return gaps

    def summary(self, info):
        if self.rounds != sum(s["rounds"] for s in info["segments"]):
            raise ValueError("通州取证与有效段批次数不一致")
        for data in self.roads.values():
            if not self.rounds:
                data["replay"]["registered_batches"] = None
            if self.rounds != sum(data["historical"]["send"].values()):
                raise ValueError("通州取证与历史配对行数不一致")
        return dict(day=info["day"], start=info["start"], end=info["end"], package_status=info["status"],
                    gap_count=len(info["gaps"]), invalid_candidate_lines=self.invalid_candidates,
                    conflicting_road_batches=self.conflicts, replayed_batches=self.rounds,
                    historical_registration_verified=False,
                    scope="仅成功复算段，同批历史覆盖全部清单口。缺记录及空统计不证明现场未登记或未发。",
                    roads=self.roads)
