"""双登录、双授权的 HTTP→MCP 验收。使用真实 SQLite 和内存仓，模型为规划桩。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import Mock

from agents.ops_backend import ReadScope
from agents.ops_memory import OpsMemory
from agents.plan_bridge import PlanBackend, PlanBridge
from agents.plan_service import PlanService
from datahub import ConfigService, MemoryQueryLayer, ResultWarehouse, ShortTermMemory
from models import ModelGateway, MockProvider
from models.schemas import ModelResponse
from test.test_plan_service import GENERATED, _decision


A, B = "1900001", "1900002"


class TwoSubjects(TestCase):
    def setUp(self):
        self.now = 1800000000
        self.keys = {road: token_hex(32) for road in (A, B)}
        self.logins = {road: token_hex(32) for road in (A, B)}
        self.scopes = {road: ReadScope("lab", "v1", {road: "测试口" + road}, {GENERATED})
                       for road in (A, B)}
        store = ResultWarehouse()
        store.replace([{"additional": {"tlLogic": {"id": road, "programID": i,
                       "phase": [{"duration": 20 + i}]}}} for i, road in enumerate((A, B), 1)],
                      batch_id="mixed-42")
        self.service = MemoryQueryLayer(ShortTermMemory(), store, ConfigService())
        self.reads = []
        self.read = self.service.result_snapshot

        def observe(road):
            self.reads.append(road)
            return self.read(road)

        self.service.result_snapshot = observe
        self.bridge = PlanBridge(self.service, grants={self.keys[r]: self.scopes[r] for r in (A, B)})
        self.bridge.start()
        self.addCleanup(self.bridge.stop)
        self.sessions = {self.logins[r]: PlanBackend(port=self.bridge.port, token=self.keys[r]) for r in (A, B)}
        path = Path(self.enterContext(TemporaryDirectory())) / "session.db"
        self.memory = self.enterContext(closing(OpsMemory(path, ttl_seconds=600, clock=lambda: self.now)))
        self.provider = MockProvider()
        self.provider.invoke = Mock(return_value=ModelResponse(content=json.dumps({"goals": [GENERATED]})))
        self.start_host()

    def start_host(self):
        self.host = PlanService(sessions=self.sessions, memory=self.memory, gateway=ModelGateway(self.provider)).start()
        self.addCleanup(self.host.stop)

    def post(self, owner, body=None, *, code=200):
        with closing(HTTPConnection(*self.host.address, timeout=10)) as conn:
            conn.request("POST", "/api/agent/query", json.dumps(body or {"intent": GENERATED, "cross_id": owner}),
                         {"Content-Type": "application/json", "Authorization": "Bearer " + self.logins[owner]})
            response = conn.getresponse()
            result = json.load(response)
        self.assertEqual(response.status, code)
        if code != 200:
            for value in (A, B, "mixed-42", "batch_id", "greens", "result_warehouse"):
                self.assertNotIn(json.dumps(value), json.dumps(result))
        return result

    def draft(self, owner):
        reply = self.post(owner, {"request_text": owner + " 最近一次生成的配时是什么"})
        self.assertEqual(reply["data"]["status"], "confirmation_required")
        return _decision(reply)

    def test_own_confirmation_only_and_grant_replacement(self):
        first, second = self.draft(A), self.draft(B)
        for owner, other, foreign in ((A, B, second), (B, A, first)):
            self.post(owner, {"intent": GENERATED, "cross_id": other}, code=403)
            self.assertEqual(self.post(owner, foreign)["meta"]["memory"]["state"], "not_found")
        self.assertEqual(self.reads, [])
        for owner, plan, seconds in ((A, first, 21), (B, second, 22)):
            data = self.post(owner, plan)["data"]
            self.assertEqual((data["cross_id"], data["plan"]["greens"]), (owner, [seconds]))
            self.assertEqual(self.post(owner, plan)["meta"]["memory"]["state"], "conflict")
        self.assertEqual(self.reads, [A, B])
        old = self.draft(A)
        self.bridge.grant(self.keys[A], self.scopes[A])
        self.assertEqual(self.post(A, old)["meta"]["memory"]["state"], "not_found")
        pending = self.draft(A)
        self.host.stop()
        self.start_host()
        self.assertEqual(self.post(A, pending)["meta"]["memory"]["state"], "not_found")
        stale = self.draft(B)
        self.now += 601
        self.assertIn(self.post(B, stale)["meta"]["memory"]["state"], ("expired", "not_found"))
        self.assertEqual(self.reads, [A, B])

    def test_revocation_during_query_never_delivers_the_old_frame(self):
        for road in (A, B):
            captured, release = Event(), Event()

            def hold(target):
                result = self.read(target)
                captured.set()
                if not release.wait(5):
                    raise TimeoutError
                return result

            self.service.result_snapshot = hold
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(self.post, road, code=403 if road == A else 503)
                try:
                    self.assertTrue(captured.wait(5))
                    if road == A:
                        self.host.revoke(self.logins[A])
                    else:
                        self.bridge.revoke(self.keys[B])
                finally:
                    release.set()
                pending.result()
            self.service.result_snapshot = self.read
            self.post(road, code=401 if road == A else 503)
            if road == A:
                answer = self.post(B)
                self.assertEqual(answer["data"]["cross_id"], B)
                self.assertEqual(answer["meta"]["trace"]["model_usage"]["calls"], 0)
        self.provider.invoke.assert_not_called()
