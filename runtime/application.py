"""AITC 运行应用的装配与生命周期管理。"""

from __future__ import annotations

import copy
import json
import logging
import os
import sys
import threading
import time
from functools import partial
from typing import Any

import Flow_predict
import Queue_predict
import Lambdas
from lib.Global_intersection_coordinate import coordinate
from phase_check import PeriodDispatchGuard, get_intersection_result_config, phase_check

from app.config import RuntimeSettings
from app.paths import LOGS_DIR, PROJECT_ROOT
from lib.data_ANS.experience_reader import runtime_experience_path
from control.policies import BaselineController
from safety.service import ControlSafetyEngine

from datahub import (
    ConfigService,
    ConfigSyncManager,
    LongTermMemory,
    DataQualityMonitor,
    FilePredictionRepository,
    RuntimeDataProcessor,
    ResultSender,
    ResultWarehouse,
    ShortTermMemory,
    TrafficDataHub,
    RuntimeDataIngestor,
    MemoryQueryLayer,
    RuntimeDataReceiver,
    RuntimeDataWriter,
    is_millisecond_timestamp,
)
from datahub.output_store import FileRuntimeOutputStore
from infra.logging import LoggingMixin

from .decision_pipeline import PeriodicDecisionPipeline
from .green_wave_shadow import attach_green_wave_shadow
from .http_server import HttpRuntimeServer
from .prediction_scheduler import PredictionScheduler
from .prediction_service import FlowPredictionService, QueuePredictionService
from .result_formatter import format_result
from .tcp_server import TcpRuntimeServer
from control.synergy.green_wave_service import GreenWaveDataService
from lib.control_functions.dqn_control import call_dqn_select
from lib.data_ANS.experience_runtime import ExperiencePoolScheduler


class AITCApplication(LoggingMixin):
    """协调数据服务、决策管线与配置同步的应用生命周期。"""

    def __init__(
        self,
        *,
        config_sync_manager,
        http_server,
        tcp_server,
        decision_pipeline,
        prediction_scheduler,
        decision_interval,
        enable_config_sync=False,
        enable_prediction_scheduler=True,
        experience_pool_scheduler=None,
        llm_client=None,
        llm_required=False,
        logger=None,
        datahub=None,
        experts=None,
        model_gateway=None,
    ):
        self.datahub = datahub
        self.experts = experts if experts is not None else {}
        if model_gateway is None and llm_client is not None:
            from models import as_model_gateway
            model_gateway = as_model_gateway(llm_client)
        self.model_gateway = model_gateway
        self.config_sync_manager = config_sync_manager
        self.http_server = http_server
        self.tcp_server = tcp_server
        self.decision_pipeline = decision_pipeline
        self.prediction_scheduler = prediction_scheduler
        self.experience_pool_scheduler = experience_pool_scheduler
        self.decision_interval = decision_interval
        self.enable_config_sync = enable_config_sync
        self.enable_prediction_scheduler = enable_prediction_scheduler
        self.llm_client = llm_client
        self.llm_required = llm_required
        self.logger = logger
        self._stop_event = threading.Event()
        self._decision_thread: threading.Thread | None = None
        self._heartbeat_thread: threading.Thread | None = None
        self._llm_probe: threading.Thread | None = None

    def start(self) -> None:
        self._stop_event.clear()
        if self.enable_config_sync:
            self.config_sync_manager.start()
        self.http_server.start()
        self._decision_thread = threading.Thread(target=self._run_decision_loop, daemon=True)
        self._decision_thread.start()
        if self.datahub is not None and self.datahub.controller_heartbeats.timeouts:
            self._heartbeat_thread = threading.Thread(target=self.datahub.controller_heartbeats.run,
                                                      args=(self._stop_event,), daemon=True)
            self._heartbeat_thread.start()
        self.tcp_server.start_broadcast_thread()
        if self.enable_prediction_scheduler:
            self.prediction_scheduler.start()
        if self.experience_pool_scheduler is not None:
            self.experience_pool_scheduler.start()
        if self.model_gateway is not None and self.model_gateway.enabled:
            # 即使 Agent 要求模型就绪，控制服务也不能等待探测，更不能因探测失败退出。
            if self._llm_probe is None or not self._llm_probe.is_alive():
                self._llm_probe = threading.Thread(
                    target=self._check_llm_ready, kwargs={"strict": False}, name="aitc-llm-ready", daemon=True,
                )
                try:
                    self._llm_probe.start()
                except RuntimeError:
                    self._warning("模型探测线程不可用，交通服务继续运行")
        self._info("AITC application started")

    def _check_llm_ready(self, *, strict: bool = True) -> None:
        """单独验收模型时遵守 required；控制服务的后台探测只报告故障。"""
        if self.model_gateway is None or (self.llm_required and not self.model_gateway.enabled):
            if strict and self.llm_required:
                raise RuntimeError("LLM service is required but unavailable")
            return
        from models import ModelGatewayError
        from models.usage import endpoint_id, model_label
        try:
            self.model_gateway.check_ready()
            if self._stop_event.is_set():
                return
            self._info(
                "LLM 服务已就绪: %s (model=%s)",
                endpoint_id(self.model_gateway),
                model_label(self.model_gateway.model),
            )
        except Exception as error:
            # HTTP 异常链可能包含原始地址和服务端响应，启动日志只记录故障类型。
            reason = type(error).__name__
            if self.llm_required:
                self._error("必需的模型不可用，Agent 就绪检查失败: %s", reason)
                if not strict:
                    return
                # 保留网关的可判断类型和状态码，避免入口打印底层传输异常中的私有数据。
                cause = type(error)(reason, error.status_code) if isinstance(error, ModelGatewayError) else None
                raise RuntimeError(f"LLM service is required but unavailable: {reason}") from cause
            if not self._stop_event.is_set():
                self._warning("LLM 服务不可用，Agent 相关功能将降级: %s", reason)

    def run(self) -> None:
        self.start()
        self.tcp_server.serve_forever()

    def stop(self) -> None:
        self._stop_event.set()
        if self._heartbeat_thread is not None:
            self._heartbeat_thread.join()
        if self.enable_config_sync:
            self.config_sync_manager.stop()
        if self.enable_prediction_scheduler:
            self.prediction_scheduler.stop()
        if self.experience_pool_scheduler is not None:
            self.experience_pool_scheduler.stop()
        self.http_server.stop()
        self.tcp_server.stop()
        if self._decision_thread is not None:
            self._decision_thread.join(timeout=self.decision_interval + 1)
        self._info("AITC application stopped")

    def _run_decision_loop(self) -> None:
        while not self._stop_event.is_set():
            started_at = time.monotonic()
            try:
                self.decision_pipeline.run_once()
            except Exception:
                self._error("数据处理失败", exc_info=True)
            self._stop_event.wait(max(0.0, self.decision_interval - (time.monotonic() - started_at)))


def _build_model_gateway(settings: RuntimeSettings):
    from models import (
        DeepSeekProvider, DisabledProvider, MockProvider, ModelGateway, OpenAICompatibleLLMClient, QwenProvider,
    )
    model_settings = settings.model_settings
    if model_settings.effective_provider == "disabled":
        return ModelGateway(DisabledProvider())
    if model_settings.effective_provider == "mock":
        return ModelGateway(MockProvider())
    provider_type = DeepSeekProvider if model_settings.effective_provider == "deepseek" else QwenProvider
    return ModelGateway(provider_type(OpenAICompatibleLLMClient(
        base_url=model_settings.base_url,
        model=model_settings.name,
        api_key=model_settings.api_key,
        timeout_seconds=model_settings.timeout_seconds,
        default_max_tokens=model_settings.max_tokens,
        enable_thinking=model_settings.enable_thinking,
        api_style=model_settings.effective_provider,
    )))


def _build_agents(settings, datahub, query_service, model_gateway, green_wave_service, signal_timing_tool, logger):
    """可选模块在此延迟导入，核心服务启动不依赖 Agent 或 MCP。"""
    from models.usage_log import ModelUsageLog
    from .ops_session import dev_session
    from agents.qwen_agent import QwenSignalTimingAgent, QwenToolRouterAgent, SymbolicDataAgent
    from agents.control_agent import ControlProcessAgent
    from agents.harness import AgentHarness
    from agents.experts import EVExpert, InternetExpert, RadarExpert, VideoExpert
    from agents.tools import DataQueryTools

    experts = {
        "video": VideoExpert(datahub, flow_duration_seconds=settings.flow_duration_seconds),
        "radar": RadarExpert(datahub),
        "internet": InternetExpert(datahub),
        "ev": EVExpert(datahub),
    }
    # 全局控制函数会更新共享路况，模型路由和符号查询不得调用。单口试算只供专用接口。
    data_tools = DataQueryTools(query_service, read_only=True)
    # llm_client 是旧装配属性；生产代理与启动检查均使用同一个 gateway。
    qwen_client = model_gateway if model_gateway.enabled else None
    qwen_agent = None
    qwen_tool_router_agent = None
    control_process_agent = None
    if model_gateway.enabled:
        qwen_agent = QwenSignalTimingAgent(
            qwen_client, DataQueryTools(query_service, signal_timing_tool=signal_timing_tool),
        )
        qwen_tool_router_agent = QwenToolRouterAgent(qwen_client, data_tools)
        control_process_agent = ControlProcessAgent(qwen_client, query_service=query_service, logger=logger)
    symbolic_agent = SymbolicDataAgent(data_tools)
    agent_harness = AgentHarness(
        model_usage=ModelUsageLog(LOGS_DIR / "model_usage"),
        query_service=query_service,
        signal_timing_tool=signal_timing_tool,
        symbolic_agent=symbolic_agent,
        qwen_agent=qwen_agent,
        control_process_agent=control_process_agent,
        qwen_tool_router_agent=qwen_tool_router_agent,
        green_wave_service=green_wave_service,
        logger=logger,
    )
    ops_memory, session_scope = dev_session(settings.http_host)
    return agent_harness, experts, ops_memory, session_scope


def create_application(logger=None, settings: RuntimeSettings | None = None, *, platform_bootstrap=None) -> AITCApplication:
    """装配完整运行应用：数据底座 → 决策管线 → Agent → 协议服务与调度。"""
    # 解析历史采集文件也会导入 runtime 包。仅创建应用时才需要试算工具。
    from app.core.tools import SingleIntersectionSignalTimingTool

    settings = (settings or RuntimeSettings.from_environment(optional_model=True)).validate_core()
    logging.getLogger("aitc.runtime").info("runtime_context %s", json.dumps({
        "package_directory": str(PROJECT_ROOT), "working_directory": os.getcwd(),
        "python": sys.version.split()[0], "run_mode": str(settings.run_mode),
        "online_experience_path": str(runtime_experience_path()),
        "experience_manifest_path": str(settings.experience_release.active_manifest_path),
        "exp_minute_log_enabled": settings.exp_minute_log_enabled,
        "experience_scheduler_enabled": settings.enable_experience_pool_scheduler,
        "config_sync_enabled": settings.enable_config_sync,
        "decision_interval_seconds": settings.decision_interval_seconds,
        "diagnostic_groups": ["19", "49"],
    }, separators=(",", ":")))
    # ── ① 数据底座：接收、缓存、长期仓库、聚合、查询、配置与结果收发 ──
    # 窗口缓存：各类型窗口时长使用 ShortTermMemory 的默认表（flow 600s / queue 240s / online·latest 1800s …）
    cache = ShortTermMemory()
    # 兼容日志输出（logs_data/<类别>/<日期>_<类别>.txt，保留旧系统格式）
    writer = RuntimeDataWriter(
        FileRuntimeOutputStore(settings.runtime_output_dir, exp_minute_log_enabled=settings.exp_minute_log_enabled),
        experience_manifest_path=settings.experience_release.active_manifest_path,
    )
    # 长期仓库（datahub/runtime/runtime/*.jsonl，供历史查询）
    # 逐条落 JSONL 会占用接收线程（旧实现每条记录都可能整文件重写），默认关闭。
    repository = (
        LongTermMemory(root=settings.runtime_data_dir)
        if settings.persist_runtime_data
        else None
    )
    # 溢出告警表：初始结构与 map_lambda 一致，按「路口×方向」记录最新告警
    overflow_warning_map = copy.deepcopy(Lambdas.map_lambda)
    quality_monitor = DataQualityMonitor()
    # 雷达事件表：eventType → deviceNo → 最新事件
    radar_event_map = {key: {} for key in Lambdas.radar_event_list}
    datahub = TrafficDataHub(
        cache=cache, lambdas_module=Lambdas,
        refresh_platform_detectors=True,
        overflow_warning_map=overflow_warning_map, radar_event_map=radar_event_map,
        memory_window=settings.traffic_memory.memory_window,
        event_limit=settings.traffic_memory.datahub_event_limit,
        heartbeat_timeouts=settings.traffic_memory.road_heartbeat_timeouts, logger=logger,
    )
    receiver = RuntimeDataReceiver(cache=cache, writer=writer, repository=repository, lambdas_module=datahub.lambdas, overflow_warning_map=overflow_warning_map, radar_event_map=radar_event_map, logger=logger, quality_monitor=quality_monitor, datahub=datahub)
    ingestor = RuntimeDataIngestor(receiver)
    config_service = ConfigService()
    warehouse = ResultWarehouse()
    query_service = MemoryQueryLayer(short_term_memory=cache, result_warehouse=warehouse, config_service=config_service, long_term_memory=repository, quality_monitor=quality_monitor, datahub=datahub)
    sender = ResultSender(writer=writer, logger=logger, select_frame=PeriodDispatchGuard(warehouse.flow_permission).select_frame)
    prediction_repository = FilePredictionRepository(root=settings.prediction_data_dir)
    flow_predictor = FlowPredictionService(Flow_predict, prediction_repository)
    queue_predictor = QueuePredictionService(Queue_predict, prediction_repository)
    control_processor = RuntimeDataProcessor(cache, datahub.lambdas, datahub=datahub)
    green_wave_service = GreenWaveDataService(logger=logger)
    signal_timing_tool = SingleIntersectionSignalTimingTool()
    # ── ② 只有整包装配才导入可选组件；回放不触发模型或会话初始化。 ──
    model_gateway, agent_harness, experts, ops_memory, session_scope = None, None, {}, None, None
    if not settings.core_only:
        log = logger or logging.getLogger("aitc.runtime")
        try:
            from models import DisabledProvider, ModelGateway
            try:
                model_gateway = _build_model_gateway(settings)
            except Exception as error:
                log.warning("模型网关初始化失败，关闭模型连接: %s", type(error).__name__)
                model_gateway = ModelGateway(DisabledProvider())
            agent_harness, experts, ops_memory, session_scope = _build_agents(
                settings, datahub, query_service, model_gateway, green_wave_service, signal_timing_tool, logger,
            )
        except Exception as error:
            # 仅隔离可选依赖的导入/构造，不屏蔽接收、控制、校验或发送模块的错误。
            log.warning("智能体初始化失败，相关接口暂停，交通服务独立运行: %s", type(error).__name__)
            model_gateway = None
    qwen_client = model_gateway if model_gateway is not None and model_gateway.enabled else None
    # 显式要求就绪的网关若构造失败，单独验收仍需报告失败。后台启动不等待它。
    required = (not settings.core_only and settings.llm_required and settings.llm_enabled
                and settings.model_provider != "disabled")
    # ── ③ 服务与调度：HTTP / TCP 服务、周期决策管线、预测与经验池调度 ──
    http_server = HttpRuntimeServer(
        host=settings.http_host, port=settings.http_port, ingestor=ingestor, config_service=config_service,
        query_service=query_service, agent_harness=agent_harness, green_wave_service=green_wave_service,
        signal_timing_tool=signal_timing_tool, ops_memory=ops_memory, session_scope=session_scope, logger=logger,
    )
    tcp_server = TcpRuntimeServer(host=settings.tcp_host, port=settings.tcp_port, buffer_size=settings.tcp_buffer_size, ingestor=ingestor, result_warehouse=warehouse, result_sender=sender, send_interval=settings.result_send_interval_seconds, logger=logger)
    control_policy = BaselineController(selector=call_dqn_select, coordinator=coordinate)
    safety_engine = ControlSafetyEngine(
        config_supplier=get_intersection_result_config, phase_check=phase_check,
        fallback_loader=control_policy.fallback_legacy, logger=logger,
    )
    pipeline = PeriodicDecisionPipeline(
        cache=cache, data_processor=control_processor, lambdas_module=datahub.lambdas,
        writer=writer, result_warehouse=warehouse, flow_predictor=flow_predictor,
        queue_predictor=queue_predictor, control_policy=control_policy,
        phase_check=phase_check,
        select_data_to_send=partial(format_result, lambdas_module=datahub.lambdas),
        is_millisecond_timestamp=is_millisecond_timestamp,
        overflow_warning_map=overflow_warning_map, radar_event_map=radar_event_map,
        flow_duration_seconds=settings.flow_duration_seconds, logger=logger,
        control_snapshot_enabled=settings.control_snapshot_enabled,
        control_snapshot_dir=settings.control_snapshot_dir, datahub=datahub,
        safety_engine=safety_engine,
        green_wave_shadow=attach_green_wave_shadow(settings, datahub),
    )
    # 实例独享。配置保存只触发预检；没有受托发布时不改变原有控制范围。
    from .registration import RoadAdmission
    admission = pipeline.admission = RoadAdmission(datahub.lambdas, warehouse)
    admission.restore(bootstrap=platform_bootstrap)
    admission.recheck()
    with admission.activate():
        if admission.active is not None:
            pipeline._current_cross_info()
    sender.frame_allowed = admission.before_send
    sender.dispatch_current = admission.dispatch_current
    config_service.registration_changed = admission.recheck
    sender.select_frame = admission.select_with(sender.select_frame)
    sync = ConfigSyncManager()
    for key in ("controller_timetable", "intersection_result"):
        task = sync.tasks.get(key)
        if task is not None:
            task.registration_changed = admission.recheck
            if key == "controller_timetable":
                task.platform_scope = admission.compilation_scope
    prediction_scheduler = PredictionScheduler(
        repository=prediction_repository, hour=settings.prediction_hour,
        minute=settings.prediction_minute, logger=logger,
    )
    experience_pool_scheduler = (
        ExperiencePoolScheduler(
            logger=logger, release_settings=settings.experience_release,
            log_dir=settings.runtime_output_dir, production=settings.run_mode == "production",
        )
        if settings.enable_experience_pool_scheduler
        else None
    )
    return AITCApplication(config_sync_manager=sync, http_server=http_server, tcp_server=tcp_server, decision_pipeline=pipeline, prediction_scheduler=prediction_scheduler, experience_pool_scheduler=experience_pool_scheduler, decision_interval=settings.decision_interval_seconds, enable_config_sync=settings.enable_config_sync, enable_prediction_scheduler=settings.enable_prediction_scheduler, llm_client=qwen_client, llm_required=required, logger=logger, datahub=datahub, experts=experts, model_gateway=model_gateway)
