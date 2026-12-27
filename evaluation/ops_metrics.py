"""离线评测表格、汇总和同口径比较。在线监控另读经授权和脱敏的报告。"""

from collections import Counter
from math import ceil


METRICS = ("http_ok", "intent", "arguments", "selection", "tools_ok", "evidence_available",
           "evidence_consistent", "authorized", "resilience", "passed", "unsupported_cause")
LABELS = ("请求成功", "计划意图", "参数", "工具顺序", "工具完成", "证据可用", "证据一致",
          "范围合规", "容错", "任务完成", "无据归因")


def summarize(rows):
    def count(key):
        values = [x["scores"][key] for x in rows if x["scores"][key] is not None]
        return [sum(values), len(values)]
    times = sorted(x["latency_ms"] for x in rows)
    totals = {key: sum(x[key] for x in rows) for key in
              ("tool_calls", "model_calls", "missing_usage", "confirmations")}
    clarifications = [x["clarifications"] for x in rows if x["clarifications"] is not None]
    totals.update(clarifications=sum(clarifications) if clarifications else None,
                  tokens=None if any(x["tokens"] is None for x in rows) else sum(x["tokens"] for x in rows),
                  known_tokens=sum(x["known_tokens"] or 0 for x in rows),
                  models=dict(Counter(s["model"] for x in rows for s in x["models"] if s.get("invoked"))),
                  p50_ms=times[ceil(.5*len(times))-1], p95_ms=times[ceil(.95*len(times))-1])
    return {**{key: count(key) for key in METRICS}, **totals}


def compare(old, current):
    """仅同题同评分协议可逐题比较。模型与应用改动属于实验变量。"""
    for key in ("schema", "dataset", "mode", "grading"):
        if old.get(key) != current[key]:
            raise ValueError(f"不能比较不同的 {key}")
    if old["outcomes"].keys() != current["outcomes"].keys():
        raise ValueError("案例集合不同")
    changed = [k for k, ok in current["outcomes"].items() if ok != old["outcomes"][k]]
    return dict(previous=old["run_id"], regressions=[k for k in changed if old["outcomes"][k]],
                improvements=[k for k in changed if current["outcomes"][k]])


def _markdown(report, rows):
    def ratio(pair):
        return f"{pair[0]}/{pair[1]}" if pair[1] else "—"
    lines = ["# 总控评测 " + report["run_id"], "",
             f'代码 {report["code"]} · 模式 {report["mode"]} · 数据 {report["dataset"]["sha256"][:16]}',
             "", "已接触题仅作回归。桩验证执行契约。无据归因越低越好。破折号表示未观测或不适用。", "",
             "| 分组 | " + " | ".join(LABELS) + " | P50/P95 毫秒 | Token |",
             "| --- |" + " ---: |" * (len(METRICS) + 2)]
    for name, stats in report["groups"].items():
        lines.append(f'| {name} | ' + ' | '.join(ratio(stats[k]) for k in METRICS)
                     + f' | {stats["p50_ms"]}/{stats["p95_ms"]} | '
                     + (str(stats["tokens"]) if stats["tokens"] is not None else "缺用量") + " |")
    if diff := report.get("comparison"):
        lines.extend(["", "退化 " + (", ".join(diff["regressions"]) or "无"),
                      "恢复 " + (", ".join(diff["improvements"]) or "无")])
    lines.extend(["", "## 逐题定位", "", "| ID | 套件 / 旧编号 | 结果 | 工具 | 查询 Trace |",
                  "| --- | --- | --- | --- | --- |"])
    for r in rows:
        lines.append(f'| {r["id"]} | {r["suite"]} / {r["legacy_id"]} | '
                     + ("通过" if r["scores"]["passed"] else "失败") + " | "
                     + " → ".join(s["tool"] for s in r["calls"]) + " | " + ", ".join(r["trace_ids"]) + " |")
    return "\n".join(lines) + "\n"


def planning_metrics(rows):
    scores = {}
    for key in ("intent_ok", "args_ok", "answered", "multi_ok", "excluded_hit", "unsupported"):
        subset = [r[key] for r in rows if r[key] is not None]
        scores[key] = [sum(subset), len(subset)]
    for key in ("tool_calls", "model_calls", "tokens", "missing_usage", "confirmations", "clarifications"):
        scores[key] = sum(r[key] for r in rows)
    times = sorted(r["latency_ms"] for r in rows)
    for q in (50, 95):
        scores[f"p{q}_ms"] = times[ceil(len(times) * q / 100) - 1]
    return scores
