"""日更与读取共用已提交的布局沿革。仅保留变更口的当前有效起点，不写配置。"""
from dataclasses import dataclass, field
from functools import lru_cache
import hashlib
import json
import re
import threading

from app import config_store
from lib.intersection_strategy import PLATFORM_PHASE_ROAD_IDS
from lib.platform_flow_coverage import sensor_layout_digest

_cache_lock = threading.Lock()


@dataclass
class Layout:
    # 起点以配置事务提交时间为准，同号换回原布局也不继承中间版本。
    since_ns: dict = field(default_factory=dict)
    revoked: set = field(default_factory=set)
    historical: dict = field(default_factory=dict)
    active: dict = field(default_factory=dict)
    invalid: bool = False

    def stale(self, manifest, table_hash):
        bound = {}
        metadata = manifest.get("source_metadata")
        if table_hash and manifest.get("active_sha256") == table_hash and isinstance(metadata, dict):
            stamps = metadata.get("layout_since_ns")
            if isinstance(stamps, dict):
                bound = stamps
        return self.revoked | {r for r, stamp in self.since_ns.items() if bound.get(r) != stamp}

    def matches(self, crosses):
        return not self.invalid and (not self.active or self.active == {
            road: sensor_layout_digest(config) for road, config in crosses.items()
        })


def _read(root, version):
    if not isinstance(version, str) or not re.fullmatch("[a-f0-9]{64}", version):
        raise ValueError("invalid snapshot id")
    folder = root / version

    def checked(relative, digest):
        path = folder / relative
        data = path.read_bytes() if path.resolve() == path and path.is_file() else b""
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("invalid learning snapshot")
        return json.loads(data)

    files = checked("manifest.json", version)
    cross = "lib/cross_info.json"
    scope = config_store.PUBLICATION
    publication = checked("files/" + scope, files[scope])["publication"] if scope in files else {}
    return checked("files/" + cross, files[cross]), publication


def _history(root, version, offset):
    scope = Layout()
    previous, last, controls, crosses = None, 0, set(), {}
    with (root / "events.jsonl").open("rb") as log:
        while log.tell() < offset:
            event = json.loads(log.readline())
            at = event["at_ns"]
            if event["previous"] != previous or at < last:
                raise ValueError("配置事件缺失或乱序")
            last, previous = at, event["id"]
            if crosses and not {"lib/cross_info.json", config_store.PUBLICATION}.intersection(event["changed"]):
                continue
            new, publication = _read(root, previous)
            if event["previous"] is None:
                # 首份完整名单也会撤掉原登记范围。仅基于有原始布局证据的平台存量口，
                # 不把海淀、后来新增的 cross 或纯平台实例中的同号路口认作原接管口。
                controls = PLATFORM_PHASE_ROAD_IDS.intersection(new)
            active = publication.get("controls")
            removed = set(publication.get("revoked", ()))
            if active is not None:
                removed |= controls.difference(active)
                controls = set(active) - removed
            elif publication.get("dedicated_source") is True:
                # 专供无显式名单，待原编号恢复且新发布不再撤销时，结束其隔离期。
                # 不将本次发现的任意新口加入采集或更新范围。
                controls = (controls | scope.revoked.intersection(new)) - removed
            else:
                controls -= removed
            revoked = (scope.revoked | removed) - controls
            layout = {r: sensor_layout_digest(config) for r, config in new.items()}
            affected = revoked ^ scope.revoked
            if event["previous"] is not None:
                affected.update(r for r in layout.keys() | scope.active.keys()
                                if layout.get(r) != scope.active.get(r))
            for road in affected:
                if road in crosses:
                    scope.historical[road] = crosses[road]
                scope.since_ns[road] = at
            scope.active, scope.revoked, crosses = layout, revoked, new
        if log.tell() != offset or previous != version:
            raise ValueError("配置事件与提交指针不一致")
    return scope


_cached_history = lru_cache(maxsize=4)(_history)


def learning_layout(*, verify=False):
    config = config_store.root_path()
    if config is None:
        return Layout()
    root = config_store._history()
    try:
        active = config_store._previous(root)
        if not active:
            # 允许从未记录过配置历史的旧夹具。正式实例的提交指针丢失不能等同于初装。
            evidence = (root / "active.json", root / "events.jsonl", root.parent / config_store.PUBLICATION)
            return Layout(invalid=any(path.exists() or path.is_symlink() for path in evidence))
        if "events_end" not in active:
            # 只有按日回放把已验包的独立配置快照与私有运行目录分离。
            if ((root / "events.jsonl").exists() or
                    config.parts[-3:] != ("config_versions", active["id"], "files")):
                return Layout(invalid=True)
            row = active.get("learning_layout", {})
            return Layout(since_ns=row.get("since_ns", {}), revoked=set(row.get("revoked", ())))
        if verify:
            # 日更写入前独立核对原件，不依赖运行时已缓存的完整性结论。
            return _history(root, active["id"], active["events_end"])
        with _cache_lock:
            return _cached_history(root, active["id"], active["events_end"])
    except (AttributeError, OSError, ValueError, TypeError, KeyError):
        # 不确定历史时保留原表，禁止使用未经确认的旧经验。
        return Layout(invalid=True)
