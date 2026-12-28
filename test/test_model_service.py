"""仅测试回环替身和脱敏描述。无需安装推理 SDK。"""
import json
import signal
from pathlib import Path
from secrets import token_hex
from select import select
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from model import service


def _stop_stub(proc):
    # 私有 PID 命名空间的进程可能继承 SIG_IGN。避免 Popen.__exit__ 再次无限等待。
    proc.terminate()
    try:
        return proc.communicate(timeout=1)[0]
    except subprocess.TimeoutExpired:
        proc.kill()
        return proc.communicate(timeout=3)[0]


class ServiceTests(TestCase):
    def test_profile_is_offline_and_scoped(self):
        with patch.object(service, "HTTPConnection") as connect, TemporaryDirectory() as tmp:
            profile = service.check()
            self.assertEqual(profile["api"], "http://127.0.0.1:18093/v1")
            self.assertEqual(profile["context"], 8192)
            self.assertEqual(profile["max_sequences"], 2)
            self.assertEqual(profile["gpu_memory_utilization"], 0.90)
            path = Path(tmp) / "other.json"
            for edits in (dict(api="https://example.invalid"), dict(enable_thinking=True),
                          dict(context=True), dict(weights="/tmp"), dict(fallback=True), dict(extra="x")):
                path.write_text(json.dumps({**profile, **edits}))
                with self.assertRaises(ValueError):
                    service.check(path)
            with self.assertRaises(FileNotFoundError):
                service.check(path.with_suffix(".absent"))
            connect.assert_not_called()

    def test_reject_shared_ports_and_cloud_before_network(self):
        with patch.object(service, "HTTPConnection") as connect, patch.dict("os.environ", {}, clear=True) as env:
            with self.assertRaises(ValueError):
                service.probe(32000, 1)
            env["AITC_MODEL_API_KEY"] = token_hex()
            for port, timeout in ((18093, 3), (0, 3), (65536, 3), (32000, 0), (32000, float("nan"))):
                with self.assertRaises(ValueError):
                    service.probe(port, timeout)
            env["AITC_OPS_FALLBACK_BASE_URL"] = "https://example.invalid"
            with self.assertRaises(ValueError):
                service.probe(32000, 1)
            connect.assert_not_called()

    def test_standalone_stub_and_probe(self):
        here = Path(__file__).resolve()
        stub = here.parent / "fixtures/openai_stub.py"
        # 编译副本中通过原有扩展导入契约调用 main，独立源码安装另验 -m。
        cli = "import sys; sys.path.insert(0,sys.argv.pop(1)); from model.service import main; sys.exit(main())"
        python = [sys.executable, "-I", "-B", "-S"]
        env = {"AITC_MODEL_API_KEY": token_hex(), "HTTP_PROXY": "http://127.0.0.1:1"}
        with TemporaryDirectory() as tmp:
            for mode in ("normal", "missing", "wrong_list", "wrong_reply", "malformed", "length", "busy", "timeout"):
                with self.subTest(guard=mode):
                    with subprocess.Popen([*python, str(stub), "--port", "0", "--mode", mode],
                                          env=env, cwd=tmp, text=True, stdout=subprocess.PIPE) as proc:
                        try:
                            self.assertTrue(select([proc.stdout], [], [], 5)[0])
                            port = json.loads(proc.stdout.readline())["port"]
                            call = subprocess.run([*python, "-c", cli, str(here.parents[1]), "probe",
                                                   "--port", str(port), "--timeout", "1"],
                                                  cwd=tmp, env=env, text=True, capture_output=True, timeout=6)
                        finally:
                            out = _stop_stub(proc)
                    self.assertNotIn(env["AITC_MODEL_API_KEY"], out + call.stdout + call.stderr)
                    rows = [json.loads(row) for row in out.splitlines()]
                    self.assertEqual([row["path"] for row in rows],
                                     ["/v1/models"] + ([] if mode == "wrong_list" else ["/v1/chat/completions"]))
                    result = json.loads(call.stdout)
                    if mode in ("normal", "missing"):
                        self.assertEqual(call.returncode, 0, call.stderr)
                        self.assertEqual(result["status"], "ok")
                        self.assertEqual(result["finish_reason"], "stop")
                        self.assertEqual(result["request_id"], rows[-1]["call_id"])
                        self.assertEqual(result["response_id"], rows[-1]["response_id"])
                        self.assertTrue(rows[-1]["chinese"])
                        self.assertIs(rows[-1]["thinking"], False)
                        self.assertEqual(result["usage"], None if mode == "missing" else
                                         dict(prompt_tokens=11, completion_tokens=7, total_tokens=18))
                    else:
                        self.assertEqual(call.returncode, 1)
                        self.assertEqual(result, {"status": "timeout" if mode == "timeout" else "invalid_or_unavailable"})

    def test_ignored_termination_preserves_stub_receipt(self):
        script = ("import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                  "print('ready', flush=True); signal.pause()")
        with subprocess.Popen([sys.executable, "-I", "-B", "-S", "-c", script],
                              env={}, text=True, stdout=subprocess.PIPE) as proc:
            try:
                self.assertTrue(select([proc.stdout], [], [], 5)[0])
            finally:
                receipt = _stop_stub(proc)
            self.assertEqual(receipt.strip(), "ready")
            self.assertEqual(proc.returncode, -signal.SIGKILL)
