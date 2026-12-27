"""离线重建本段 INPUT 的代次边界。仅消费已验日包，不修改登记、授权或在线缓存。"""
from collections import Counter
import json

from app import config_store, paths
from datahub.classifier import DataKind, classify_data
from datahub.memory.short_term import detector_id
from tools.daily_sources import _id


def _keys(identity, base, roads, at):
    """复用 Core 的按口授权键和检测器摘要。单独升级发布版本号不会清掉全部路口。"""
    from lib.platform_flow_coverage import sensor_layout_digest
    from runtime.registration import RoadAdmission, road_fingerprint

    if not _id(identity):
        raise ValueError("配置引用缺失")
    folder = paths.CONFIG_ROOT.parents[1] / identity / "files"

    def read(name):
        path = folder / name
        if path.resolve() != path:
            raise ValueError("预热配置路径异常")
        return json.loads(path.read_bytes())

    cross = read("lib/cross_info.json")
    publication = None
    strict = set()
    if (folder / config_store.PUBLICATION).exists():
        record = read(config_store.PUBLICATION)
        if record["schema"] != 1:
            raise ValueError("接管版本未知")
        params = record["publication"]
        inherited = set(params.pop("inherited_strict", ()))
        publication = RoadAdmission._publication(**params)
        strict = ((roads - base) | publication.strict_ids | inherited) & roads
    if strict:
        programs, table, bounds = (read(k) for k in ("lib/road_info.json", config_store.CONTROLLER,
                                                     "intersection_result_config.json"))
    # 本口布局不变时，邻口的检测器冲突与恢复也可能导致缓存断代。
    # 只核查生效范围内的竞争，存量路口不被未准入的新口抢占。
    eligible = set(base)
    if publication:
        if publication.controls is not None:
            eligible = set(publication.controls)
        elif publication.dedicated_source:
            eligible.update(cross)
        eligible.difference_update(publication.revoked)
    owners = {}
    for road in eligible | set(base):
        layout = cross.get(road)
        cameras = layout.get("jtll_ddbh") if isinstance(layout, dict) else None
        if isinstance(cameras, dict):
            for camera in cameras:
                if str(camera).isdecimal():
                    owners.setdefault(int(camera), set()).add(road)
    conflicts = set()
    for group in owners.values():
        if len(group) > 1:
            conflicts.update(group - base)
            if len(group & base) > 1:
                conflicts.update(group & base)
    keys = {}
    for road in roads:
        allowed = road in base
        key = (None, None, False, False)
        if publication:
            if publication.controls is not None:
                allowed = road in publication.controls
            elif publication.dedicated_source:
                allowed = True
            allowed &= road not in publication.revoked
            allowed &= publication.expires_at is None or at < publication.expires_at
            key = publication.key(road)
            if road in strict:
                key = (*key, road_fingerprint(road, cross, programs, table, bounds))
        keys[road] = (key if allowed else None, (sensor_layout_digest(cross.get(road)), road in conflicts))
    return keys


class WarmupFilter:
    """与 DataHub 一致，换代清检测器和灯态，单独换布局只清检测器。"""

    def __init__(self, app, versions, first):
        self.detectors = {}
        self.controllers = {}
        self.dropped = Counter()
        self.gaps = set()
        self.cutoffs = {}
        self.excluded = 0
        self.first = first
        if not versions:
            return
        pipeline = app.decision_pipeline
        base = pipeline.admission.base.active_platform_ids
        registry = pipeline.lambdas.road_registry
        roads = registry.active_platform_ids
        previous = None
        refresh = first
        # 未形成决策的中间修订也能撤销权限。下一有效批次是最早可证实的新窗口。
        boundary = first
        for index in range(len(versions) - 1, -1, -1):
            point = versions[index]
            if point["activated"] is not None:
                boundary = point["activated"]
            until = first if index == len(versions) - 1 else versions[index + 1]["at"]
            try:
                keys = _keys(point["config_id"], base, roads, until)
            except (TypeError, ValueError, AttributeError, OSError, KeyError, OverflowError):
                self.gaps.add("预热缺少可核实的同期授权或配置，无法证明平台口跨段输入连续")
                keys = {}
            if previous is not None:
                for road in roads:
                    prior, layout = keys.get(road, (None, None))
                    current, changed = previous.get(road, (None, None))
                    membership = prior != current or road not in keys or road not in previous
                    if membership:
                        self.controllers.setdefault(road, refresh)
                    if membership or layout != changed:
                        self.cutoffs.setdefault(road, refresh)
            previous, refresh = keys, boundary
        for detector, (owner, _) in registry.detector_routes.items():
            road = registry.aliases.get(str(owner), str(owner))
            if road in self.cutoffs:
                self.detectors[detector] = (road, self.cutoffs[road])

    def accept(self, record):
        if (not self.cutoffs or record.source != "tcp" or
                (record.received_at > self.first and not record.timestamp_basis.startswith("inferred:"))):
            return True
        kind = classify_data(record.payload, record.source).kind
        if kind in (DataKind.FLOW, DataKind.QUEUE, DataKind.OVERFLOW_WARNING):
            road, cutoff = self.detectors.get(detector_id(record.payload), (None, None))
        elif kind in (DataKind.EXTEND, DataKind.STAGE):
            road = str(record.payload.get("CrossId"))
            cutoff = self.controllers.get(road)
        else:
            return True
        if cutoff is None:
            return True
        inferred = record.timestamp_basis.startswith("inferred:")
        if not inferred and record.received_at > cutoff:
            return True
        if not inferred and int(record.received_at) == int(cutoff):
            self.gaps.add("接收与切换同秒，无法证明先后顺序，已隔离")
        if inferred:
            self.gaps.add("换代路口缺接收时间，不能用传感器时钟判定授权归属，已隔离")
        self.dropped[(road, kind.value)] += 1
        self.excluded += 1
        return False

    def summary(self):
        return dict(reset_at=self.cutoffs, controller_reset_at=self.controllers, excluded=self.excluded,
                    exclusions=[dict(road=road, kind=kind, count=n)
                                for (road, kind), n in sorted(self.dropped.items())],
                    gaps=sorted(self.gaps))
