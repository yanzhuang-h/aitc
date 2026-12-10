"""只读走廊快照及同门使用的离线样例。"""

import json
from pathlib import Path
from unittest import TestCase

from datahub import TrafficDataHub
from datahub.coordination_input import CorridorInputs


NOW = 1800000000000
ROADS = ("A", "B", "C")
FIXTURE = Path(__file__).resolve().parents[1] / "examples/tongzhou_coordination/input.json"


def example(stream, batch_id, missing_b=False):
    feedback = {}
    for index, road in enumerate(ROADS):
        if road == "B" and missing_b:
            continue
        feedback[road] = {NOW // 1000: [
            {"time": NOW - 4000 - index * 100, "curStageNo": "6", "stagePlanNo": "2"},
            {"time": NOW - 1000 - index * 100, "curStageNo": "1", "stagePlanNo": "2"},
        ]}
    batch = stream.begin(batch_id, NOW, feedback)
    state = {"phase": ["LR", "UD"], "min_pass_time": [20, 20], "max_pass_time": [70, 65]}
    for index, road in enumerate(ROADS):
        greens = [40 + index, 35]
        slot = {"program": "2", "start": "00:00", "end": "24:00",
                "phase_times": [40, 35], "stage_numbers": ["1", "6"]}
        permission = {"program": "2", "mode": "observed_flow", "phases": ["LR", "UD"],
                      "valid_until": NOW // 1000 + 60, "platform_schedule": slot}
        batch.observe(road, greens + [0] * 7 + [2], {"success": True, "flow_dispatch": permission},
                      {"2": state}, {}, NOW // 1000)
    stream.publish(batch)
    return stream.read(batch_id)


class CorridorInputTests(TestCase):
    def test_examples_match_and_missing_b_keeps_neighbors_and_its_candidate(self):
        stream = CorridorInputs(ROADS, 30, 2)
        saved = json.loads(FIXTURE.read_text(encoding="utf-8"))
        for label, missing in (("normal", False), ("missing_b", True)):
            sample = example(stream, label, missing)
            self.assertEqual(sample, saved[label])
            self.assertEqual(list(sample["roads"]), list(ROADS))
            for road, entry in sample["roads"].items():
                self.assertEqual(entry["candidate_status"], "available")
                self.assertEqual(entry["feedback"]["status"], "missing" if missing and road == "B" else "observed")
                self.assertEqual([s["stage_no"] for s in entry["candidate"]["stages"]], ["1", "6"])
            self.assertEqual(sample["roads"]["B"]["candidate"]["stages"][0]["green_s"], 41)
        self.assertEqual(stream.read("normal")["roads"]["B"]["feedback"]["status"], "observed")
        sample["roads"].clear()
        self.assertIn("C", stream.read()["roads"])

    def test_feedback_uses_source_time_and_preserves_gaps(self):
        stream = CorridorInputs(ROADS, 30, 1)
        batch = stream.begin("first", NOW, {
            "A": {1: [{"time": NOW - 31000, "curStageNo": 6}]},
            "B": {2: [{"time": NOW + 1, "curStageNo": 1}, {"time": NOW, "curStageNo": -1}]},
            "C": {3: [{"time": NOW, "curStageNo": stage} for stage in (1, 1, 6)]},
        })
        stream.publish(batch)
        roads = stream.read()["roads"]
        self.assertEqual([roads[r]["feedback"]["status"] for r in ROADS], ["stale", "unknown_stage", "conflicting"])
        self.assertEqual(len(roads["C"]["feedback"]["history"]), 2)
        self.assertIsNone(roads["A"]["candidate"])
        stream.publish(stream.begin("next", NOW + 1, {}))
        self.assertIsNone(stream.read("first"))
        self.assertEqual(stream.read()["roads"]["A"]["feedback"]["status"], "missing")

    def test_only_explicit_tongzhou_roads_can_subscribe(self):
        hub = TrafficDataHub()
        self.assertIsNone(hub.coordination_inputs)
        for roads in (["unregistered"], ["1700035", "1700035"], {"1700035", "1700452"}):
            with self.assertRaises(ValueError):
                hub.watch_tongzhou_corridor(roads, max_feedback_age_seconds=30)
        stream = hub.watch_tongzhou_corridor(["1700035", "1700452"], max_feedback_age_seconds=30)
        self.assertIsNone(stream.read())
