import threading
import time
import unittest
from unittest.mock import Mock

from runtime.application import AITCApplication


class _Component:
    def __init__(self): self.calls = []
    def start(self): self.calls.append("start")
    def stop(self): self.calls.append("stop")
    def start_broadcast_thread(self): self.calls.append("broadcast")
    def serve_forever(self): self.calls.append("serve")


class _Pipeline:
    def __init__(self): self.calls = 0
    def run_once(self): self.calls += 1


class _LLMClient:
    def __init__(self, ok=True):
        self.ok = ok
        self.base_url = "http://test-llm"
        self.model = "test-model"
        self.checked = 0

    def list_models(self):
        self.checked += 1
        if not self.ok:
            raise RuntimeError("LLM unavailable")
        return {"data": []}


class ApplicationTest(unittest.TestCase):
    def test_start_and_stop_manage_components(self):
        config, http, tcp, scheduler, experience, pipeline = _Component(), _Component(), _Component(), _Component(), _Component(), _Pipeline()
        app = AITCApplication(config_sync_manager=config, http_server=http, tcp_server=tcp, decision_pipeline=pipeline, prediction_scheduler=scheduler, experience_pool_scheduler=experience, decision_interval=0.01, enable_config_sync=True)
        app.start()
        time.sleep(0.03)
        app.stop()
        self.assertEqual(config.calls, ["start", "stop"])
        self.assertEqual(http.calls, ["start", "stop"])
        self.assertEqual(scheduler.calls, ["start", "stop"])
        self.assertEqual(experience.calls, ["start", "stop"])
        self.assertIn("broadcast", tcp.calls)
        self.assertIn("stop", tcp.calls)
        self.assertGreaterEqual(pipeline.calls, 1)

    def test_replay_mode_skips_external_background_tasks(self):
        config, http, tcp, scheduler, pipeline = _Component(), _Component(), _Component(), _Component(), _Pipeline()
        app = AITCApplication(config_sync_manager=config, http_server=http, tcp_server=tcp, decision_pipeline=pipeline, prediction_scheduler=scheduler, decision_interval=0.01, enable_config_sync=False, enable_prediction_scheduler=False)
        app.start()
        time.sleep(0.03)
        app.stop()
        self.assertEqual(config.calls, [])
        self.assertEqual(scheduler.calls, [])
        self.assertIn("broadcast", tcp.calls)
        self.assertIn("stop", tcp.calls)

    def test_llm_ready_check_runs_on_start(self):
        config, http, tcp, scheduler, pipeline = _Component(), _Component(), _Component(), _Component(), _Pipeline()
        llm = _LLMClient(ok=True)
        app = AITCApplication(config_sync_manager=config, http_server=http, tcp_server=tcp, decision_pipeline=pipeline, prediction_scheduler=scheduler, decision_interval=0.01, llm_client=llm, llm_required=False)
        app.start()
        self.addCleanup(app.stop)
        app._llm_probe.join(timeout=2)
        self.assertFalse(app._llm_probe.is_alive())
        self.assertEqual(llm.checked, 1)

    def test_probe_logging_uses_endpoint_id_and_never_exposes_connection_details(self):
        import traceback
        from models.usage import endpoint_id
        from models.openai_compatible import LLMServiceError
        from models import ModelUnavailableError

        client = _LLMClient()
        client.base_url = "https://private-probe@example.org/v1?secret=private-probe"
        app = AITCApplication(
            config_sync_manager=_Component(), http_server=_Component(), tcp_server=_Component(),
            decision_pipeline=_Pipeline(), prediction_scheduler=_Component(), decision_interval=1,
            llm_client=client, llm_required=True,
        )
        app.logger = Mock()
        app._check_llm_ready()
        self.assertNotIn("private-probe", str(app.logger.info.call_args_list))
        self.assertIn(endpoint_id(client), str(app.logger.info.call_args_list))
        client.list_models = Mock(side_effect=LLMServiceError("private-probe", status_code=503))
        try:
            app._check_llm_ready()
        except RuntimeError as error:
            self.assertIsInstance(error.__cause__, ModelUnavailableError)
            self.assertEqual(error.__cause__.status_code, 503)
            self.assertNotIn("private-probe", traceback.format_exc())
        else:
            self.fail("必需模型不可用时独立就绪检查应失败")
        self.assertNotIn("private-probe", str(app.logger.error.call_args_list))

    def test_llm_unavailable_warns_but_starts(self):
        config, http, tcp, scheduler, pipeline = _Component(), _Component(), _Component(), _Component(), _Pipeline()
        llm = _LLMClient(ok=False)
        app = AITCApplication(config_sync_manager=config, http_server=http, tcp_server=tcp, decision_pipeline=pipeline, prediction_scheduler=scheduler, decision_interval=0.01, llm_client=llm, llm_required=False)
        app.logger = Mock()
        app.start()  # 不抛错，仅降级
        self.addCleanup(app.stop)
        app._llm_probe.join(timeout=2)
        self.assertFalse(app._llm_probe.is_alive())
        self.assertEqual(llm.checked, 1)
        app.logger.warning.assert_called_once()

    def test_restart_does_not_duplicate_pending_optional_probe(self):
        entered, release = threading.Event(), threading.Event()
        llm = _LLMClient()

        def pending():
            llm.checked += 1
            entered.set()
            release.wait(timeout=10)
            return {"data": []}

        llm.list_models = pending
        app = AITCApplication(
            config_sync_manager=_Component(), http_server=_Component(), tcp_server=_Component(),
            decision_pipeline=_Pipeline(), prediction_scheduler=_Component(), decision_interval=1,
            llm_client=llm,
        )
        try:
            app.start()
            self.assertTrue(entered.wait(timeout=2))
            first_probe = app._llm_probe
            app.stop()
            app.start()
            self.assertIs(app._llm_probe, first_probe)
            self.assertEqual(llm.checked, 1)
        finally:
            release.set()
            app.stop()
            if app._llm_probe is not None:
                app._llm_probe.join(timeout=2)

    def test_tcp_same_instance_restarts_with_new_broadcast_generation(self):
        import json
        import socket

        from datahub import ResultSender
        from runtime.tcp_server import TcpRuntimeServer

        warehouse = Mock()
        server = TcpRuntimeServer(
            host="127.0.0.1", port=0, buffer_size=512, ingestor=Mock(),
            result_warehouse=warehouse, result_sender=ResultSender(), send_interval=0.03,
        )
        for generation in range(2):
            payload = {"generation": generation}
            warehouse.snapshot_with_batch.return_value = ([payload], str(generation))
            broadcast = server.start_broadcast_thread()
            listener = threading.Thread(target=server.serve_forever, daemon=True)
            listener.start()
            try:
                for _ in range(200):
                    if server._server_socket is not None:
                        break
                    time.sleep(0.01)
                self.assertIsNotNone(server._server_socket)
                address = server._server_socket.getsockname()
                with socket.create_connection(address, timeout=2) as client:
                    with client.makefile("rb") as stream:
                        self.assertEqual(json.loads(stream.readline()), payload)
            finally:
                server.stop()
                broadcast.join(timeout=3)
                listener.join(timeout=3)
            self.assertFalse(broadcast.is_alive() or listener.is_alive())

    def test_required_model_fails_its_own_check_without_blocking_core(self):
        config, http, tcp, scheduler, pipeline = _Component(), _Component(), _Component(), _Component(), _Pipeline()
        llm = _LLMClient(ok=False)
        app = AITCApplication(config_sync_manager=config, http_server=http, tcp_server=tcp, decision_pipeline=pipeline, prediction_scheduler=scheduler, decision_interval=0.01, llm_client=llm, llm_required=True)
        with self.assertRaises(RuntimeError):
            app._check_llm_ready()
        app.logger = Mock()
        app.start()
        self.addCleanup(app.stop)
        app._llm_probe.join(timeout=2)
        self.assertEqual(llm.checked, 2)
        app.logger.error.assert_called_once()
        self.assertEqual(http.calls, ["start"])
        self.assertEqual(tcp.calls, ["broadcast"])
        self.assertTrue(app._decision_thread.is_alive())
