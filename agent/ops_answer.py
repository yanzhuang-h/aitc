"""只提取模板回答中可展示的事实，不将其当成工具原始证据。"""
import re

from .ops_projection import _refs, _TIME, result_facts


def answer_facts(summary):
    if isinstance(summary, dict):
        return dict(result_facts(summary), references=_refs(summary.get("references")))
    if not isinstance(summary, str):
        return {}
    facts = {}
    for key, pattern in (("at", _TIME), ("program", r"方案\s*([0-9]{1,6})(?=[，,。\s]|$)"),
                         ("greens", r"各阶段\s*\[([0-9 ,]{1,72})\]\s*秒")):
        values = re.findall(pattern, summary, re.ASCII)
        if len(values) == 1:
            value = values[0]
            if key == "greens":
                if not re.fullmatch(r"\d{1,5}(?:, *\d{1,5}){0,9}", value, re.ASCII):
                    continue
                value = list(map(int, value.split(",")))
            facts[key] = int(value) if key == "program" else value
    lines = re.findall(r"[0-9]{4}-[0-9]{2}-[0-9]{2}_(?:flow|extend|queue|send)\.txt#L[1-9][0-9]{0,11}", summary)
    return dict(result_facts(facts), references=_refs(lines))
