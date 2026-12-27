"""按日回放的终端视图。只投影已匹配的证据，不查询运行仓或修改评分。"""
from datetime import datetime
import json
import re
from zoneinfo import ZoneInfo

from infra.logging import plan_fingerprint


def _at(stamp):
    try:
        return datetime.fromtimestamp(stamp, ZoneInfo("Asia/Shanghai")).isoformat(
            sep=" ", timespec="milliseconds")[:-6]
    except (OverflowError, ValueError, OSError):
        return "时间未知"


def _code(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value) else "未知"


def _timing(program, seconds):
    if (not re.fullmatch(r"[0-9]{1,16}", str(program)) or not isinstance(seconds, list)
            or not 1 <= len(seconds) <= 16
            or not all(type(v) in (int, float) and 0 <= v < 2**53 for v in seconds)):
        return "未知"
    return f"方案{program} [{' / '.join(map(str, seconds))}]秒"


def _formatted(plan, road):
    if not isinstance(plan, dict) or str(plan.get("id")) != road:
        return "未知"
    phases = plan.get("phase")
    if not isinstance(phases, list) or not all(isinstance(p, dict) for p in phases):
        return "未知"
    return _timing(plan.get("programID"), [p.get("duration") for p in phases])


def _version_diff(segments, comparisons, road):
    """版本结果是全仓的。先核对所有段的可比条件，再定位首处内容或顺序变化。"""
    rows = list(zip(segments, comparisons, strict=True))
    for segment, report in rows:
        if not report["recorded_conditions_match"]:
            return f"全仓不可比，段 {segment['index']} 条件不同 " + ", ".join(report["condition_mismatches"])
    for segment, report in rows:
        changes, orders = report["changes"], report["order_changes"]
        if not (changes or orders):
            continue
        at = min(row["round"] for row in changes[:1] + orders[:1])
        first = []
        if orders and orders[0]["round"] == at:
            first.append("公共路口顺序变化")
        if changes and changes[0]["round"] == at:
            item = changes[0]
            first.append(f"{item['road_id']} {item['kind']}")
        target = ""
        if road and not any(c["road_id"] == road for _, r in rows for c in r["changes"]):
            target = "。目标口帧内容无变化"
        return f"全仓首处差异 段 {segment['index']} 第 {at} 轮 " + "，".join(first) + target
    return "已比各段的全仓帧内容及顺序一致"


class Brief:
    def __init__(self, road):
        self.road = road
        self.plans = {}

    def observe(self, batch, plan, sent):
        # 同一次扫描，仅存同口、同批的可显示字段。超出上限的方案仍保留原报告指纹。
        if len(self.plans) < 8192 and str(plan.get("id")) == self.road:
            self.plans[batch, plan_fingerprint(plan), sent] = _formatted(plan, self.road)

    def _detail(self, pair, evidence):
        batch = pair["batch_id"]
        replay = pair["replay"]
        trace = evidence["roads"][self.road]
        candidate = trace.get("candidate_signal_plan") or {}
        proposal = _timing(candidate.get("program_id"), candidate.get("phase_times"))
        final = _formatted(trace.get("formatted_plan"), self.road)
        permission = {True: "允许", False: "拒绝"}.get(replay["send_allowed"], "未知")
        reasons = replay["fallback_reason"]
        fallback = "未知" if reasons is None else ",".join(map(_code, reasons)) or "无"
        print(f"{_at(pair['decision_time'])}  历史 {batch} → 复算 {evidence['replay_batch_id']}")
        print(f"  复算候选槽 {proposal}，最终入仓帧 {final}，状态 {_code(replay['status'])}，回退 {fallback}")
        print(f"  路径 {_code(replay['dispatch_mode'])} / {_code(replay['dispatch_reason'])}，"
              f"当时点复算许可 {permission} / {_code(replay['send_reason'])}")
        history = pair["historical"] or {}
        prior = self.plans.get((batch, history.get("plan_sha256"), False), "未知")
        status = "冲突" if pair["conflicting_decisions"] else _code(history.get("status"))
        diff = next(iter(pair["differences"]), "已知字段未见" if history else "无法核实")
        print(f"  历史决策 {status} {prior}，与复算首个已知差异 {diff}，未知项 {len(pair['unknown'])} 个")
        sends = pair["actual_send"]
        if not sends:
            print("  历史 SEND 未知，未取得同批同口记录")
            return
        for sent in sends[:2]:
            plan = self.plans.get((batch, sent["plan_sha256"], True), "未知")
            basis = "socket 完成" if sent["basis"] == "AITC_SOCKET_SENT_AT_MS" else "日志记录"
            print(f"  历史 SEND {basis} 首次 {_at(sent['first'])} {plan}，同组 {sent['records']} 条")
        if len(sends) > 2 or pair["omitted_send_groups"]:
            print("  还有发送分组，详见 history.jsonl 和原始 SEND")

    def show(self, info, output, baseline):
        print(f"北京时间 [{_at(info['start'])}, {_at(info['end'])})  {self.road or '全口'}  {info['method']}")
        print(f"原报告 {output / 'report.json'}  本次程序指纹 {info['program_sha256'][:12]}")
        inputs = info["inputs"]
        kinds = "、".join(s["kind"] for s in inputs["sources"]) or "无"
        print(f"归档 {info['status']}，时段全口输入 {info['selected_inputs']} 条，文件 {kinds}，"
              f"未提供 {'、'.join(inputs['missing']) or '无'}。单口观测完整性未知，设备执行未知。")
        for gap in info["gaps"][:8]:
            print("缺口", gap)
        segments = info["segments"]
        if not segments:
            print("无法按批复算。配置、经验、候选、入仓、许可和同批 SEND 均未知。")
            return
        if info["batch"]:
            print("--batch 改变实际决策序列，仅限定位，不能替代连续批次对照。")
        if baseline:
            print(f"基线 {baseline / 'report.json'}  {_version_diff(segments, info['comparisons'], self.road)}")
        stats = info["history"]
        print(f"同批历史对照 history.jsonl 共 {stats['rows']} 条，差异 {stats['changed']}，"
              f"历史决策缺失 {stats['missing_decisions']}，冲突 {stats['conflicting_decisions']}")
        with (output / "history.jsonl").open(encoding="utf-8") as records:
            for part in segments:
                path = f"{part['index']:04d}/replay"
                print(f"{path}  {part['rounds']} 批，预热始于 {_at(part['warmup_start'])}，"
                      f"历史提交 {_code(part['commit'])}，配置 {part['config_id']}，经验 {part['experience_id']}")
                if not self.road:
                    continue
                with (output / path / "batch_evidence.jsonl").open(encoding="utf-8") as rows:
                    for line in rows:
                        evidence = json.loads(line)
                        if self.road not in evidence["roads"]:
                            print(f"  {_at(evidence['decision_time'])} 该批未登记目标口，单口证据未知")
                            continue
                        pair = json.loads(records.readline())
                        if (pair["batch_id"] != evidence["historical_batch_id"]
                                or pair["intersection_id"] != self.road
                                or pair["decision_time"] != evidence["decision_time"]):
                            raise ValueError("摘要无法与原始批次关联")
                        self._detail(pair, evidence)
