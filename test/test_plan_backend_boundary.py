"""单口 HTTP 客户端没有本地仓兜底，也不重放已发出的业务请求。"""
from secrets import token_hex
from unittest import TestCase
from unittest.mock import AsyncMock, patch

from agent import plan_backend
from agents import plan_bridge
from contracts.observation import GENERATED


class PlanBackendBoundaryTests(TestCase):
    def test_old_import_and_single_attempt(self):
        self.assertIs(plan_bridge.PlanBackend, plan_backend.PlanBackend)
        self.assertIs(plan_bridge.checked_reply, plan_backend.checked_reply)
        backend = plan_bridge.PlanBackend(port=18095, token=token_hex(32))
        args = {"cross_id": "1900001"}
        with patch.object(backend, "_exchange", new_callable=AsyncMock) as exchange:
            for case, name, values, ref in (
                ("tool", "query_round_send", args, "v1"),
                ("extra", GENERATED, dict(args, all_roads=False), "v1"),
                ("scope", GENERATED, args, ""),
            ):
                with self.subTest(guard=case):
                    with self.assertRaises(PermissionError):
                        backend.invoke_scoped(name, values, expected_scope=ref)
                    exchange.assert_not_called()
            for case, failure in (("timeout", TimeoutError), ("disconnected", ConnectionError)):
                with self.subTest(guard=case):
                    exchange.reset_mock()
                    exchange.side_effect = failure("hidden-detail")
                    with self.assertRaises(failure) as error:
                        backend.invoke_scoped(GENERATED, args, expected_scope="v1")
                    self.assertNotIn("hidden-detail", str(error.exception))
                    exchange.assert_awaited_once()
                    self.assertEqual(exchange.await_args.args[:2], (args, "v1"))
