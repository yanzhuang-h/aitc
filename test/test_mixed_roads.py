"""混合路口连续回归。只导出合成结果、许可、顺序和摘要，不包含原始输入。"""
from collections import Counter
from contextlib import ExitStack
from copy import deepcopy
from datetime import date
from importlib.machinery import EXTENSION_SUFFIXES
import json
import os
from pathlib import Path
import sys
from unittest import TestCase
from unittest.mock import patch

import Lambdas
import lib.DQN_Select as selectors
from lib import AITC_tool
from lib.data_ANS.flow_allocator_shadow import uses_live_flow_allocator
from lib.intersection_strategy import uses_platform_phase_timing
from lib.road_groups import TONGZHOU
from test.fixtures.v2_baseline_controller import ROOT
from test.test_phase5_control import _verify_refusal
from tools.control_config_audit import audit
from tools.phase5_probe import ROAD, fingerprint, isolated_core, round_trip


ACADEMY = "1300271"  # 学院桥，仅此样本有海淀归属依据。


def capture(app, client, index):
    pipeline = app.decision_pipeline
    # 观察真实调用，不从号段或候选值猜测路由。
    with (patch.object(pipeline, "dqn_select", wraps=pipeline.dqn_select) as select,
          patch.object(selectors, "DQN_select_online", wraps=selectors.DQN_select_online) as platform,
          patch.object(selectors, "DQN_select_1300271", wraps=selectors.DQN_select_1300271) as bridge):
        result = round_trip(app, client, index)
    calls = Counter(c.args[0].cross_id for c in select.call_args_list)
    hits = Counter(c.args[0] for c in platform.call_args_list)
    assert calls == Counter(Lambdas.intersection_list) and bridge.call_count == 1
    assert hits == Counter(r for r in calls if uses_platform_phase_timing(r))
    traces = [json.loads(c.args[1]) for c in app.logger.info.call_args_list
              if c.args[0] == "%s" and '"aitc.decision"' in c.args[1]]
    assert Counter(t["intersection_id"] for t in traces) == calls
    frames, batch = pipeline.result_warehouse.snapshot_with_batch()
    assert batch == result["batch_id"]
    plans = [f["additional"]["tlLogic"] for f in frames]
    order = [str(plan["id"]) for plan in plans]
    assert len(order) == len(set(order)) == result["sent"] == result["count"]
    published = dict(zip(order, plans))
    rows = {}
    for t in traces:
        road = t["intersection_id"]
        assert t["batch_id"] == batch and not t["errors"]
        assert (t["status"] == "published") == (road in published)
        permission = t.get("flow_dispatch") or {}
        if road in hits:
            assert (permission.get("mode") == "withheld") == (road not in published)
        rows[road] = dict(
            selector=("platform" if road in hits else "DQN_select_1300271" if road == ACADEMY else "legacy"),
            status=t["status"], fallback=t["fallback_reason"], candidate=t.get("candidate_legacy"),
            safety=fingerprint(t.get("safety_report")), permission=permission.get("mode"),
            stages=permission.get("platform_schedule", {}).get("stage_numbers"),
            warehouse=deepcopy(published.get(road)), received=road in published,
        )
    # round_trip 已逐帧断言接收端与仓内结果、原始编码、顺序及发送回执一致。
    return dict(index=index, roads=rows, order=order, **{
        k: result[k] for k in ("input_time", "frames_sha256", "safety_sha256", "warehouse_sha256",
                               "permissions_sha256", "writes", "sent", "broadcasts")})


def _audit_inventory():
    # 静态材料仅作为 audit 的显式文件输入。两种模式都核实业务模块的实际来源。
    release = "AITC_RELEASE_AUDIT_ROOT" in os.environ or "AITC_RELEASE_TEST_SHA" in os.environ
    if release:
        from deployment.release_tests import verified_audit_root
        audit_root = verified_audit_root(ROOT)
    else:
        audit_root = ROOT
    for module in (Lambdas, selectors, AITC_tool):
        stem = ROOT.joinpath(*module.__name__.split("."))
        origin = Path(module.__file__).resolve(strict=True)
        if release:
            if stem.with_suffix(".py").exists() or origin not in [stem.with_name(stem.name + s) for s in EXTENSION_SUFFIXES]:
                raise AssertionError(f"{module.__name__} 非目标编译模块")
        elif origin != stem.with_suffix(".py"):
            raise AssertionError(f"{module.__name__} 非本版源码")
    return audit(root=audit_root, environ={})["inventory"]


def evidence():
    if (ROOT / ".env").exists():
        raise RuntimeError("仅在无现场环境的干净导出目录运行混合对照")
    inventory = _audit_inventory()
    catalog = {r["road_id"]: r for r in inventory}
    registered = list(Lambdas.intersection_list)
    assert {r for r in catalog if catalog[r]["registered"]} == set(registered)
    assert TONGZHOU <= set(registered) and ACADEMY in registered
    # 仅取消老夹具为冻结预期所做的排除。平台入口及协调分类已按完整登记加载。
    with ExitStack() as stack:
        stack.enter_context(patch.object(Lambdas, "platform_added_roads", ()))
        app, client = stack.enter_context(isolated_core())
        assert list(app.decision_pipeline.lambdas.intersection_list) == registered
        # 复原仓库默认开关，保留夹具的隔离经验和合成时段表。
        for suffix in ("PILOT_MODE", "PILOT_ROADS", "SHADOW_ENABLED", "SHADOW_ROADS"):
            os.environ.pop("AITC_FLOW_ALLOCATOR_" + suffix, None)
        roads = {r: dict(area="tongzhou" if r in TONGZHOU else "haidian_sample" if r == ACADEMY else "unknown",
                         entry=catalog[r]["selector_entry"], registered=True,
                         platform=uses_platform_phase_timing(r), allocator_enabled=uses_live_flow_allocator(r))
                 for r in registered}
        batches = []
        for i in range(4):
            batch = capture(app, client, i)
            batches.append(batch)
            # 两种拒发使用不同批次，避免前一次故意改坏的帧参与后一次验证。
            if i >= 2:
                current = {"batch_id": app.decision_pipeline.result_warehouse.snapshot_with_batch()[1],
                           "input_time": batch["input_time"]}
                _verify_refusal(app, current, withdraw=i == 3)
        assert [str(b["roads"][ROAD]["warehouse"]["programID"]) for b in batches] == ["1", "1", "2", "2"]
        assert all(b["roads"][ROAD]["permission"] == "reference" for b in batches)
    return {"registry": roads, "batches": batches}


def compare(before, after):
    for field in ("registry", "batches"):
        if before[field] != after[field]:
            if field == "batches":
                for i, (a, b) in enumerate(zip(before[field], after[field])):
                    for key in a:
                        if a[key] != b.get(key):
                            raise AssertionError(f"第 {i+1} 批 {key} 不一致")
            raise AssertionError(f"{field} 不一致")


class MixedRoadTests(TestCase):
    def test_full_registration_selection_and_receipts(self):
        self.assertIn(ROAD, TONGZHOU)
        record = evidence()
        self.assertEqual(record["registry"][ACADEMY]["entry"], "dedicated_function")
        for batch in record["batches"]:
            self.assertTrue(batch["roads"][ACADEMY]["received"])
            self.assertTrue(any(r["status"] == "withheld" for r in batch["roads"].values()))

    def test_non_target_and_sequence_changes_are_detected(self):
        ref = {"registry": {}, "batches": [{"order": [ROAD, ACADEMY], "roads": {ACADEMY: [0, 35]}}]}
        for key in ("order", "roads"):
            changed = deepcopy(ref)
            changed["batches"][0][key] = [ACADEMY, ROAD] if key == "order" else {ACADEMY: [35]}
            with self.assertRaisesRegex(AssertionError, key):
                compare(ref, changed)

    def test_audit_rejects_shadowed_selector_before_reading_sources(self):
        with patch.object(selectors, "__file__", __file__), self.assertRaisesRegex(AssertionError, "DQN_Select"):
            _audit_inventory()

    def test_academy_calendar(self):
        for day, prefix in ((date(2026, 9, 30), ""), (date(2026, 9, 13), "weekend_")):
            file = ROOT / "time_schedule/schedule_json" / f"Time_schedule_{prefix}{ACADEMY}.json"
            expected = json.loads(file.read_bytes())
            with patch.object(AITC_tool, "date") as clock:
                clock.today.return_value = day
                self.assertEqual(AITC_tool.Get_time_map(ACADEMY), expected)
                self.assertEqual(set(expected), set(map(str, range(24))))


if __name__ == "__main__":
    report = evidence()
    if len(sys.argv) == 2:
        compare(json.loads(Path(sys.argv[1]).read_bytes()), report)
    print(json.dumps(report, sort_keys=True))
