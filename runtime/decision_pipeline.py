"""周期决策编排。

本模块负责连接数据底座、遗留聚合适配层和既有算法，不修改任何算法实现。
"""

from __future__ import annotations

import copy
import json
import logging
import os
import threading
from app.config_store import read_lock, current_id
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from typing import Any, Callable

from app.paths import LOGS_DIR
from uuid import uuid4

from control.policies import BaselineController
from datahub.classifier import DataKind
from datahub.service import TrafficDataHub
from infra.logging import LoggingMixin, decision_batch_id, plan_fingerprint
from lib.control_functions.types import IntersectionControlRequest
from lib.instance_roads import road_group
from lib.cross_info_functions import CROSS_INFO_PATH
from lib.data_ANS.experience_reader import load_json_cached
from lib import decision_materials
from lib.data_ANS.lane_policy import LANE_COUNT
from lib.intersection_strategy import uses_platform_phase_timing, supports_online_experience_growth
from lib.platform_flow_coverage import flow_observed_until, sensor_layout_digest
from phase_check import select_flow_frame
from .tracing import DecisionTrace, emit_batch_input, trace_stage, trace_value
from datahub.runtime_processor import RuntimeDataProcessor
from .input_diagnostics import summarize_input_timebases


class PeriodicDecisionPipeline(LoggingMixin):
    """执行一次从实时窗口到下发结果仓库的完整决策流程。"""

    def __init__(
        self,
        *,
        cache: Any,
        data_processor: Any,
        lambdas_module: Any,
        writer: Any,
        result_warehouse: Any,
        flow_predictor: Any,
        queue_predictor: Any,
        dqn_select: Callable[[IntersectionControlRequest], tuple[Any, Any, Any, Any]] | None = None,
        coordinate: Callable[..., dict[str, Any]] | None = None,
        phase_check: Callable[[dict[str, Any]], tuple[dict[str, Any], dict[str, Any]]],
        select_data_to_send: Callable[..., dict[str, Any]],
        is_millisecond_timestamp: Callable[[Any], bool],
        overflow_warning_map: dict[str, Any],
        radar_event_map: dict[str, Any],
        flow_duration_seconds: int,
        worker_count: int = 30,
        logger: Any | None = None,
        control_snapshot_enabled: bool = False,
        # 占位默认：生产路径由装配层注入 settings.control_snapshot_dir（AITC_CONTROL_SNAPSHOT_DIR）
        control_snapshot_dir: str | os.PathLike = LOGS_DIR / "control_snapshots",
        control_policy: BaselineController | None = None,
        datahub: TrafficDataHub | None = None,
        safety_engine: Any | None = None,
        green_wave_shadow=None,
    ) -> None:
        if control_policy is not None:
            if dqn_select is not None or coordinate is not None:
                raise ValueError("provide control_policy or legacy callbacks, not both")
        else:
            if dqn_select is None or coordinate is None:
                raise ValueError("legacy callbacks require both dqn_select and coordinate")
            control_policy = BaselineController(selector=dqn_select, coordinator=coordinate)
        self.cache = cache
        if datahub is not None and cache is not datahub.cache:
            raise ValueError("pipeline cache must be the DataHub cache")
        self.datahub = datahub
        self.admission = None
        self.safety_engine = safety_engine
        self.green_wave_shadow = green_wave_shadow
        self.data_processor = data_processor
        self.lambdas = lambdas_module
        self.writer = writer
        self.result_warehouse = result_warehouse
        self.flow_predictor = flow_predictor
        self.queue_predictor = queue_predictor
        self.control_policy = control_policy
        self.dqn_select = control_policy.select_legacy
        self.coordinate = control_policy.coordinate_legacy
        self.phase_check = phase_check
        self.select_data_to_send = select_data_to_send
        self.is_millisecond_timestamp = is_millisecond_timestamp
        self.overflow_warning_map = overflow_warning_map
        self.radar_event_map = radar_event_map
        self.flow_duration_seconds = flow_duration_seconds
        self.worker_count = worker_count
        self.logger = logger
        self.control_snapshot_enabled = control_snapshot_enabled
        self.control_snapshot_dir = os.fspath(control_snapshot_dir)
        # 映射切换、上批许可撤回和本批发布须按同一顺序完成。收数、发送与查询不取此锁。
        self._batch_lock = threading.RLock()
        self.last_coordinate_set = copy.deepcopy(self.lambdas.map_lambda)
        if self.datahub is not None and self.datahub.refresh_platform_detectors:
            self._current_cross_info()

    def _current_cross_info(self):
        with self._batch_lock, read_lock():
            return self._refresh_cross_info()

    def _refresh_cross_info(self):
        try:
            source = load_json_cached(CROSS_INFO_PATH)
        except (OSError, ValueError, TypeError) as error:
            self._warning("flow_coverage_config_unavailable %s", error)
            source = None
        if self.datahub is None or not self.datahub.refresh_platform_detectors:
            return source or {}
        registration = self.admission.active if self.admission else None
        roads = (registration.registry.active_platform_ids if registration is not None
                 else {r for r in self.lambdas.intersection_list if uses_platform_phase_timing(r)})
        before = self.datahub.detector_status
        active, changed = self.datahub.apply_detector_layout(source, roads, registration=registration)
        if before and changed:
            self.result_warehouse.withdraw_changed_layouts(changed)
        if before != self.datahub.detector_status:
            self._info("platform_detector_layout batch_id=%s status=%s changed_roads=%s",
                       decision_batch_id.get(), self.datahub.detector_status, sorted(changed) if before else [])
        for road in changed:
            if registration is not None and road not in roads:
                self.last_coordinate_set.pop(road, None)
            else:
                self.last_coordinate_set[road] = {}
        return active

    def run_once(self) -> list[dict[str, Any]]:
        """聚合当前窗口数据，执行路口决策并更新结果仓库。"""
        with decision_materials.freeze_materials(), self._batch_lock, read_lock():
            if self.admission is None:
                return self._run_locked()
            with self.admission.activate():
                if self.admission.active is not None:
                    self._refresh_cross_info()
                return self._run_locked()

    def _run_locked(self):
        batch_id = uuid4().hex
        if self.admission is not None and self.admission.active is not None:
            registration = self.admission.active
            self._info("aitc.registration batch_id=%s publication_revision=%s platform_roads=%s issues=%s",
                       batch_id, registration.registry.revision, len(registration.registry.active_platform_ids),
                       dict(registration.issues))
        if revision := current_id():
            from app.run_history import experience_id
            self._info("aitc.config_batch batch_id=%s config_snapshot_id=%s experience_id=%s context_id=%s",
                       batch_id, revision, experience_id() or "unknown", decision_materials.current_id(revision))
        traces = {
            road: DecisionTrace(batch_id=batch_id, intersection_id=road,
                                control_policy=type(self.control_policy).__name__)
            for road in self.lambdas.intersection_list
        }
        batch_token = decision_batch_id.set(batch_id)
        try:
            with trace_stage(traces.values(), "aggregation_and_workers"):
                current_result, online_map, overflow_map, extend_map = self._process_data(traces=traces)
            return self._finalize_batch(current_result, online_map, overflow_map, extend_map, traces)
        except Exception as error:
            for trace in traces.values():
                trace.status = "batch_failed"
                trace.record_error(trace.failed_stage, error)
            raise
        finally:
            decision_batch_id.reset(batch_token)
            logger = self.logger if self.logger is not None else logging.getLogger("aitc.decision.trace")
            finished_ns = time.perf_counter_ns()
            for trace in traces.values():
                trace.emit(logger, finished_ns=finished_ns)

    def _finalize_batch(self, current_result, online_map, overflow_map, extend_map, traces):
        # 线程异常或捕获后只返回空模板的单口，不能拖垮同批其他口，也不能复用旧许可。
        failed = {road for road, trace in traces.items() if trace.errors and uses_platform_phase_timing(road)}
        if failed:
            self.result_warehouse.withdraw_platform(failed)
            for road in failed:
                current_result.pop(road, None)
                self.last_coordinate_set[road] = {}
                trace = traces[road]
                trace.status = "withheld"
                trace.publication_target = None
                trace.flow_dispatch = {"mode": "withheld", "reason": "platform_worker_failed"}
                trace.fallback_reason.append("platform_worker_failed")
        action = {
            intersection_id: result["result_action"]
            for intersection_id, result in current_result.items()
        }
        fallback_action = copy.deepcopy(action) if self.safety_engine is not None else None
        stream = self.datahub.coordination_inputs if self.datahub is not None else None
        batch = None
        if stream is not None:
            try:
                batch = stream.begin(decision_batch_id.get(), int(time.time() * 1000), extend_map)
            except Exception as error:
                self._warning("corridor_input_failed batch_id=%s error=%s", decision_batch_id.get(), type(error).__name__)
        if len(current_result) + len(failed) == len(self.lambdas.intersection_list):
            with trace_stage(traces.values(), "control_snapshot_write"):
                self._save_control_input_snapshot(
                    action, self.last_coordinate_set, online_map, overflow_map, extend_map
                )
            with trace_stage(traces.values(), "coordination"):
                action = self.coordinate(
                    action,
                    self.last_coordinate_set,
                    online_map,
                    overflow_map,
                    **({"corridor_batch": batch} if batch is not None else {}),
                )
        flow_permissions = {}
        for road in current_result:
            if uses_platform_phase_timing(road):
                permission = self.last_coordinate_set.get(road, {}).get("flow_dispatch")
                if permission is None:
                    permission = {"mode": "withheld", "reason": "flow_program_not_verified"}
                if permission["mode"] in ("observed_flow", "phase_service", "configured"):
                    permission = {**permission, "flow_layout_sha256": self.last_coordinate_set[road]["flow_layout_sha256"]}
                if permission["mode"] == "withheld":
                    traces[road].flow_dispatch = permission
                    traces[road].status = "withheld"
                    traces[road].fallback_reason.append(permission["reason"])
                    traces[road].publication_target = None
                    action.pop(road, None)
                    if fallback_action is not None:
                        fallback_action.pop(road, None)
                else:
                    flow_permissions[road] = permission
        with trace_stage(traces.values(), "safety"):
            if self.safety_engine is not None:
                # 协调遗漏的路口也必须进入安全门，不能沿用未检查的候选或旧仓库数据。
                action = {road: action.get(road) for road in current_result if traces[road].status != "withheld"}
                configured_roads = {road for road, permission in flow_permissions.items()
                                    if permission["mode"] == "configured"}
                finalize_kwargs = {"fallback_plans": fallback_action}
                if configured_roads:
                    finalize_kwargs["configured_roads"] = configured_roads
                action, result_check_report = self.safety_engine.finalize(action, **finalize_kwargs)
            else:
                action, result_check_report = self.phase_check(action)
        for road, trace in traces.items():
            trace.capture_plan(action.get(road), final=True)
            report = result_check_report.get(road)
            trace.safety_report = trace_value(report) if report is not None else None
            if report is not None and report.get("fallback_source") is not None:
                trace.fallback_reason.extend(f"safety:{reason}" for reason in report.get("fallback_reason") or [])
        with trace_stage(traces.values(), "phase_report_write"):
            self.writer.write_phase_check(result_check_report)

        results_to_send = []
        with trace_stage(traces.values(), "format"):
            for intersection_id, result in current_result.items():
                trace = traces[intersection_id]
                if trace.status == "withheld":
                    continue
                result["result_action"] = action[intersection_id]
                permission = flow_permissions.get(intersection_id)
                if permission and permission["mode"] in ("observed_flow", "configured"):
                    permission["checked_greens"] = list(action[intersection_id][:len(permission["phases"])])
                payload = self.select_data_to_send(
                    intersection_id, action[intersection_id],
                    result["traffic_vector"], result["model_info_list"],
                    **({"flow_permission": permission} if permission and action[intersection_id][0] == 0 else {}),
                )
                additional = payload.get("additional") if isinstance(payload, dict) else None
                tl_logic = additional.get("tlLogic") if isinstance(additional, dict) else None
                if intersection_id in flow_permissions:
                    try:
                        selected_plan, validated = select_flow_frame(intersection_id, tl_logic or {}, permission, time.time())
                        if selected_plan is not tl_logic:
                            tl_logic = selected_plan
                            payload["additional"]["tlLogic"] = tl_logic
                            flow_permissions[intersection_id] = validated
                            trace.fallback_reason.append("phase_service_expired_baseline")
                            result["result_action"][:len(validated["phases"])] = validated["checked_greens"]
                            trace.capture_plan(result["result_action"], final=True)
                        # Trace 赋值会复制字典，必须在补齐 checked_greens 和同批重验后再保存。
                        trace.flow_dispatch = flow_permissions[intersection_id]
                    except (KeyError, TypeError, ValueError, NotImplementedError) as error:
                        trace.status = "withheld"
                        trace.flow_dispatch = {**flow_permissions[intersection_id], "mode": "withheld", "reason": str(error)}
                        trace.publication_target = None
                        trace.fallback_reason.append(str(error))
                        trace.capture_plan(None, final=True)
                        del flow_permissions[intersection_id]
                        continue
                results_to_send.append(payload)
                model_info = payload.get("modelInfo") if isinstance(payload, dict) else None
                if isinstance(model_info, dict) and "score" in model_info:
                    trace.model_score_usage = "display_only"
                if isinstance(tl_logic, dict):
                    traces[intersection_id].formatted_plan = trace_value(tl_logic)
                    traces[intersection_id].plan_sha256 = plan_fingerprint(tl_logic)
        with trace_stage(traces.values(), "publish"):
            if self.admission is None:
                self.result_warehouse.replace(results_to_send, batch_id=decision_batch_id.get(),
                                              flow_permissions=flow_permissions)
            else:
                self.admission.commit_batch(results_to_send, flow_permissions, decision_batch_id.get(), traces)
        for trace in traces.values():
            if trace.status != "withheld":
                trace.status = "published"
        if batch is not None:
            # 结果已入仓，旁路只读本批快照。旁路异常不得将已发布批次标为失败。
            try:
                stream.publish(batch)
                if self.green_wave_shadow is not None and self.green_wave_shadow.stream is stream:
                    self.green_wave_shadow.review(batch, traces, self.logger)
            except Exception as error:
                self._warning("corridor_review_failed batch_id=%s error=%s", batch.batch_id, type(error).__name__)
        return results_to_send

    def _save_control_input_snapshot(self, action, coordinate_set, online_map, overflow_map, extend_map):
        if not self.control_snapshot_enabled:
            return None
        os.makedirs(self.control_snapshot_dir, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S") + f"_{time.time_ns() % 1_000_000:06d}"
        target = os.path.join(self.control_snapshot_dir, f"control_{stamp}.json")
        temp = target + ".tmp"
        payload = {
            "schema_version": 1,
            "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "coordinate_input": copy.deepcopy(action),
            "coordinate_map_set": copy.deepcopy(coordinate_set),
            "online_map": copy.deepcopy(online_map),
            "overflow_map": copy.deepcopy(overflow_map),
            "extend_map": copy.deepcopy(extend_map),
        }
        with open(temp, "w", encoding="utf-8") as file:
            json.dump(payload, file, ensure_ascii=False, default=str)
        os.replace(temp, target)
        self._info("Saved control input snapshot: %s", target)
        return target

    def _process_data(self, *, traces=None) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
        if self.datahub is not None:
            self.datahub.clear_expired()
        else:
            self.cache.clear_expired()
        observed_lanes = {road: {} for road in self.lambdas.intersection_list if uses_platform_phase_timing(road)}
        cross_info = self._current_cross_info() if observed_lanes else {}
        recent_data = self.data_processor.snapshot()
        source = {"snapshot": recent_data} if isinstance(self.data_processor, RuntimeDataProcessor) else {}
        recent_flow_data = recent_data["flow"]
        recent_queue_data = recent_data["queue"]
        recent_stage_data = recent_data["stage"]
        recent_extend_data = recent_data["extend"]
        recent_radar_data = recent_data["radar"]
        recent_boyan_data = recent_data["boyan"]

        self._info("extend_data_cache size: %s", self.cache.size(DataKind.EXTEND))
        evidence = None
        if traces and source:
            # 空批跳过聚合，仍要能区分已检查的空窗口和历史记录缺证。
            cutoff_ms = int(recent_data["cutoff"] * 1000)
            evidence = {
                "primary": {"cutoff_ms": cutoff_ms, "window_seconds": self.cache.windows[DataKind.FLOW]},
                "secondary": {"cutoff_ms": cutoff_ms, "window_seconds": self.flow_duration_seconds},
            }
        intersection_flow, flow_map, intersection_flow_duration2 = self._build_flow_data(
            recent_flow_data, observed_lanes, evidence, **source
        )
        if evidence is not None:
            for road, trace in traces.items():
                trace.flow_evidence = {
                    name: {
                        "cutoff_ms": window.get("cutoff_ms"), "window_seconds": window.get("window_seconds"),
                        "event_window_applied": supports_online_experience_growth(road),
                        **window.get("roads", {}).get(road, {"ids": [], "unidentified": 0, "accepted": 0}),
                    } for name, window in evidence.items()
                }
        observations, movement_times = {}, {}
        if observed_lanes:
            window = self.cache.windows[DataKind.FLOW]
            for road, passages in observed_lanes.items():
                movement_times[road] = {}
                observations[road] = flow_observed_until(passages, window, cross_info.get(road, {}), LANE_COUNT,
                                                        movement_timestamps=movement_times[road])
            self.result_warehouse.withdraw_unobserved(observations, time.time())
        result_queue_length, queue_map = self._build_queue_data(recent_queue_data, **source)
        stage_map = self._build_optional_data(recent_stage_data, self.data_processor.stage, **source)
        extend_map = self._build_optional_data(recent_extend_data, self.data_processor.extend, **source)
        boyan_map = self._build_optional_data(recent_boyan_data, self.data_processor.boyan, **source)
        radar_map = self._build_optional_data(recent_radar_data, self.data_processor.radar, **source)

        current_flow_prediction = self.flow_predictor.get_current_flow_prediction()
        current_queue_prediction = self.queue_predictor.get_current_queue_prediction()
        if traces:
            logger = self.logger if self.logger is not None else logging.getLogger("aitc.decision.trace")
            batch_id = next(iter(traces.values())).batch_id
            emit_batch_input(logger, batch_id,
                             input_timebase=summarize_input_timebases(
                                 recent_data.get("flow_received"), recent_extend_data,
                                 getattr(self.lambdas, "location_to_intersection_lambda", {}),
                             ),
                             previous_coordinate=self.last_coordinate_set,
                             predicted_flow=current_flow_prediction,
                             predicted_queue=current_queue_prediction)
            for trace in traces.values():
                trace.input_context_batch_id = batch_id
        online_map = self.data_processor.online(**source)
        overflow_map = self.data_processor.radar_event(
            self.radar_event_map,
            self.overflow_warning_map,
        )

        result_map = copy.deepcopy(self.lambdas.map_lambda)
        new_coordinate_set = copy.deepcopy(self.lambdas.map_lambda)
        with ThreadPoolExecutor(max_workers=self.worker_count) as executor:
            futures = [
                (intersection_id, executor.submit(
                    copy_context().run, self._process_single_intersection,
                    intersection_id,
                    intersection_flow,
                    result_queue_length,
                    flow_map,
                    queue_map,
                    stage_map,
                    intersection_flow_duration2,
                    current_flow_prediction,
                    current_queue_prediction,
                    extend_map,
                    online_map,
                    overflow_map,
                    radar_map,
                    boyan_map,
                    trace=traces[intersection_id] if traces is not None else None,
                ))
                for intersection_id in self.lambdas.intersection_list
            ]
            for submitted_id, future in futures:
                try:
                    intersection_id, result, coordinate_map = future.result()
                    result_map[intersection_id] = result
                    new_coordinate_set[intersection_id] = coordinate_map
                except Exception as error:
                    if traces is not None:
                        traces[submitted_id].record_error("worker", error)
                        traces[submitted_id].fallback_reason.append("legacy:worker_failed")
                    self._error("Error processing intersection data: %s", error, exc_info=True)

        heartbeat_monitor = getattr(self.datahub, "controller_heartbeats", None)
        heartbeats = heartbeat_monitor.snapshot() if heartbeat_monitor and heartbeat_monitor.timeouts else {}
        for road, until in observations.items():
            current = new_coordinate_set[road]
            current.pop("recent_flow_experience", None)
            heartbeat = heartbeats.get(road, {})
            current["movement_last_passage"] = movement_times[road]
            current.pop("heartbeat_valid_until", None)
            if heartbeat.get("status") not in ("overdue", "waiting"):
                if heartbeat.get("status") == "receiving":
                    current["heartbeat_valid_until"] = heartbeat["last_heartbeat_received_at"] + heartbeat["timeout_seconds"]
                current["flow_window_seconds"] = window
                previous = self.last_coordinate_set.get(road, {}).get("recent_flow_experience")
                if previous:
                    current["recent_flow_experience"] = previous
            else:
                current.pop("flow_window_seconds", None)
            current.pop("flow_dispatch", None)
            current["flow_observed_until"] = until
            current["flow_layout_sha256"] = sensor_layout_digest(cross_info.get(road, {}))
        self.last_coordinate_set = new_coordinate_set
        return result_map, online_map, overflow_map, extend_map

    def _build_flow_data(self, recent_flow_data: list[dict[str, Any]], observed_lanes, evidence=None, **source):
        if not recent_flow_data:
            intersection_flow = copy.deepcopy(self.lambdas.intersection_flow_lambda)
            return (
                intersection_flow,
                copy.deepcopy(self.lambdas.map_lambda),
                copy.deepcopy(intersection_flow),
            )

        primary = {"evidence": evidence["primary"]} if evidence is not None else {}
        secondary = {"evidence": evidence["secondary"]} if evidence is not None else {}
        intersection_flow, flow_map = self.data_processor.flow(
            observed_lanes=observed_lanes, **primary, **source
        )
        intersection_flow_duration2, _ = self.data_processor.flow_duration(
            self.flow_duration_seconds, **secondary, **source
        )
        end_time = recent_flow_data[0].get("ts")
        if self.is_millisecond_timestamp(end_time):
            self.writer.write_flow_prediction(
                self.flow_predictor.flow_pre_json_gen(
                    intersection_flow,
                    intersection_flow_duration2,
                    end_time,
                )
            )
        else:
            self._warning("Flow data has no valid ts; skipped flow prediction output")
        return intersection_flow, flow_map, intersection_flow_duration2

    def _build_queue_data(self, recent_queue_data: list[dict[str, Any]], **source):
        if not recent_queue_data:
            return (
                copy.deepcopy(self.lambdas.max_lengths_lambda),
                copy.deepcopy(self.lambdas.map_lambda),
            )

        result_queue_length, queue_map = self.data_processor.queue(**source)
        start_time = recent_queue_data[0].get("start_time")
        if self.is_millisecond_timestamp(start_time):
            self.writer.write_queue_prediction(
                self.queue_predictor.queue_pre_json_gen(result_queue_length, start_time)
            )
        else:
            self._warning("Queue data has no valid start_time; skipped queue prediction output")
        return result_queue_length, queue_map

    def _build_optional_data(self, recent_data: list[Any], processor: Callable[..., Any], **source):
        if recent_data:
            return processor(**source)
        return copy.deepcopy(self.lambdas.map_lambda)

    def _process_single_intersection(
        self,
        intersection_id: str,
        intersection_flow: dict[str, Any],
        result_queue_length: dict[str, Any],
        flow_map: dict[str, Any],
        queue_map: dict[str, Any],
        stage_map: dict[str, Any],
        intersection_flow_duration2: dict[str, Any],
        current_flow_prediction: dict[str, Any],
        current_queue_prediction: dict[str, Any],
        extend_map: dict[str, Any],
        online_map: dict[str, Any],
        overflow_map: dict[str, Any],
        radar_map: dict[str, Any],
        boyan_map: dict[str, Any],
        *, trace: DecisionTrace | None = None,
    ) -> tuple[str, dict[str, Any], dict[str, Any]]:
        result = copy.deepcopy(self.lambdas.intersection_result_lambda)
        traffic_vector = intersection_flow[intersection_id]
        coordinate_map: dict[str, Any] = {}
        stage = "input"
        try:
            request = IntersectionControlRequest(
                cross_id=intersection_id,
                current_time=time.time(),
                traffic_vector=list(traffic_vector),
                queue_vector=result_queue_length[intersection_id],
                traffic_vector_duration2=intersection_flow_duration2[intersection_id],
                flow_map=dict(flow_map[intersection_id]),
                queue_map=dict(queue_map[intersection_id]),
                stage_map=dict(stage_map[intersection_id]),
                previous_coordinate=self.last_coordinate_set,
                predicted_flow=current_flow_prediction,
                predicted_queue=current_queue_prediction,
                extend_map=dict(extend_map[intersection_id]),
                overflow_map=dict(overflow_map[intersection_id]),
                radar_map=dict(radar_map[intersection_id]),
                boyan_map=dict(boyan_map[intersection_id]),
            )
            snapshot = self.datahub.capture(request) if self.datahub is not None else None
            if trace is not None:
                trace.capture_input(
                    request, snapshot, has_datahub=self.datahub is not None,
                    full=road_group(intersection_id) is not None or uses_platform_phase_timing(intersection_id),
                )
            stage = "control"
            if trace is not None:
                trace.route = ["control_policy"]
            with trace_stage([trace] if trace is not None else [], "control"):
                selection = self.dqn_select(request)
            result_action, coordinate_map, model_info_list, exp_list = selection
            if trace is not None:
                trace.capture_plan(result_action)
            stage = "experience_write"
            with trace_stage([trace] if trace is not None else [], "experience_write"):
                self.writer.write_experience(exp_list, intersection_id)
            result["result_action"] = result_action
            result["traffic_vector"] = traffic_vector
            result["model_info_list"] = model_info_list
            self._debug("Intersection %s process result: %s", intersection_id, result)
        except Exception as error:
            if trace is not None:
                trace.record_error(stage, error)
                trace.fallback_reason.append(f"legacy:{stage}_failed")
            self._error("Error getting dqn_%s result: %s", intersection_id, error, exc_info=True)
        return intersection_id, result, coordinate_map
