"""AITC 服务启动入口。

main() 内完成三件事：配置日志、装配应用、接住 SIGINT 和 SIGTERM 优雅退出；
其余逻辑都在 runtime/ 的编排层内。import 本模块不会产生装配副作用。
"""

import logging
import logging.handlers
import signal
import sys


def setup_logging():
    """运行日志写入每日轮转的 server.log，前台终端显示简要日志。

    挂在 root 上：其余模块的命名 logger 会把日志冒泡到 root，
    因此这里一次配置即全局生效。
    """
    logger = logging.getLogger()
    logger.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(name)s - %(message)s")
    from app.run_history import log_handler
    handlers = [log_handler()]
    if sys.stderr.isatty():
        console = logging.StreamHandler()
        console.addFilter(lambda record: not getattr(record, "aitc_decision_trace", False))
        handlers.append(console)
    for handler in handlers:
        handler.setLevel(logging.INFO)
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    return logger


def main():
    """配置日志、装配应用并进入服务循环（由 TCP 监听阻塞）。"""
    logger = setup_logging()
    from runtime import create_application

    # 装配完整应用（数据底座 + 决策管线 + Agent + 协议服务）
    application = create_application(logger)

    def stop_server(_signal, _frame):
        """停机回调：在主线程内优雅停止整个应用。"""
        logger.info("Stopping server...")
        application.stop()

    # 注册信号处理函数，控制台中断与部署脚本的 TERM 共用同一退出逻辑
    signal.signal(signal.SIGINT, stop_server)
    signal.signal(signal.SIGTERM, stop_server)
    from app import run_history
    run_history.record()
    try:
        application.run()
    finally:
        run_history.record(stopped=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        logging.getLogger(__name__).exception("AITC 服务异常退出")
        raise SystemExit(1) from None
