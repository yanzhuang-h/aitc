import time
from unittest import TestCase
from unittest.mock import Mock, patch

from pydantic import ValidationError

from app.config import TrafficMemorySettings
from datahub.classifier import DataKind, DataSource, classify_data
from datahub.service import TrafficDataHub
from datahub.traffic_schemas import RawTrafficEvent


class ControllerHeartbeatTests(TestCase):
    def test_only_identified_live_heartbeats_refresh_their_road(self):
        now = [0.0]
        logger = Mock()
        with patch("datahub.controller_heartbeat.time.monotonic", side_effect=lambda: now[0]):
            hub = TrafficDataHub(heartbeat_timeouts={"1700035": 10, "1700240": 20}, logger=logger)
            monitor = hub.controller_heartbeats
            def receive(payload):
                hub.ingest_classified(classify_data(payload, DataSource.TCP))

            now[0] = 3
            receive({"heartbeat": 1})
            receive({"heartbeat": None, "CrossId": "1700035"})
            receive({"CrossId": "1700035", "curStageRemainLen": 5})
            info = monitor.snapshot()["1700035"]
            self.assertEqual(info["status"], "waiting")
            self.assertIsNotNone(info["last_stage_feedback_received_at"])
            now[0] = 10
            monitor.poll()
            monitor.poll()
            self.assertEqual(logger.warning.call_count, 1)
            self.assertEqual(monitor.snapshot()["1700035"]["status"], "overdue")
            self.assertEqual(monitor.snapshot()["1700240"]["status"], "waiting")
            hub.ingest(RawTrafficEvent(kind=DataKind.HEARTBEAT, source=DataSource.TCP,
                       received_at=time.time(), intersection_id="1700035", payload={"heartbeat": 1}))
            self.assertEqual(monitor.snapshot()["1700035"]["status"], "overdue")
            receive({"heartbeat": 1, "CrossId": 1700035})
            monitor.poll()
            self.assertEqual(monitor.snapshot()["1700035"]["status"], "receiving")
            self.assertIsNotNone(monitor.snapshot()["1700035"]["last_heartbeat_received_at"])
            self.assertEqual(logger.info.call_count, 1)
            now[0] = 20
            monitor.poll()
            self.assertEqual(monitor.snapshot()["1700240"]["status"], "overdue")
            self.assertEqual(logger.warning.call_count, 3)

    def test_timeouts_are_validated_per_road(self):
        self.assertEqual(TrafficMemorySettings(road_heartbeat_timeouts={"1700035": 15}).road_heartbeat_timeouts,
                         {"1700035": 15})
        for config in ({"1700035": 0}, {"1700035": True}, {"gateway": 1}):
            with self.subTest(config=config), self.assertRaises(ValidationError):
                TrafficMemorySettings(road_heartbeat_timeouts=config)
