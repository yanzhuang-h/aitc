"""独立 Core 入口。可选回环只读桥独立装配。"""
import argparse
import logging
import os
import signal
import threading


def start_read_bridge(app, *, port, road, name=None):
    """只挂接宿主的查询服务。导入、绑定、授权失败均留在旁路线程。"""
    stopping = threading.Event()

    def adapter():
        try:
            # 业务监听可能尚未 bind；不能让旁路先占业务端口。
            if port in (app.tcp_server.port, app.http_server.port) or not port:
                raise ValueError("试点需要独立的回环端口")
            from agents.observation_queries import GENERATED
            from agents.ops_backend import ReadScope
            from agents.plan_bridge import PlanBridge

            scope = ReadScope("live-core", "v1", {road: name or road}, {GENERATED})
            token = os.environ["AITC_CORE_READ_KEY"]
            bridge = PlanBridge(app.http_server.query_service, grants={token: scope}, port=port)
            if stopping.is_set():
                return
            bridge.start()
            try:
                logging.info("只读 MCP 就绪，回环端口 %d", bridge.port)
                stopping.wait()
            finally:
                bridge.stop()
        except Exception:
            logging.warning("只读 MCP 不可用，Core 继续运行")

    worker = threading.Thread(target=adapter, name="core-plan-read", daemon=True)
    try:
        worker.start()
    except RuntimeError:
        logging.warning("只读进程内适配器未启动")

    def close():
        stopping.set()
        if worker.is_alive():
            worker.join(2.2)

    return close


def serve(app, *, port=None, road=None, name=None):
    app.start()
    close = None
    try:
        if port is not None:
            close = start_read_bridge(app, port=port, road=road, name=name)
        app.tcp_server.serve_forever()
    finally:
        if close:
            close()
        app.stop()


def main():
    from app import run_history
    from app.config import RuntimeSettings
    from runtime.application import create_application
    from Server_AITC import setup_logging

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, help="可选 MCP 回环端口")
    parser.add_argument("--road", help="授权单口编号")
    parser.add_argument("--name", help="该路口显示名称")
    args = parser.parse_args()
    app = create_application(setup_logging(), settings=RuntimeSettings.from_environment(core_only=True))
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: app.tcp_server.stop())
    run_history.record()
    try:
        serve(app, **vars(args))
    finally:
        run_history.record(stopped=True)


if __name__ == "__main__":
    main()
