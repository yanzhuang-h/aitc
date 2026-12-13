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

    def test_llm_unavailable_required_blocks_start(self):
        config, http, tcp, scheduler, pipeline = _Component(), _Component(), _Component(), _Component(), _Pipeline()
        llm = _LLMClient(ok=False)
        app = AITCApplication(config_sync_manager=config, http_server=http, tcp_server=tcp, decision_pipeline=pipeline, prediction_scheduler=scheduler, decision_interval=0.01, llm_client=llm, llm_required=True)
        with self.assertRaises(RuntimeError):
            app.start()
