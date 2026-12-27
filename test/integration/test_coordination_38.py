"""沿用应用级合成夹具，只替换测试中的区域桩，核对两种真实建议器与原发布路径。"""

from unittest import TestCase
from unittest.mock import patch

from test.coordination_38 import fixture
from test.integration import test_green_wave_shadow as application
from tools.compare_region import replay_region


def synthetic_region_advice(batch, scope, *, evaluated_at_ms):
    """测试专用。独立合成断面按双口夹具的登记与时钟构造，DataHub 未采集断面。"""
    key, now = batch["batch_id"], batch["captured_at_ms"]
    evidence = fixture("links")["normal"]
    evidence.update(region_id=scope.region_id, config_version=scope.config_version, captured_at_ms=now)
    a, b = scope.members
    evidence["region_link"].update(
        upstream=a, downstream=b, upstream_program=application.MEMBERS[a][0],
        downstream_program=application.MEMBERS[b][0], upstream_stage_no="3", downstream_stage_no="3",
        observed_at_ms=now - 1000, valid_until_ms=now + 5000,
    )
    return replay_region(scope, [batch], {key: evidence}, elapsed_ms=evaluated_at_ms - now)["results"][key]


class RealCoordinationIntegrationTests(TestCase):
    def test_published_frames_and_permissions_survive_overlap_and_incomplete_feedback(self):
        app_case = application.GreenWaveShadowTests()
        for missing in (False, True):
            with self.subTest(missing=missing):
                baseline = app_case.run_batch(enabled=False, missing=missing)[:2]
                with patch.object(app_case, "region_advice", synthetic_region_advice):
                    frames, permits, event = app_case.run_batch(region=True, missing=missing)
                self.assertEqual((frames, permits), baseline)
                self.assertEqual({item["choice"] for item in event["roads"].values()}, {"retain_original_path"})
                wave, region = event["corridors"]["fixture"], event["region"]
                for group in (wave, region):
                    self.assertEqual({item["reason"] for item in group["issues"]},
                                     {"feedback_program_missing" if missing else "strategy_conflict"})
                if not missing:
                    self.assertEqual(wave["recommendation"]["reason"], "green_band_found")
                    self.assertEqual(region["recommendation"]["reason"], "storage_aware_adjustment")
                    self.assertEqual(region["recommendation"]["link_evidence"]["status"], "supplied")
