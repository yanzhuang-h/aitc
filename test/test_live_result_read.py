"""在仓内检查快照的一致性与开销边界，跨进程端到端另验。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch

from agents.observation_queries import GENERATED
from agents.ops_backend import authorized_diagnostics
from datahub import ConfigService, MemoryQueryLayer, ResultWarehouse, ShortTermMemory

ROAD = "1900001"


def frame(road, green):
    return {"additional": {"tlLogic": {"id": road, "programID": "3",
                                        "phase": [{"duration": 0}, {"duration": green}]}}}


class LiveResultRead(TestCase):
    def setUp(self):
        self.w = ResultWarehouse()
        self.service = MemoryQueryLayer(ShortTermMemory(), self.w, ConfigService())
        self.tools = authorized_diagnostics(self.service, allowed_tools={GENERATED})

    def query(self):
        return self.tools.invoke(GENERATED, {"cross_id": ROAD})["data"]

    def test_query_copies_only_target_and_does_not_revive_withdrawn_frame(self):
        self.assertEqual(self.query()["status"], "no_match")
        self.w.replace([frame("1900002", 42)], batch_id="A")
        self.assertEqual(self.query()["status"], "no_match")
        self.w.replace([frame("1900002", 42), frame(ROAD, 53)], batch_id="B",
                       flow_permissions={ROAD: {"mode": "configured", "valid_until": 40}})
        with patch.object(self.w, "snapshot_with_batch", side_effect=AssertionError("全仓读取")):
            data = self.query()
            self.assertEqual((data["status"], data["batch_id"], data["plan"]),
                             ("published", "B", {"program": "3", "greens": [0, 53]}))
            subset, batch = self.service.result_snapshot(ROAD)
            self.assertEqual((len(subset), batch), (1, "B"))
            subset[0].clear()
            self.assertEqual(self.query(), data)
            self.w.withdraw_unobserved({ROAD: {}}, 40)
            self.assertEqual(self.query()["status"], "no_match")
        self.assertEqual(self.service.result_snapshot(), ([frame("1900002", 42)], "B"))

    def test_switch_never_mixes_frame_and_batch(self):
        gate = Barrier(2, timeout=5)
        self.w.replace([frame(ROAD, 21)], batch_id="A")

        def publish():
            for index in range(400):
                gate.wait()
                key, green = ("A", 21) if index % 2 else ("B", 53)
                self.w.replace([frame(ROAD, green)], batch_id=key)

        with ThreadPoolExecutor(max_workers=1) as tasks:
            job = tasks.submit(publish)
            for _ in range(400):
                gate.wait()
                rows, key = self.w.road_snapshot(ROAD)
                self.assertEqual(rows, [frame(ROAD, {"A": 21, "B": 53}[key])])
            job.result()
