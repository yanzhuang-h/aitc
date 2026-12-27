"""合成影子记录的离线复核。无读取入口，无模型或业务工具，不能从请求体创建授权。"""

from dataclasses import dataclass
from hashlib import sha256
import json
from math import isfinite
from time import monotonic
from types import MappingProxyType

from .ops_specialists import ReviewTask, ROLES


WAVE = "GreenWaveAgent"
REGION = "RegionalCoordinationAgent"
JOINT = "aitc.strategy_shadow"
_CHOICES = ("retain_original_path", "compare_green_wave", "compare_region")


@dataclass(frozen=True, slots=True)
class ShadowGrant:
    """仅由离线宿主根据已授权的范围、原记录和同批快照创建。摘要用于核对关联，不授予权限。"""
    subject: str
    role: str
    batch_id: str
    group_id: str
    strategy_version: str
    member_versions: tuple[tuple[str, str], ...]
    allowed_roads: frozenset[str]
    source: str
    evidence_ref: str
    deadline: float


def shadow_ref(event):
    raw = json.dumps(event, allow_nan=False, separators=(",", ":"), sort_keys=True)
    return sha256(raw.encode()).hexdigest()


def _require(condition):
    if not condition:
        # 拒绝时不指出未授权的成员、问题内容、数量或字段值。
        raise PermissionError("协调复核超出授权或证据关联不一致")


def _number(value):
    return value if type(value) in (float, int) and 0 <= value < 2**53 and isfinite(value) else None


def _claim(role, claim):
    # 宿主提供结构化待核对说法。任何自由文本、额外动作和自报的证据标识均不能传给复核器。
    if claim.keys() == {"choice"}:
        _require(claim["choice"] in _CHOICES)
    elif claim.keys() in ({"device_observation"}, {"published"}):
        _require(type(next(iter(claim.values()))) is bool)
    else:
        metrics = ({"common_cycle_seconds"}, {"bandwidth_gain_seconds"}) if role == WAVE else (
            {"estimated_storage_excess_before", "estimated_storage_excess_after"},)
        _require(claim.keys() in metrics and all(_number(v) is not None for v in claim.values()))
    return MappingProxyType(dict(claim))


def _group_facts(grant, event):
    wave = grant.role == WAVE
    key = "corridor_id" if wave else "region_id"
    group = grant.group_id
    review = event["corridors"][group] if wave else event["region"]
    if not wave:
        _require(review[key] == group)
    versions = dict(grant.member_versions)
    _require(review["config_version"] == grant.strategy_version
             and review["members"] == list(versions) and len(versions) == len(grant.member_versions))
    facts = {"batch_id": grant.batch_id, key: group, "strategy_version": grant.strategy_version}
    choices = set()
    for road in versions:
        row = event["roads"].get(road)
        if row is None:
            return facts
        _require(group in row["corridors"] if wave else group == row[key])
        choice = row.get("choice")
        if choice is not None:
            _require(choice in _CHOICES)
        choices.add(choice)
    # 组级建议与逐口仲裁是两份证据。缺任一成员的建议时不推断整组指标。
    proposal = review.get("recommendation")
    if not proposal:
        return facts
    _require(proposal["status"] == "recommended"
             and proposal[key] == group and proposal["config_version"] == grant.strategy_version
             and proposal["batch_id"] == grant.batch_id and proposal["roads"].keys() <= versions.keys())
    for road, version in versions.items():
        member = proposal["roads"].get(road)
        if not member:
            return facts
        _require(member["config_version"] == version)
    if len(choices) == 1 and None not in choices:
        facts["choice"] = choices.pop()
    if wave:
        if proposal.get("reason") == "green_band_found":
            facts["reason"] = "green_band_found"
        for field in ("common_cycle_seconds", "bandwidth_seconds", "before_bandwidth_seconds"):
            facts[field] = _number(proposal.get(field))
    else:
        if proposal.get("reason") == "storage_aware_adjustment":
            facts["reason"] = "storage_aware_adjustment"
        metrics = proposal.get("metrics") or {}
        for when in ("before", "after"):
            value = metrics.get(when, {}).get("storage_excess_vehicles")
            facts["estimated_storage_excess_" + when] = _number(value)
        facts["device_observation"] = None
    return facts


def shadow_task(grant: ShadowGrant, *, subject, event, claim) -> ReviewTask:
    """只取授权组的结构化字段。影子记录不能充当正式发布、设备执行或现场效果的凭据。"""
    _require(type(grant.deadline) in (float, int) and isfinite(grant.deadline))
    if monotonic() >= grant.deadline:
        raise TimeoutError
    _require(subject and subject == grant.subject and grant.role in (WAVE, REGION)
             and grant.batch_id and grant.group_id and grant.strategy_version
             and grant.source in (JOINT, "aitc.green_wave_shadow")
             and (grant.role == WAVE or grant.source == JOINT)
             and grant.member_versions and all(road in grant.allowed_roads and version
                                               for road, version in grant.member_versions))
    try:
        _require(event["event"] == grant.source and event["read_only"] is True
                 and event["batch_id"] == grant.batch_id and shadow_ref(event) == grant.evidence_ref)
        facts = _group_facts(grant, event)
        checked = _claim(grant.role, claim)
    except (KeyError, ValueError, TypeError, AttributeError):
        raise PermissionError("协调复核证据格式无效") from None
    return ReviewTask(role=grant.role, purpose=ROLES[grant.role][0], tool=None,
                      arguments=MappingProxyType({}), result_status="shadow",
                      evidence_ref=grant.evidence_ref, model=None, deadline=grant.deadline,
                      token_budget=0, facts=MappingProxyType(facts), claim=checked,
                      source=grant.source, scope_ref=None)


def shadow_verdict(task: ReviewTask) -> str:
    """只比较结构化主张，不把建议当仲裁，不把估算当现场实测。"""
    if monotonic() >= task.deadline:
        raise TimeoutError
    _require(task.role in (WAVE, REGION) and task.result_status == "shadow" and task.tool is None)
    facts = dict(task.facts)
    if "bandwidth_gain_seconds" in task.claim:
        before, after = facts.get("before_bandwidth_seconds"), facts.get("bandwidth_seconds")
        if before is not None and after is not None:
            facts["bandwidth_gain_seconds"] = after - before
    if any(facts.get(key) is None for key in task.claim):
        return "insufficient"
    return "consistent" if all(facts[k] == v for k, v in task.claim.items()) else "conflict"
