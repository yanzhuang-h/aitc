"""最近发送的单项事实复核。独立于冻结题评分，用确认后工具返回的方案核对回答。"""
import re


VERSION = "send-program-v1"


def audit_send_program(reply):
    """仅适用于单条最近发送结果。缺少证据、缺少方案或回答给出冲突编号都不能通过。"""
    data = reply.get("data") or {}
    program = (data.get("plan") or {}).get("program")
    numbers = re.findall(r"方案\s*([0-9]+)(?=[，,。\s]|$)", reply.get("summary", ""))
    observed = numbers[0] if len(numbers) == 1 else None
    valid = data.get("status") == "sent" and bool(data.get("sources"))
    expected = str(program) if valid and re.fullmatch(r"[0-9]+", str(program)) else None
    return dict(version=VERSION, evidence_program=expected, answer_program=observed,
                passed=expected is not None and expected == observed)
