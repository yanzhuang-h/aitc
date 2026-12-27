"""唯一运行交通状态入口；保留旧时间窗口，新增按路口的有界查询与轮次历史。"""

from __future__ import annotations

import copy
import threading
import time
from collections import deque
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, NamedTuple

from pydantic import TypeAdapter, ValidationError

from app.config import DEFAULT_DATAHUB_EVENT_LIMIT, DEFAULT_MEMORY_WINDOW
from infra.logging import LoggingMixin
from lib.control_functions.types import IntersectionControlRequest

from .classifier import ClassifiedData, DataKind, DataSource, classify_data
from .coordination_input import CorridorInputs
from .contracts import CONTRACTS, validate_contract
from .controller_heartbeat import ControllerHeartbeatMonitor
from .memory.short_term import ShortTermMemory, detector_id
from .traffic_adapters import snapshot_from_legacy
from .traffic_schemas import RawTrafficEvent, TrafficDataView, TrafficSnapshot, TrafficSource


SOURCE_KINDS: dict[TrafficSource, frozenset[DataKind]] = {
    "video": frozenset((DataKind.FLOW, DataKind.QUEUE, DataKind.STAGE,
                        DataKind.EXTEND, DataKind.OVERFLOW_WARNING)),
    "radar": frozenset((DataKind.RADAR, DataKind.RADAR_EVENT, DataKind.BOYAN)),
    "internet": frozenset((DataKind.ONLINE, DataKind.LATEST)),
    "ev": frozenset(),
}


class DetectorBinding(NamedTuple):
    detector: int
    road: str | None
    revision: object | None


class TrafficDataHub(LoggingMixin):
    """接入和查询共享状态；所有 V2 输入/输出复制，旧缓存仍使用原报文。

    ingest 是严格 V2 边界，ingest_classified 是不新增过滤的生产兼容入口。
    capture 保存真正送入选择器的状态，不重新实现任何聚合算法。
    """

    def __init__(
        self, *, cache: ShortTermMemory | None = None,
        lambdas_module: Any | None = None,
        refresh_platform_detectors: bool = False,
        overflow_warning_map: dict[str, Any] | None = None,
        radar_event_map: dict[str, Any] | None = None,
        memory_window: int = DEFAULT_MEMORY_WINDOW,
        event_limit: int = DEFAULT_DATAHUB_EVENT_LIMIT,
        heartbeat_timeouts: dict[str, int] | None = None,
        logger: Any | None = None,
    ) -> None:
        for name, value in (("memory_window", memory_window), ("event_limit", event_limit)):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        self.cache = cache if cache is not None else ShortTermMemory()
        # 运行实例单独持有可切换的映射，不修改模块全局值、其他应用或历史回放。
        self.lambdas = SimpleNamespace(**vars(lambdas_module)) if refresh_platform_detectors else lambdas_module
        self.refresh_platform_detectors = refresh_platform_detectors
        self.detector_status = {}
        self._detector_source = None
        self._registration = None
        self._active_cross = {}
        self._layout_hashes = {}
        self._detector_revisions = {}
        self.overflow_warning_map = overflow_warning_map
        self.radar_event_map = radar_event_map
        self.coordination_inputs: CorridorInputs | None = None
        self.memory_window = memory_window
        self.event_limit = event_limit
        self.controller_heartbeats = ControllerHeartbeatMonitor(heartbeat_timeouts or {}, logger)
        self.logger = logger
        self._lock = threading.RLock()
        self._ingest_lock = threading.Lock()
        self._last_received_at: dict[DataKind, float] = {}
        self._events: dict[str | None, deque[RawTrafficEvent]] = {}
        self._history: dict[str, deque[TrafficSnapshot]] = {}
        self._snapshot_issues: dict[str | None, str] = {}
        self._event_issues: dict[str | None, tuple[str, float]] = {}
        self._truncated_until: dict[str | None, float] = {}
        self._next_event_cleanup = 0.0
        known_ids = self._get_lambdas_attr("intersection_list", None)
        self._known_ids = set(known_ids) if known_ids is not None else None
        # 一个互联网路段可服务多个路口，方向为 None 的关联也不能丢弃。
        self._rid_intersections: dict[Any, list[str]] = {}
        for intersection_id, roads in self._get_lambdas_attr("intersection_to_rid_lambda", {}).items():
            for rid, _direction in roads:
                ids = self._rid_intersections.setdefault(rid, [])
                resolved = self._canonical_id(intersection_id)
                if resolved is not None and resolved not in ids:
                    ids.append(resolved)

    def apply_detector_layout(self, source, roads, *, registration=None):
        """启动与批次开始时由唯一的决策循环调用。接收期间只读当前索引。"""
        from lib.platform_flow_coverage import sensor_layout_digest
        from lib.platform_registration import platform_detectors
        from lib.fine_turn_reference import reference_signature

        switching = registration is not None and registration is not self._registration
        if not switching and source is self._detector_source and self.detector_status:
            return self._active_cross, set()

        current = self.lambdas.location_to_intersection_lambda
        membership = set()
        if switching:
            registry = registration.registry
            routes = registration.templates["location_to_intersection_lambda"]
            issues = {r: registry.records[r].detector_issue for r in roads if registry.records[r].detector_issue}
            membership = set(registry.active_ids) ^ self._known_ids
            # 两个批次之间撤销又恢复，编号和设备相同也要清掉上一代活动输入。
            previous = self._registration.epochs if self._registration else {}
            membership.update(r for r, epoch in registration.epochs.items() if previous.get(r) is not epoch)
        else:
            routes, issues = platform_detectors(roads, source or {}, current, self.lambdas.aibi_to_xinkongji)
            registry = getattr(self.lambdas, "road_registry", None)
            if registry is not None:
                registry = registry.with_layout(routes, issues)
        for road in roads - (source or {}).keys():
            issues[road] = "invalid_cross_info"
        active = {road: source[road] for road in roads - issues.keys()}
        hashes = {road: sensor_layout_digest(config) for road, config in active.items()}
        changed = {road for road in roads if not self.detector_status
                   or hashes.get(road) != self._layout_hashes.get(road)}
        changed.update(membership)
        invalidated = {key for mapping in (current, routes) for key, (road, _) in mapping.items()
                       if road in changed}
        # 首次装配发生在开放接收入口之前。后续只重置受影响的活动窗口，保留历史记录。
        with self._ingest_lock, self._lock:
            if switching:
                self._registration = registration
                self.lambdas.__dict__.update(registration.templates)
                self._known_ids = set(registry.active_ids)
                if membership:
                    self.cache.discard_controllers(membership)
            if self.detector_status and changed:
                self.cache.discard_detectors(invalidated)
                for road in changed:
                    if self.overflow_warning_map is not None:
                        if road in membership and road not in self._known_ids:
                            self.overflow_warning_map.pop(road, None)
                        else:
                            self.overflow_warning_map[road] = {}
                # 显式 Cross_id 优先于设备归属，旧设备事件也可能位于其他路口或未解析队列。
                kinds = (DataKind.FLOW, DataKind.QUEUE, DataKind.OVERFLOW_WARNING)
                for road, events in self._events.items():
                    keep = (event for event in events
                            if not (road in membership and event.kind in (DataKind.STAGE, DataKind.EXTEND))
                            and (event.kind not in kinds or
                                 (road not in changed and detector_id(event.payload) not in invalidated)))
                    self._events[road] = deque(keep, maxlen=self.event_limit)
            # 只为变化的设备换代。即使落盘期间发生 A → B → A，旧记录也不能重入活动窗口。
            self._detector_revisions = {
                key: object() if key in invalidated else self._detector_revisions.get(key)
                for key in routes
            }
            if registry is not None:
                self.lambdas.road_registry = registry
            self.lambdas.location_to_intersection_lambda = routes
            self.lambdas.platform_cross_info = active
            self._detector_source = source
            self._active_cross = active
            self._layout_hashes = hashes
            self.detector_status = {
                "status": "read_error" if source is None else "partial" if issues else "active",
                "active_roads": len(active),
                "active_layout_sha256": reference_signature(hashes),
                "issues": issues if source is not None else {},
                "unregistered_roads": sorted((source or {}).keys() - self._known_ids
                                              - self.lambdas.aibi_to_xinkongji.keys()),
                "registration_requires_restart": registration is None,
                **({"publication_revision": registry.revision,
                    "registration_issues": dict(registration.issues)} if registration else {}),
            }
        return active, changed

    @contextmanager
    def detector_snapshot(self):
        """与事件查询共用刷新锁。路由、车道表整份替换，保留同一版引用供锁外聚合。"""
        with self._lock:
            yield copy.copy(self.lambdas) if self.refresh_platform_detectors else self.lambdas

    def watch_tongzhou_corridor(self, roads, *, max_feedback_age_seconds):
        """显式选择本次通州试点的有序路口。默认不采集协调输入。"""
        from lib.intersection_strategy import uses_platform_phase_timing

        if not isinstance(roads, (tuple, list)):
            raise ValueError("请提供走廊的有序路口列表")
        roads = tuple(roads)
        if any(not isinstance(road, str) or not uses_platform_phase_timing(road) for road in roads):
            raise ValueError("试点路口须使用通州平台配时链")
        stream = CorridorInputs(roads, max_feedback_age_seconds, self.memory_window)
        self.coordination_inputs = stream
        return stream

    def ingest(self, event: RawTrafficEvent) -> None:
        """校验信封及分类一致性，失败时不写入任何运行状态。"""
        validated = RawTrafficEvent.model_validate(event).model_copy(deep=True)
        classified = classify_data(validated.payload, validated.source)
        if classified.kind != validated.kind:
            raise ValueError("event.kind does not match legacy payload classification")
        validated.quality_issues = list(dict.fromkeys([
            *validated.quality_issues,
            *validate_contract(classified.kind, classified.item, classified.source),
        ]))
        with self._ingest_lock:
            prepared = self._prepare_events(validated)
            # 原窗口只从队首清理，严格入口不能向同一类型倒序插入接收时间。
            if validated.received_at > time.time():
                raise ValueError("received_at must not be in the future")
            if validated.received_at < self._last_received_at.get(validated.kind, -1):
                raise ValueError("received_at must be nondecreasing within each data kind")
            self._update_runtime_state(classified, timestamp=validated.received_at)
            self._last_received_at[validated.kind] = validated.received_at
            self._record_events(prepared)

    def detector_at_receipt(self, data) -> DetectorBinding | None:
        """落盘前记录归属和代数。写文件、存仓均在锁外执行。"""
        detector = detector_id(data)
        if detector is None:
            return None
        with self._ingest_lock:
            location = self._get_lambdas_attr("location_to_intersection_lambda", {}).get(detector)
            return DetectorBinding(detector, str(location[0]) if location else None,
                                   self._detector_revisions.get(detector))

    def ingest_classified(self, classified: ClassifiedData, *, binding: DetectorBinding | None = None) -> None:
        """保留旧准入规则。跨越绑定变更的在途报文仅留存历史，不进入新窗口。"""
        with self._ingest_lock:
            if (binding is not None and classified.kind in (DataKind.FLOW, DataKind.QUEUE, DataKind.OVERFLOW_WARNING)
                    and self._detector_revisions.get(binding.detector) is not binding.revision):
                return
            self._update_runtime_state(classified)
            received_at = time.time()
            self._last_received_at[classified.kind] = max(
                received_at, self._last_received_at.get(classified.kind, -1),
            )
            event = RawTrafficEvent(
                kind=classified.kind, source=classified.source, received_at=received_at,
                payload=classified.item,
                quality_issues=validate_contract(classified.kind, classified.item, classified.source),
            )
            try:
                prepared = self._prepare_events(event)
            except RecursionError as error:
                # 深层 vendor 报文可以被旧缓存接收，却超过 Python 复制深度。
                issue = f"event_capture_failed: {type(error).__name__}"
                expiry = received_at + self.cache.windows.get(classified.kind, 600)
                with self._lock:
                    for intersection_id in self._event_ids(event):
                        previous = self._event_issues.get(intersection_id)
                        self._event_issues[intersection_id] = (
                            issue, max(expiry, previous[1]) if previous else expiry,
                        )
                self._warning("DataHub event capture failed: %s", error)
                return
            self._record_events(prepared)
            if self.controller_heartbeats.timeouts and classified.kind in (DataKind.HEARTBEAT, DataKind.STAGE, DataKind.EXTEND):
                for stored in prepared:
                    self.controller_heartbeats.record(stored)

    def capture(self, request: IntersectionControlRequest) -> TrafficSnapshot | None:
        """选择器运行前保存单路口输入；严格契约不通过则记录质量问题。"""
        partition = request.cross_id if isinstance(request.cross_id, str) else None
        if self._known_ids is not None and partition not in self._known_ids:
            with self._lock:
                self._snapshot_issues[None] = "snapshot_intersection_unresolved"
            self._warning("DataHub snapshot intersection is unknown: %s", request.cross_id)
            return None
        try:
            snapshot = snapshot_from_legacy(request)
            returned = copy.deepcopy(snapshot)
        except (ValidationError, RecursionError) as error:
            reason = "snapshot_validation_failed" if isinstance(error, ValidationError) else "snapshot_capture_failed"
            issue = f"{reason}: {type(error).__name__}: {error}"
            with self._lock:
                self._snapshot_issues[partition] = issue
            self._warning("DataHub snapshot capture failed for %s: %s", request.cross_id, error)
            return None
        with self._lock:
            self._history.setdefault(snapshot.cross_id, deque(maxlen=self.memory_window)).append(snapshot)
            self._snapshot_issues.pop(snapshot.cross_id, None)
        return returned

    def latest(self, intersection_id: str) -> TrafficSnapshot | None:
        intersection_id = self._validated_id(intersection_id)
        with self._lock:
            history = self._history.get(intersection_id)
            return copy.deepcopy(history[-1]) if history else None

    def history(self, intersection_id: str, limit: int | None = None) -> list[TrafficSnapshot]:
        """按最旧到最新返回最近 N 轮，包含当前轮；limit 取末尾若干轮。"""
        intersection_id = self._validated_id(intersection_id)
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError("limit must be a nonnegative integer")
        with self._lock:
            snapshots = list(self._history.get(intersection_id, ()))
            if limit is not None:
                snapshots = snapshots[-limit:] if limit else []
            return copy.deepcopy(snapshots)

    def clear_expired(self) -> None:
        """决策轮清理原缓存，并释放全部过期事件分区。"""
        self.cache.clear_expired()
        with self._lock:
            self._clear_expired_events(time.time(), force=True)

    def query(
        self, intersection_id: str | None, source: TrafficSource | None = None,
        *, transport: DataSource | None = None, kind: DataKind | None = None,
        include_snapshot: bool = True,
    ) -> TrafficDataView:
        """读取当前事件窗口和完整决策上下文；None 查询未关联事件。"""
        if intersection_id is not None:
            intersection_id = self._validated_id(intersection_id)
        if type(include_snapshot) is not bool:
            raise ValueError("include_snapshot must be a boolean")
        source = TypeAdapter(TrafficSource | None).validate_python(source, strict=True)
        if transport is not None:
            transport = DataSource(transport)
        if kind is not None:
            kind = DataKind(kind)
        now = time.time()
        with self._lock:
            self._clear_expired_events(now)
            self._prune_events(intersection_id, now)
            events = [event for event in self._events.get(intersection_id, ())
                      if (source is None or event.kind in SOURCE_KINDS[source])
                      and (transport is None or event.source == transport)
                      and (kind is None or event.kind == kind)]
            history = self._history.get(intersection_id)
            snapshot = history[-1] if history and include_snapshot else None
            missing = []
            if not events:
                missing.append("events")
            if snapshot is None and include_snapshot:
                missing.append("snapshot")
            kinds = {event.kind for event in events}
            if source == "video":
                missing.extend(k.value for k in (DataKind.FLOW, DataKind.QUEUE) if k not in kinds)
            elif source == "radar" and not kinds.intersection((DataKind.RADAR, DataKind.BOYAN)):
                missing.append("radar_observation")
            elif source == "internet" and DataKind.ONLINE not in kinds:
                missing.append("online")
            elif source == "ev":
                missing.append("ev")
            issues = [issue for event in events for issue in event.quality_issues]
            if intersection_id in self._event_issues:
                missing.append("event_capture")
                issues.append(self._event_issues[intersection_id][0])
            for event in events:
                contract = CONTRACTS.get(event.kind)
                if contract is not None:
                    missing.extend(f"{event.kind.value}.{field}" for field in contract.required_fields
                                   if event.payload.get(field) is None)
            if intersection_id in self._snapshot_issues:
                missing.append("snapshot_current_round")
                issues.append(self._snapshot_issues[intersection_id])
            truncated = now <= self._truncated_until.get(intersection_id, -1)
            if truncated:
                issues.append("event_window_truncated")
            return TrafficDataView(
                intersection_id=intersection_id, source=source, transport=transport,
                events=copy.deepcopy(events), snapshot=copy.deepcopy(snapshot),
                missing_fields=list(dict.fromkeys(missing)),
                quality_issues=list(dict.fromkeys(issues)), truncated=truncated,
            )

    def _event_ids(self, event: RawTrafficEvent) -> list[str | None]:
        ids = ([self._canonical_id(event.intersection_id)] if event.intersection_id is not None
               else self._intersection_ids(event))
        if self._known_ids is not None:
            ids = [intersection_id for intersection_id in ids if intersection_id in self._known_ids]
        return ids or [None]

    def _prepare_events(self, event: RawTrafficEvent) -> list[RawTrafficEvent]:
        prepared = []
        for intersection_id in self._event_ids(event):
            stored = event.model_copy(deep=True, update={"intersection_id": intersection_id})
            if intersection_id is None:
                stored.quality_issues.append("intersection_unresolved")
            prepared.append(stored)
        return prepared

    def _record_events(self, prepared: list[RawTrafficEvent]) -> None:
        now = time.time()
        with self._lock:
            self._clear_expired_events(now)
            for stored in prepared:
                intersection_id = stored.intersection_id
                events = self._events.setdefault(intersection_id, deque(maxlen=self.event_limit))
                if len(events) == self.event_limit:
                    self._prune_events(intersection_id, now)
                    events = self._events.setdefault(intersection_id, deque(maxlen=self.event_limit))
                if len(events) == self.event_limit:
                    dropped = events[0]
                    expiry = dropped.received_at + self.cache.windows.get(dropped.kind, 600)
                    self._truncated_until[intersection_id] = max(
                        expiry, self._truncated_until.get(intersection_id, -1),
                    )
                events.append(stored)

    def _clear_expired_events(self, now: float, *, force: bool = False) -> None:
        if force or now >= self._next_event_cleanup:
            for intersection_id in set(self._events) | set(self._truncated_until) | set(self._event_issues):
                self._prune_events(intersection_id, now)
            self._next_event_cleanup = now + 30

    def _prune_events(self, intersection_id: str | None, now: float) -> None:
        events = self._events.get(intersection_id)
        if events is not None:
            active = [event for event in events
                      if now - event.received_at <= self.cache.windows.get(event.kind, 600)]
            events.clear()
            events.extend(active)
            if not events:
                self._events.pop(intersection_id, None)
        if now > self._truncated_until.get(intersection_id, -1):
            self._truncated_until.pop(intersection_id, None)
        issue = self._event_issues.get(intersection_id)
        if issue is not None and now > issue[1]:
            self._event_issues.pop(intersection_id, None)

    @staticmethod
    def _validated_id(intersection_id: str) -> str:
        if not isinstance(intersection_id, str) or not intersection_id.strip():
            raise ValueError("intersection_id must be a nonempty string")
        return intersection_id

    def _canonical_id(self, value: Any) -> str | None:
        if value is None or not str(value).strip():
            return None
        value = str(value)
        aliases = self._get_lambdas_attr("aibi_to_xinkongji", {})
        return str(aliases.get(value, value))

    def _intersection_ids(self, event: RawTrafficEvent) -> list[str | None]:
        return self.resolve_intersection_ids(event.kind,event.payload)

    def resolve_intersection_ids(self, kind: DataKind, data: dict) -> list[str | None]:
        """按当前平台映射解析原始报文归属，供入库及只读归档查证复用。"""
        for key in ("Cross_id", "CrossId", "cross_id", "intersection_id"):
            resolved = self._canonical_id(data.get(key))
            if resolved is not None:
                return [resolved]
        if kind == DataKind.ONLINE:
            return self._lookup(self._rid_intersections, data.get("rid")) or []
        if kind == DataKind.LATEST:
            resolved = self._canonical_id(data.get("inter_id"))
            # inter_id 通常为地图节点，不能凭名称视为信控路口。
            return [resolved] if resolved in self._get_lambdas_attr("intersection_list", []) else []
        if kind in (DataKind.RADAR, DataKind.RADAR_EVENT):
            location = self._lookup(self._get_lambdas_attr("device_to_location", {}), data.get("deviceNo"))
        elif kind == DataKind.BOYAN:
            location = self._lookup(self._get_lambdas_attr("boyan_device_to_location", {}), data.get("deviceId"))
        else:
            location = self._get_lambdas_attr("location_to_intersection_lambda", {}).get(detector_id(data))
        return [self._canonical_id(location[0])] if location else []

    @staticmethod
    def _lookup(mapping: dict[Any, Any], key: Any) -> Any:
        # 旧链路在未配置映射时可忽略异构标识；质量索引不能新增 TypeError。
        try:
            return mapping.get(key)
        except TypeError:
            return None

    def _update_runtime_state(self, classified: ClassifiedData, timestamp: float | None = None) -> None:
        """从接收器移入的旧准入逻辑；不按质量或新路口索引过滤。"""
        data = classified.item

        if classified.kind == DataKind.FLOW:
            self.cache.add(DataKind.FLOW, data, timestamp=timestamp)
        elif classified.kind == DataKind.QUEUE:
            self.cache.add(DataKind.QUEUE, data, timestamp=timestamp)
        elif classified.kind == DataKind.STAGE:
            self.cache.add(DataKind.STAGE, data, timestamp=timestamp)
        elif classified.kind == DataKind.HEARTBEAT:
            self._debug("Heartbeat data")
        elif classified.kind == DataKind.ONLINE:
            if self._contains("online_data_map_lambda", data.get("rid")):
                self.cache.add(DataKind.ONLINE, data, timestamp=timestamp)
        elif classified.kind == DataKind.LATEST:
            if self._contains("latest_data_map_lambda", data.get("inter_id")):
                self.cache.add(DataKind.LATEST, data, timestamp=timestamp)
        elif classified.kind == DataKind.EXTEND:
            if self._contains("intersection_list", data.get("CrossId")):
                self.cache.add(DataKind.EXTEND, data, timestamp=timestamp)
        elif classified.kind == DataKind.OVERFLOW_WARNING:
            self._handle_overflow_warning(data)
        elif classified.kind == DataKind.RADAR:
            device_no = data.get("deviceNo")
            if self._contains("device_to_location", device_no):
                self.cache.add(DataKind.RADAR, data, timestamp=timestamp)
            self._debug(f"Processed radar data from device: {device_no}")
        elif classified.kind == DataKind.RADAR_EVENT:
            self._handle_radar_event(data)
        elif classified.kind == DataKind.BOYAN:
            device_id = data.get("deviceId")
            if self._contains("boyan_device_to_location", device_id):
                self.cache.add(DataKind.BOYAN, data, timestamp=timestamp)
        elif classified.source == DataSource.HTTP:
            self._warning("Received non-radar data in radar HTTP handler")
        else:
            self._info("Historical data")

    def _handle_overflow_warning(self, data: dict[str, Any]) -> None:
        self._debug("Overflow warning data")
        try:
            ddbh = int(data.get("jtll_ddbh"))
        except (TypeError, ValueError):
            self._warning(f"Invalid overflow warning ddbh: {data.get('jtll_ddbh')}")
            return
        self._debug("Overflow warning for ddbh: %s", ddbh)
        location_map = self._get_lambdas_attr("location_to_intersection_lambda", {})
        if ddbh not in location_map or self.overflow_warning_map is None:
            return
        intersection_id, direction = location_map[ddbh]
        self._debug("Intersection ID: %s, Direction: %s", intersection_id, direction)
        self.overflow_warning_map[intersection_id][direction] = data

    def _handle_radar_event(self, data: dict[str, Any]) -> None:
        type_value = data.get("eventType")
        device_no = data.get("deviceNo")
        radar_event_list = self._get_lambdas_attr("radar_event_list", [])
        if (type_value in radar_event_list
            and self._contains("device_to_location", device_no)
            and self.radar_event_map is not None):
            self.radar_event_map[type_value][device_no] = data
        self._debug(f"Processed radar event from device: {device_no}")

    def _contains(self, attr_name: str, key: Any) -> bool:
        value = self._get_lambdas_attr(attr_name, None)
        return value is not None and key in value

    def _get_lambdas_attr(self, attr_name: str, default: Any) -> Any:
        return getattr(self.lambdas, attr_name, default) if self.lambdas is not None else default
