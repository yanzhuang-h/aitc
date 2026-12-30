"""AITC 运行期编排组件。"""

from .decision_pipeline import PeriodicDecisionPipeline
from .http_server import HttpRuntimeServer
from .prediction_scheduler import PredictionScheduler
from .prediction_service import FlowPredictionService, PredictionStore, QueuePredictionService
from .result_formatter import format_result
from .tcp_server import TcpRuntimeServer

__all__ = ["AITCApplication", "FlowPredictionService", "HttpRuntimeServer", "PeriodicDecisionPipeline", "PredictionScheduler", "PredictionStore", "QueuePredictionService", "TcpRuntimeServer", "create_application", "format_result"]


def __getattr__(name):
    """回放和采集解析不需要装配完整应用，原有两个应用入口按需加载。"""
    if name in {"AITCApplication", "create_application"}:
        from . import application
        return getattr(application, name)
    raise AttributeError(name)
