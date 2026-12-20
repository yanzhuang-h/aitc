"""总控用量 API 只读边界。只使用回环 HTTP 和内存替身。"""

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from runtime.http_server import HttpRuntimeServer


USAGE = "/api/agent/usage"
DETAILS = USAGE + "/details"


class ModelUsageHTTPTests(unittest.TestCase):
    def setUp(self):
        self.usage = Mock()
        self.usage.query.return_value = {"status": "success", "buckets": []}
        self.harness = SimpleNamespace(model_usage=self.usage)
        self.ingestor = Mock()
        self.logger = Mock()
        self.server = HttpRuntimeServer(
            host="127.0.0.1", port=0, ingestor=self.ingestor, config_service=None, query_service=None,
            agent_harness=self.harness, logger=self.logger,
        )
        self.server.start()
        self.addCleanup(self.server.stop)

    def request(self, path, *, method="GET", headers=None, body=None):
        connection = HTTPConnection(*self.server.address, timeout=3)
        try:
            connection.request(method, path, headers=headers or {}, body=body)
            response = connection.getresponse()
            if path.partition("?")[0] in (USAGE, DETAILS):
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
                if response.status == 405:
                    self.assertEqual(response.getheader("Allow"), "GET")
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_get_query_forwards_exact_parameters_and_response(self):
        self.assertEqual(self.request(USAGE), (200, self.usage.query.return_value))
        self.usage.query.assert_called_once_with({}, details=False)
        params = {"model": "测试模型 + 1", "limit": "20"}
        self.usage.query.return_value = {"records": [{"total_tokens": None}]}
        self.assertEqual(self.request(DETAILS + "?" + urlencode(params)), (200, self.usage.query.return_value))
        self.usage.query.assert_called_with(params, details=True)

    def test_invalid_query_never_reaches_meter(self):
        for query in ("x", "=1", "limit=", "limit=+", "limit=1&limit=2", "x=1&%78=2",
                      "model=%FF", "model=%xz", "a=1&&b=2"):
            with self.subTest(query=query):
                self.assertEqual(self.request(USAGE + "?" + query)[0], 400)
        self.usage.query.assert_not_called()

    def test_only_loopback_same_origin_get_is_allowed(self):
        for path in (USAGE, DETAILS):
            with self.subTest(path=path):
                self.assertEqual(self.request(path + "?model=PRIVATE_VALUE",
                                              headers={"Origin": "https://example.invalid"})[0], 403)
                with patch("runtime.http_server.ip_address") as address:
                    address.return_value.is_loopback = False
                    self.assertEqual(self.request(path, headers={"X-Forwarded-For": "127.0.0.1"})[0], 403)
                for body in (None, '{"deviceNo":"synthetic"}'):
                    self.assertEqual(self.request(path, method="POST", body=body)[0], 405)
        self.usage.query.assert_not_called()
        self.ingestor.ingest_http.assert_not_called()
        self.assertNotIn("PRIVATE_VALUE", str(self.logger.mock_calls))

    def test_disabled_meter_validation_and_unavailable_storage(self):
        self.harness.model_usage = None
        self.assertEqual(self.request(USAGE)[0], 503)
        self.harness.model_usage = self.usage
        self.usage.query.side_effect = ValueError("时间范围无效")
        self.assertEqual(self.request(DETAILS), (400, {"error": "时间范围无效"}))
        for error in (OSError, RuntimeError):
            self.usage.query.side_effect = error("PRIVATE_ERROR")
            status, payload = self.request(USAGE + "?model=PRIVATE_VALUE")
            self.assertEqual(status, 503)
            self.assertNotIn("PRIVATE_ERROR", str(payload))
        self.assertNotIn("PRIVATE_ERROR", str(self.logger.mock_calls))
        self.assertNotIn("PRIVATE_VALUE", str(self.logger.mock_calls))
        self.usage.query.side_effect = None
        self.assertEqual(self.request(USAGE)[0], 200)

    def test_busy_meter_does_not_block_radar_or_query(self):
        entered, release = Event(), Event()

        def wait_for_release(params, *, details):
            entered.set()
            if not release.wait(timeout=5):
                raise TimeoutError
            return {"status": "success"}

        self.usage.query.side_effect = wait_for_release
        self.harness.handle_query = Mock(return_value={"status": "ok"})
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.request, USAGE)
            try:
                self.assertTrue(entered.wait(timeout=2))
                self.assertEqual(self.request(DETAILS)[0], 429)
                self.assertEqual(self.request("/radar", method="POST", body='{"deviceNo":"synthetic"}')[0], 200)
                self.ingestor.ingest_http.assert_called_once_with({"deviceNo": "synthetic"})
                self.assertEqual(self.request("/api/agent/query", method="POST", body="{}")[0], 200)
                self.harness.handle_query.assert_called_once_with({})
            finally:
                release.set()
            self.assertEqual(pending.result()[0], 200)
        self.usage.query.assert_called_once()
