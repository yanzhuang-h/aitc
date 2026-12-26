"""同一组合成批次经离线脚本与主控双策略入口，核对建议、跳过原因和逐口选择。"""

from copy import deepcopy
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from control.dispatch.coordination_shadow import arbitrate_shadow
from control.dispatch.scheduler import SynergyScheduler
from control.synergy.green_wave import GreenWaveController, load_corridor
from control.synergy.region import RegionController
from tools.compare_green_wave import compare_batches, load_batches
from tools.compare_region import SOURCE_FIELDS, replay_region, synthetic_cases


EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "tongzhou_coordination"


class CoordinationHandoffTests(TestCase):
    def test_offline_and_dispatch_agree_for_each_batch_without_changing_publication(self):
        corridor = load_corridor(EXAMPLES / "corridor.json")
        scope, cases = synthetic_cases()
        key, area = corridor.corridor_id, scope.region_id
        scheduler = SynergyScheduler(GreenWaveController(), region_controller=RegionController())
        template = json.loads((EXAMPLES / "arbitration.json").read_text())["normal"]
        # 只缺 B 口灯态，独立断面仍齐全。另两批只改变断面有效期、容量。
        _, cases["missing_b"] = load_batches([EXAMPLES / "input.json"])
        cases["missing_b"]["region_link"] = cases["normal"]["region_link"]
        expected = {
            "normal": ("green_band_found", "storage_aware_adjustment", "retain_original_path"),
            "missing_b": ("feedback_missing", "feedback_missing", "retain_original_path"),
            "expired": ("green_band_found", "link_inputs_expired", "compare_green_wave"),
            "conflict": ("green_band_found", "storage_constraint_conflict", "compare_green_wave"),
        }
        snapshots, evidence = [], {}
        for name in expected:
            batch = deepcopy(cases[name])
            evidence[name] = dict(region_id=area, config_version=scope.config_version,
                                  captured_at_ms=batch["captured_at_ms"], region_link=batch.pop("region_link"),
                                  sources={field: f"synthetic:{field}" for field in SOURCE_FIELDS})
            snapshots.append(batch)

        waves = compare_batches(snapshots, [corridor])["results"]
        regions = replay_region(scope, snapshots, evidence)["results"]
        self.assertEqual([wave["batch_id"] for wave in waves], list(expected))
        for wave in waves:
            name = wave["batch_id"]
            with self.subTest(batch=name):
                region = regions[name].copy()
                self.assertEqual(region.pop("link_evidence")["status"], "supplied")
                wave_reason, region_reason, choice = expected[name]
                self.assertEqual((wave["reason"], region["reason"]), (wave_reason, region_reason))

                batch = cases[name]
                now = batch["captured_at_ms"]
                ctx = deepcopy(template)
                for row in ctx["decisions"] + ctx["flow_control_final"]:
                    row["batch_id"] = name
                ctx.update(as_of_ms=now, received_at_ms={key: now, area: now})
                # 正式输出 formatted_plan 和许可 flow_dispatch 都在同批 decisions 中。
                original = deepcopy((batch, ctx))
                offline = arbitrate_shadow(batch, {key: corridor}, {key: wave, area: region}, ctx, region=scope)
                with patch("control.dispatch.scheduler._now_ms", return_value=now):
                    actual = scheduler.review_batch(
                        batch, corridor, region=scope, deadline_ms=ctx["deadline_ms"],
                        decisions=ctx["decisions"], finals=ctx["flow_control_final"],
                    )
                self.assertEqual(actual, offline)
                self.assertEqual({r: row["choice"] for r, row in actual["roads"].items()},
                                 dict.fromkeys(batch["roads"], choice))
                self.assertEqual((batch, ctx), original)
