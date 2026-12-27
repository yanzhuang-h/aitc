"""隔离故障演练。只使用本测试创建的回环端点、子进程与合成报文。

Agent 进程停住或 Qwen 请求仍在等待时，必须先收新输入、入仓并收到整批许可帧，
才能释放故障。输入与发送时限沿用 phase5_probe。模型使用真实 HTTP 客户端的 8 秒
读取预算，启动/停止分别最多等待 30/10 秒，故障超过观察期、漏帧、混批均失败。
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from multiprocessing import get_context
import os
from pathlib import Path
from secrets import token_hex
import signal
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
import unittest


def _child(channel, service_token, core_token, core_port, model_port):
    """spawn，避免从 Core 复制应用和内存结果。控制管道只存在于本夹具。"""
    from agents.ops_memory import OpsMemory
    from agents.plan_bridge import PlanBackend
    from agents.plan_service import PlanService
    from models import as_model_gateway
    from models.openai_compatible import OpenAICompatibleLLMClient

    os.environ["no_proxy"] = "127.0.0.1"
    gateway = as_model_gateway(OpenAICompatibleLLMClient(
        base_url=f"http://127.0.0.1:{model_port}/v1", model="Qwen-fixture", max_retries=0,
    ))
    with TemporaryDirectory() as directory, closing(OpsMemory(Path(directory) / "agent.db", ttl_seconds=600)) as memory:
        try:
            PlanService(sessions={service_token: None}, memory=memory)
        except ValueError:
            channel.send("init_failed")
        else:
            raise AssertionError("缺少可信后端时启动成功")
        assert channel.recv() == "start"
        backend = PlanBackend(port=core_port, token=core_token, timeout=3.0)
        app = PlanService(sessions={service_token: backend}, memory=memory, gateway=gateway).start()
        try:
            assert "runtime.application" not in sys.modules
            channel.send(app.address)
            assert channel.recv() == "exit"
        finally:
            app.stop()


class _Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            return self.send_error(404)
        self.rfile.read(int(self.headers["Content-Length"]))
        entered, release, done = self.server.gate
        entered.set()
        try:
            if release.wait(15) and self.server.unavailable:
                self.send_response(503)
                self.end_headers()
        finally:
            done.set()


@contextmanager
def _held_model():
    with ThreadingHTTPServer(("127.0.0.1", 0), _Model) as server:
        worker = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join(1)


def _query(address, token, body, submitted):
    with closing(HTTPConnection(*address, timeout=16)) as connection:
        connection.request("POST", "/api/agent/query", json.dumps(body),
                           {"Content-Type": "application/json", "Authorization": "Bearer " + token})
        submitted.set()
        response = connection.getresponse()
        assert response.status == 200, response.status
        return json.load(response)


@unittest.skipUnless(hasattr(signal, "SIGSTOP"), "需要可暂停独立子进程的 POSIX 测试宿主")
class IndependentControlTests(unittest.TestCase):
    def test_faults_do_not_gate_receive_decide_or_broadcast(self):
        from agents.ops_backend import ReadScope
        from agents.plan_bridge import PlanBridge
        from tools.phase5_probe import ROAD, _stamp, isolated_core, round_trip

        rows, token, secret = [], token_hex(32), token_hex(32)
        ctx = get_context("spawn")
        parent, child = ctx.Pipe()
        with isolated_core() as (app, client), _held_model() as model, parent, child:
            grants = {secret: ReadScope("fixture", "r1", {ROAD: "示例"}, {"query_latest_plan"})}
            bridge = PlanBridge(app.http_server.query_service, grants=grants, port=0, max_clients=4)
            bridge.start()
            agent = ctx.Process(target=_child, args=(child, token, secret, bridge.port, model.server_port))

            def cycle(fault):
                start = _stamp()
                row = round_trip(app, client, len(rows))
                events = row["at_ms"]
                self.assertLessEqual(start, events["tcp"])
                self.assertLessEqual(events["http"], events["published"])
                self.assertLessEqual(events["published"], events["received"])
                self.assertLessEqual(events["received"], _stamp())
                self.assertNotIn(row["batch_id"], [v["batch_id"] for v in rows])
                rows.append(dict(fault=fault, barrier=start, **row))
                return row["batch_id"]

            try:
                cycle("agent_absent")
                agent.start()
                self.assertTrue(parent.poll(30))
                self.assertEqual(parent.recv(), "init_failed")
                cycle("agent_init_failed")
                rows[-1]["release"] = _stamp()
                parent.send("start")
                self.assertTrue(parent.poll(30))
                address = parent.recv()
                direct = {"intent": "query_latest_plan", "cross_id": ROAD}
                with ThreadPoolExecutor(max_workers=1) as pool:
                    # 只暂停本测试 spawn 出的子进程。确认内核已暂停，排除请求仍在执行。
                    os.kill(agent.pid, signal.SIGSTOP)
                    try:
                        timeout = monotonic() + 3
                        while monotonic() < timeout:
                            pid, status = os.waitpid(agent.pid, os.WUNTRACED | os.WNOHANG)
                            if pid:
                                self.assertTrue(os.WIFSTOPPED(status))
                                break
                            sleep(0.01)
                        else:
                            self.fail("子进程未进入暂停状态")
                        posted = Event()
                        response = pool.submit(_query, address, token, direct, posted)
                        self.assertTrue(posted.wait(3))
                        batch = cycle("agent_stopped")
                        self.assertFalse(response.done())
                        rows[-1]["release"] = _stamp()
                    finally:
                        os.kill(agent.pid, signal.SIGCONT)
                    self.assertEqual(response.result(10)["data"]["batch_id"], batch)

                    for err in ("ModelUnavailableError", "ModelTimeoutError"):
                        model.gate = entered, release, done = (Event(), Event(), Event())
                        model.unavailable = err == "ModelUnavailableError"
                        request = {"request_text": f"{ROAD} 最新生成的方案"}
                        response = pool.submit(_query, address, token, request, Event())
                        try:
                            self.assertTrue(entered.wait(5))
                            batch = cycle(err)
                            self.assertFalse(response.done())
                            self.assertFalse(done.is_set())
                            if not model.unavailable:
                                response.result(12)  # 直到 Agent 的真实网络超时，模型侧都不返回
                            rows[-1]["release"] = _stamp()
                        finally:
                            release.set()
                        self.assertTrue(done.wait(3))
                        reply = response.result(5)
                        self.assertEqual(reply["data"]["status"], "clarify")
                        trace = reply["meta"]["trace"]
                        self.assertEqual(trace["model_usage"]["network_attempts"], 1)
                        self.assertFalse(any(s["name"] == "tool" for s in trace["steps"]))
                        event, = (s for s in trace["steps"] if s["name"] == "model.select")
                        self.assertEqual(event["error"], err)
                        rows[-1].update(query_trace_id=trace["query_trace_id"], model_ms=event["elapsed_ms"])
                        self.assertEqual(_query(address, token, direct, Event())["data"]["batch_id"], batch)
                parent.send("exit")
                agent.join(10)
                self.assertEqual(agent.exitcode, 0)
                cycle("agent_exited")
            finally:
                if agent.pid and agent.is_alive():
                    agent.kill()
                    agent.join(3)
                bridge.stop()
        if __name__ == "__main__":
            print(json.dumps({"core_pid": os.getpid(), "agent_pid": agent.pid, "rows": rows}))


if __name__ == "__main__":
    unittest.main()
