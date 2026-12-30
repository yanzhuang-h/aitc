"""每日两项预测在专用子进程依次运行，控制链只读已发布文件。"""

from __future__ import annotations

from datetime import datetime
from functools import partial
import json
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
from typing import Any, Callable

from apscheduler.schedulers.background import BackgroundScheduler

from app.paths import PROJECT_ROOT
from datahub.prediction_repository import FilePredictionRepository, publish_prediction
from infra.logging import LoggingMixin


def _launch():
    # 入口模块在正式包中可能为编译扩展，不能依赖 python -m 或重新执行服务入口。
    command = ("import sys;sys.path.insert(0,sys.argv[1]);"
               "from datahub.prediction_repository import run_daily_worker;run_daily_worker()")
    return subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", command, str(PROJECT_ROOT)],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _complete(proc, payload, timeout):
    # 发生超时或通信异常时只回收本任务创建的临时进程，不等待它自行完成预测。
    with proc:
        try:
            proc.communicate(payload, timeout=timeout)
        finally:
            if proc.poll() is None:
                proc.kill()


class PredictionScheduler(LoggingMixin):
    """生产使用文件仓库。保留可注入回调供原调度器调用方使用。"""

    def __init__(
        self,
        *,
        repository: FilePredictionRepository | None = None,
        flow_job: Callable[[], None] | None = None,
        queue_job: Callable[[], None] | None = None,
        hour: int,
        minute: int,
        scheduler_factory: Callable[..., Any] = BackgroundScheduler,
        logger: Any | None = None,
        timeout: float = 3600,
    ) -> None:
        if repository is None:
            if flow_job is None or queue_job is None:
                raise ValueError("缺少预测任务")
        elif flow_job is not None or queue_job is not None:
            raise ValueError("预测仓库和注入回调不能混用")
        self.repository = repository
        self.flow_job = flow_job
        self.queue_job = queue_job
        self.hour = hour
        self.minute = minute
        self.scheduler_factory = scheduler_factory
        self.logger = logger
        self.timeout = timeout
        self._scheduler = None
        self._worker = None
        self._state = threading.RLock()
        self._slot = threading.Lock()

    def start(self) -> None:
        with self._state:
            if self._scheduler is not None:
                return
            scheduler = self.scheduler_factory(timezone="Asia/Shanghai")
            for kind, job in (("flow", self.flow_job), ("queue", self.queue_job)):
                if self.repository is not None:
                    job = partial(self._predict, scheduler, kind)
                scheduler.add_job(
                    job, "cron", hour=self.hour, minute=self.minute,
                    misfire_grace_time=300, id=f"{kind}_prediction", replace_existing=True,
                    max_instances=1, coalesce=True,
                )
            scheduler.start()
            self._scheduler = scheduler
        self._info("预测任务调度器已启动")

    def _predict(self, scheduler, kind):
        import Flow_predict
        import Queue_predict

        # 两个 cron 各自触发。只有预测线程等待此锁，已停止的旧回调不能在重启后发布。
        now = datetime.now()
        roads = list(Flow_predict.Lambdas.intersection_list if kind == "flow" else Queue_predict.INTERSECTION_IDS)
        label = "流量" if kind == "flow" else "排队"
        with self._slot:
            path = self.repository.daily_path(kind, now)
            path.parent.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=path.parent, prefix=".prediction-") as output:
                payload = json.dumps([str(self.repository.root), output, kind, now.isoformat(), roads]).encode()
                staged = FilePredictionRepository(output).daily_path(kind, now)
                with self._state:
                    if self._scheduler is not scheduler:
                        return
                    self._info("开始生成%s预测文件", label)
                    proc = self._worker = _launch()
                try:
                    _complete(proc, payload, self.timeout)
                    with self._state:
                        if self._scheduler is not scheduler:
                            return
                        if proc.returncode:
                            raise ChildProcessError(f"{kind} 预测进程失败，退出码 {proc.returncode}")
                        publish_prediction(staged, path)
                    self._info("%s预测文件已生成: %s", label, path)
                finally:
                    with self._state:
                        self._worker = None

    def stop(self) -> None:
        with self._state:
            scheduler, self._scheduler = self._scheduler, None
            if scheduler is None:
                return
            proc = self._worker
            if proc is not None and proc.poll() is None:
                proc.kill()
        scheduler.shutdown(wait=False)
        if proc is not None:
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._warning("预测子进程尚未退出，由任务线程回收")
        self._info("预测任务调度器已停止")
