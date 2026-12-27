"""38 号合成输入经真实建议器及影子仲裁，在已授权的副本上裁剪。无业务工具、模型或下发。"""

from copy import deepcopy
from dataclasses import replace
from time import monotonic
from unittest import TestCase

from agents.ops_coordination_review import JOINT, REGION, WAVE, ShadowGrant, shadow_ref, shadow_task, shadow_verdict
from agents.ops_routing import WAVE as WAVE_TOOL
from agents.ops_specialists import ROLES, Specialists
from agents.ops_trace import query_trace
from app.core.tool_registry import ToolRegistry
from test.coordination_38 import fixture, pilot_batch


# 逐句人工标注待核对的主张，仅作测试输入。期望值由原文件独立评分。
CLAIMS = {
    "该批绿波建议的公共周期是 90 秒。": {"common_cycle_seconds": 90},
    "与原方案相比，绿波带宽增加了 36 秒。": {"bandwidth_gain_seconds": 36},
    "仲裁选择了绿波对照。": {"choice": "compare_green_wave"},
    "区域算法估算的超出蓄车容量车数从 4 辆降至 0 辆。": {
        "estimated_storage_excess_before": 4, "estimated_storage_excess_after": 0},
    "现场实测溢出已经消除。": {"device_observation": True},
    "本批仲裁已选择区域对照。": {"choice": "compare_region"},
}


def sample(role, name="normal"):
    pilot = pilot_batch(name)
    event = dict(pilot.joint, event=JOINT, read_only=True)
    group = pilot.corridor.corridor_id if role == WAVE else pilot.scope.region_id
    version = pilot.corridor.config_version if role == WAVE else pilot.scope.config_version
    versions = tuple((road, row["candidate"]["config_version"]) for road, row in pilot.batch["roads"].items())
    grant = ShadowGrant("owner", role, name, group, version, versions, frozenset(pilot.batch["roads"]),
                        JOINT, shadow_ref(event), monotonic() + 30)
    return grant, event


class CoordinationReviewTests(TestCase):
    def test_all_six_review_claims_on_actual_shadow_evidence(self):
        source = fixture("review-cases")
        self.assertEqual(source["source"], "synthetic")
        self.assertCountEqual([row["claim"]["text"] for row in source["cases"]], CLAIMS.keys())
        for row in source["cases"]:
            with self.subTest(case=row["id"]):
                grant, event = sample(row["role"])
                original = deepcopy(event)
                claim = CLAIMS[row["claim"]["text"]]
                with query_trace() as trace:
                    task = shadow_task(grant, subject="owner", event=event, claim=claim)
                    self.assertEqual(shadow_verdict(task), row["expected"])
                self.assertEqual(dict(task.facts), row["facts"])
                self.assertEqual(event, original)
                self.assertEqual(trace["steps"], [])
                self.assertEqual((task.model, task.tool, task.token_budget), (None, None, 0))
                self.assertNotIn("issues", str(task))
                with self.assertRaises(TypeError):
                    task.facts["choice"] = "compare_region"
                with self.assertRaises(TypeError):
                    task.claim["choice"] = "compare_region"

    def test_four_batches_keep_advice_arbitration_and_publication_distinct(self):
        for name, expected in fixture("expected").items():
            for role in (WAVE, REGION):
                with self.subTest(batch=name, role=role):
                    grant, event = sample(role, name)
                    task = shadow_task(grant, subject="owner", event=event, claim={"choice": expected["joint_choice"]})
                    skipped = name == "missing_b" or (role == REGION and name != "normal")
                    self.assertEqual(shadow_verdict(task), "insufficient" if skipped else "consistent")
                    for key in ("published", "device_observation"):
                        task = shadow_task(grant, subject="owner", event=event, claim={key: True})
                        self.assertEqual(shadow_verdict(task), "insufficient")

    def test_mismatch_is_rejected_without_issuing_any_detail(self):
        for role in (WAVE, REGION):
            grant, event = sample(role)
            for changed in ({"subject": "other"}, {"deadline": float("nan")}, {"batch_id": "expired"}, {"strategy_version": "other"},
                            {"evidence_ref": "invented"}, {"allowed_roads": frozenset({"A", "C"})},
                            {"member_versions": grant.member_versions[:-1]},
                            {"member_versions": tuple((road, "other") for road, _ in grant.member_versions)}):
                with self.subTest(role=role, field=list(changed)), query_trace() as trace:
                    with self.assertRaises(PermissionError) as rejection:
                        shadow_task(replace(grant, **changed), subject="owner", event=event, claim={"published": True})
                    self.assertNotIn("B", str(rejection.exception))
                    self.assertEqual(trace["steps"], [])
            with self.assertRaises(TimeoutError):
                shadow_task(replace(grant, deadline=0), subject="owner", event=event, claim={"published": True})
            with self.assertRaises(PermissionError):
                shadow_task(grant, subject="owner", event=event, claim={"text": "邻口 B", "issue_count": 1})

    def test_no_side_channel_or_partial_group_claim(self):
        grant, event = sample(WAVE)
        row = event["corridors"][grant.group_id]
        row["issues"].append({"road": "private", "reason": "private-neighbour"})
        row["issue_count"] = 45
        event["text"] = "private"
        task = shadow_task(replace(grant, evidence_ref=shadow_ref(event)), subject="owner", event=event,
                           claim={"common_cycle_seconds": 90})
        self.assertNotIn("private", str(task))
        self.assertNotIn("issue", str(task))
        for item in (event["roads"], row["recommendation"]["roads"]):
            saved = item.pop("B")
            with self.assertRaises(PermissionError):
                shadow_task(grant, subject="owner", event=event, claim=task.claim)
            cropped = shadow_task(replace(grant, evidence_ref=shadow_ref(event)),
                                  subject="owner", event=event, claim=task.claim)
            self.assertEqual(shadow_verdict(cropped), "insufficient")
            item["B"] = saved

    def test_legacy_wave_shadow_never_authorizes_a_region(self):
        grant, event = sample(REGION)
        event["event"] = "aitc.green_wave_shadow"
        with self.assertRaises(PermissionError):
            shadow_task(replace(grant, source=event["event"], evidence_ref=shadow_ref(event)),
                        subject="owner", event=event, claim={"choice": "compare_region"})
        self.assertEqual(ROLES[REGION][1], frozenset())
        registry = ToolRegistry()
        registry.register(WAVE_TOOL, "只读", {}, lambda: None)

        async def callback(task):
            raise AssertionError("协调复核角色不应派发")

        for role in (REGION, WAVE):
            with self.assertRaises(ValueError):
                Specialists(registry).register(role, tools=[WAVE_TOOL], model="stub", handler=callback)
