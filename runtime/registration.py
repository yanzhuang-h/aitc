"""实例范围由可信宿主绑定。专供实例自动预检，混用或不明来源只发现。"""

from contextlib import nullcontext
from dataclasses import dataclass, replace
import logging
import math
from pathlib import Path
import threading
import time
from types import MappingProxyType

from app import config_store, paths
from app.config_store import file_signature, read_lock
from lib import cross_info_functions
from lib.data_ANS.experience_reader import load_json_cached
from lib.fine_turn_reference import reference_signature
from lib.floating_value import TIME_SLOT_MINUTES
from lib.intersection_strategy import PLATFORM_PHASE_ROAD_IDS, platform_scope
from lib.platform_registration import build_registry, platform_detectors, RoadRegistry
from lib.platform_timetable import match_timetable_slot, _road_periods
from phase_check import get_intersection_result_config, verify_floating_frame


def road_fingerprint(road, cross, programs, timetable, static):
    """按口绑定可信发布预期的多源内容。不能用本机当前可见的交集替代发布。"""
    parts = [cross.get(road), programs.get(road), static.get(road)]
    for field in ("roads", "stage_chains", "schedule_counts", "issues"):
        parts.append(timetable.get(field, {}).get(road))
    return reference_signature(parts)


def _paths():
    return (Path(cross_info_functions.CROSS_INFO_PATH), Path(paths.ROAD_INFO_PATH),
            Path(paths.CONTROLLER_TIMETABLE_PATH), Path(paths.INTERSECTION_RESULT_CONFIG_PATH))


def _stamp():
    try:
        return tuple(file_signature(path) for path in _paths())
    except OSError:
        return None


@dataclass(frozen=True)
class Publication:
    revision: int
    controls: frozenset | None
    fingerprints: dict
    schedule_ids: dict
    zero_ids: frozenset
    expires_at: float | None
    dedicated_source: bool = False
    revoked: frozenset = frozenset()
    dynamic_ids: frozenset = frozenset()
    auto_dynamic: bool = False

    def scope(self, known, *, active=(), derived=frozenset()):
        return platform_scope(known, schedule_ids={r: s for r, s in self.schedule_ids.items()
                                                   if r in known and _valid_schedule(s)},
                              zero_ids=self.zero_ids.intersection(known), revision=str(self.revision),
                              dynamic_ids=(self.dynamic_ids | derived).intersection(active))

    @property
    def strict_ids(self):
        return self.schedule_ids.keys() | self.fingerprints.keys() | self.zero_ids

    def key(self, road):
        return (self.fingerprints.get(road), self.schedule_ids.get(road), road in self.zero_ids,
                "own_bounds" if self.auto_dynamic and road not in PLATFORM_PHASE_ROAD_IDS
                else road in self.dynamic_ids)


@dataclass(frozen=True)
class Registration:
    registry: RoadRegistry
    # 兼容原聚合器的只读模板。在配置回调中派生，计算批次只装配引用。
    templates: dict
    issues: dict
    epochs: dict

    @classmethod
    def prepare(cls, registry, issues, epochs):
        ids, inputs, routes = registry.legacy_inputs()
        templates = dict(
            road_registry=registry, intersection_list=ids, config_lambda=inputs,
            location_to_intersection_lambda=routes, platform_added_roads=registry.additions,
            map_lambda={r: {} for r in ids}, result_action_lambda={r: [] for r in ids},
            intersection_flow_lambda={r: [0] * 4 for r in ids},
            max_lengths_lambda={r: {d: [0] * 7 for d in "LRUD"} for r in ids},
        )
        return cls(registry, templates, MappingProxyType(issues), MappingProxyType(epochs))


@dataclass(frozen=True)
class Prepared:
    """一份发布的可用视图与两种拒发视图。错版不续用临时口，授权失效不续用平台口。"""
    publication: Publication
    known: frozenset
    requested: frozenset
    strict: frozenset
    keys: dict
    stamp: tuple | None
    ready: Registration
    stale: Registration
    expired: Registration
    derived: frozenset

    def scope(self, view):
        return self.publication.scope(self.known, active=view.epochs, derived=self.derived)

    def current(self, now):
        expiry = self.publication.expires_at
        if expiry is not None and now >= expiry:
            return self.expired
        return self.ready if self.stamp and _stamp() == self.stamp else self.stale


def _precheck(road, cross, programs, table, static):
    """逐口核对可用时段。当前时段空缺由正式选方案和逐帧复核拒发，不延长上一时段。"""
    if paths.PLATFORM_ONLY and road not in static:
        return "待平台提供本口独立安全边界"
    if road not in cross or road not in programs:
        return "运维补齐 cross_info 与 road_info 后复核"
    try:
        periods = _road_periods(table, road)
        if not periods:
            return "平台确认有效调度并同步完整时段及方案后复核"
        for period in periods:
            match_timetable_slot(road, programs[road], time.time(), table, period, cross[road], static.get(road))
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError) as error:
        return f"运维核实有序阶段、方向及边界后复核 ({error})"
    return None


def _own_adjustable(road, cross, programs, table, static):
    """受托策略仅覆盖有自身可调边界、有效检测器与受控车道的新标准口。"""
    from lib.control_functions.global_processors.phase_adapter import phase_bounds
    from lib.controller_timetable import effective_period_bounds
    from lib.data_ANS.lane_policy import capacity_lane_indexes
    from lib.data_ANS.phase_definitions import PHASE_DIRECTION_MAP

    try:
        monitored = set(cross["jtll_ddbh"].values())
        periods = _road_periods(table, road)
        # 授权粒度为路口。混有借用边界、仅固定或不明时段时保持参考资格。
        if not periods or table.get("issues", {}).get(road):
            return False
        for slot in periods:
            program = slot["program"]
            state = programs[program]
            if (state.get("controller_periods") or 0 in slot["phase_times"]
                    or table["stage_chains"][road][program] != slot["stage_numbers"]):
                return False
            phases, lows, highs = phase_bounds(state)
            # phase_bounds 的协议下限 1 不能代替明确配置的最小绿。
            for i in range(len(phases)):
                if not any(i < len(state.get(k) or ()) and float(state[k][i]) > 0
                           for k in ("min_pass_time", "platform_min_pass_time")):
                    return False
            lows, highs = effective_period_bounds(lows, highs, static.get(program))
            if not any(lo < hi and any(m[0] in monitored and capacity_lane_indexes(cross, m)
                                       for m in PHASE_DIRECTION_MAP[phase])
                       for phase, lo, hi in zip(phases, lows, highs)):
                return False
        return True
    except (KeyError, TypeError, ValueError, AttributeError, IndexError, OverflowError):
        return False


def _valid_road(road):
    try:
        return type(road) is str and road.isascii() and road.isdigit() and str(int(road)) == road
    except ValueError:
        return False


def _valid_schedule(value):
    return isinstance(value, str) and value.isascii() and value.isdigit()


class RoadAdmission:
    """可信宿主可绑定专供源或受限名单。缺省严格沿用启动登记。"""

    def __init__(self, lambdas, warehouse, *, limit=None):
        self.base = lambdas.road_registry
        self._warehouse = warehouse
        self._initial_epochs = dict.fromkeys(self.base.active_platform_ids, None)
        self._static = frozenset(self.base.active_ids) - self.base.platform_ids
        self._reserved = self._static | self.base.aliases.keys() | frozenset(self.base.aliases.values())
        self._limit = None if limit is None else frozenset(limit)
        self._prepare_lock = threading.Lock()  # 仅串行化发布方，决策与发送不等预检
        self._candidate = None
        self.active = None
        self.discovery = {}
        self._commit = threading.RLock()
        self._denied = frozenset()

    def restore(self, *, bootstrap=None):
        """只从该实例已核验摘要的历史恢复范围，重做预检。旧帧与许可不恢复。"""
        root = config_store.root_path()
        if bootstrap and (bootstrap not in ("dedicated_reference", "dedicated_own_bounds")
                          or root != paths.DATA_ROOT / "config"):
            raise ValueError("实例首次绑定需要有效的专供约定和独立外置配置")
        if root is None:
            return
        record = config_store.checked_publication(paths.DATA_ROOT)
        if record is None and bootstrap:
            # 只初始化一次。重启始终以已验发布为准，旧启动参数不能重放已撤销授权。
            if not config_store.current_id():
                raise ValueError("实例首次绑定需要已提交的配置版本")
            self.publish(1, dedicated_source=True, auto_dynamic=bootstrap == "dedicated_own_bounds")
        elif record is not None:
            inherited = record.pop("inherited_strict", [])
            if not isinstance(inherited, list) or any(not _valid_road(r) for r in inherited):
                raise ValueError("历史调度复核范围无效")
            self._prepare(self._publication(**record), restored_strict=frozenset(inherited))

    def before_send(self, payload, batch_id):
        """序列化结束后再次核对活动批次。被移除的纯参考也没有复发资格。"""
        plan = payload.get("additional", {}).get("tlLogic", {})
        road = str(plan.get("id"))
        if road in self._static or (self._candidate is None and road not in self.base.platform_ids):
            return road not in self._denied
        permission = self._warehouse.flow_permission(road, batch_id)
        if not permission:
            return False
        try:
            # 先取配置读锁，再取提交锁。受控范围尚未首次发布的存量平台口也须复核。
            with read_lock(), self.dispatch_scope():
                # 复核期间若跨十分钟槽，释放提交锁后按新槽重验，避免慢读沿用过期值。
                slot_seconds = TIME_SLOT_MINUTES * 60
                for _ in range(2):
                    checked_at = time.time()
                    verify_floating_frame(road, plan, permission, checked_at)
                    with self._commit:
                        now = time.time()
                        if checked_at // slot_seconds != now // slot_seconds:
                            continue
                        if (self._warehouse.flow_permission(road, batch_id) is not permission
                                or not self.permits(road, now)):
                            return False
                        return self._within_expiry(plan, permission, now)
                raise ValueError("floating_slot_changed_during_check")
        except (KeyError, TypeError, ValueError, RuntimeError, OSError, OverflowError) as error:
            # 校验期间可能已提交新批次。仅使原口原批失效，恢复旧规则也不能复发。
            with self._commit:
                if self._warehouse.flow_permission(road, batch_id) is permission:
                    self._warehouse.withdraw_platform({road})
            logging.getLogger(__name__).warning(
                "平台浮动复核拒发 road=%s batch=%s reason=%s", road, batch_id, error)
            return False

    @staticmethod
    def _within_expiry(plan, permission, now):
        expiry = permission.get("valid_until")
        if expiry is None or now < expiry:
            return True
        # select_flow_frame 已复核并可能换成同批原参考，微调到期不等于参考到期。
        if permission.get("mode") not in ("phase_service", "configured"):
            return False
        greens = [p["duration"] for p in plan["phase"]]
        limit = permission["baseline_valid_until"]
        return greens == permission["baseline_greens"] and (limit is None or now < limit)

    def commit_batch(self, results, permissions, batch_id, traces):
        # 锁顺序固定为授权提交 → 仓库；不在锁内请求远端或等待网络。
        with self._commit:
            now = time.time()
            denied = {r for r in permissions if not self.permits(r, now)}
            if denied:
                results[:] = [f for f in results if str(f["additional"]["tlLogic"]["id"]) not in denied]
                for r in denied:
                    permissions.pop(r)
                    trace = traces[r]
                    trace.status = "withheld"
                    trace.flow_dispatch = {"mode": "withheld", "reason": "platform_grant_changed"}
                    trace.publication_target = trace.formatted_plan = trace.plan_sha256 = None
                    trace.fallback_reason.append("platform_grant_changed")
                    trace.capture_plan(None, final=True)
            self._warehouse.replace(results, batch_id=batch_id, flow_permissions=permissions)

    def publish(self, revision, controls=None, *, fingerprints=None, schedule_ids=None,
                zero_ids=(), expires_at=None, dedicated_source=False, revoked=(), dynamic_ids=None, auto_dynamic=False):
        """仅受托宿主提供实例范围。未提供名单和空名单分别表示按来源处理与全部撤销。"""
        return self._prepare(self._publication(
            revision, controls, fingerprints=fingerprints, schedule_ids=schedule_ids, zero_ids=zero_ids,
            expires_at=expires_at, dedicated_source=dedicated_source, revoked=revoked, dynamic_ids=dynamic_ids,
            auto_dynamic=auto_dynamic,
        ))

    @staticmethod
    def _publication(revision, controls=None, *, fingerprints=None, schedule_ids=None,
                     zero_ids=(), expires_at=None, dedicated_source=False, revoked=(), dynamic_ids=None, auto_dynamic=False):
        if type(revision) is not int or revision < 1 or type(dedicated_source) is not bool:
            raise ValueError("invalid publication revision or source")
        if expires_at is not None and (type(expires_at) not in (float, int) or not math.isfinite(expires_at)):
            raise ValueError("invalid publication expiry")

        def identities(values):
            if isinstance(values, (str, bytes)):
                raise ValueError("expected road set")
            items = tuple(values)
            if any(type(r) is not str for r in items) or len(items) != len(set(items)):
                raise ValueError("invalid or duplicate road")
            return frozenset(items)

        if type(auto_dynamic) is not bool or (auto_dynamic and (not dedicated_source or dynamic_ids is not None)):
            raise ValueError("自动动态资格须独立约定专供策略，不可叠加显式动态名单")
        controls = identities(controls) if controls is not None else None
        schedules = {r: str(s) if type(s) is int else s for r, s in (schedule_ids or {}).items()}
        publication = Publication(revision, controls, dict(fingerprints or {}),
                                  schedules, identities(zero_ids), expires_at,
                                  dedicated_source, identities(revoked),
                                  identities(() if dynamic_ids is None else dynamic_ids), auto_dynamic)
        if controls is not None and (publication.zero_ids | publication.dynamic_ids |
                                     publication.schedule_ids.keys()) - controls:
            raise ValueError("invalid schedule or policy scope")
        return publication

    def recheck(self):
        """HTTP 配置落盘、Nacos 成功同步后复检。预检出错不改变原接口响应。"""
        try:
            return self._prepare(None)
        except Exception:
            logging.getLogger(__name__).exception("平台配置预检失败，新口等待完整快照")
            return False

    def _prepare(self, publication, *, restored_strict=None):
        with self._prepare_lock:
            with read_lock():
                candidate = self._derive(publication, restored_strict)
            if not candidate:
                return False
            persist = publication is not None and restored_strict is None and config_store.root_path() is not None
            if persist:
                # 正在运行的一批可能正持有配置读锁。先关闭将撤销的许可，再等待外置写锁。
                with self._commit:
                    self._denied = frozenset(self._changed(candidate.current(time.time())))
                    self._warehouse.withdraw_platform(self._denied)
            scope = config_store.publication_lock() if persist else read_lock()
            with scope:
                if persist:
                    record = dict(
                        revision=publication.revision, fingerprints=publication.fingerprints,
                        controls=None if publication.controls is None else sorted(publication.controls),
                        schedule_ids=publication.schedule_ids, zero_ids=sorted(publication.zero_ids),
                        expires_at=publication.expires_at, dedicated_source=publication.dedicated_source,
                        revoked=sorted(publication.revoked),
                        **({"auto_dynamic": True} if publication.auto_dynamic
                           else {"dynamic_ids": sorted(publication.dynamic_ids)}),
                    )
                    # 只存本版字段无法推导的存量口限制，不保存自动发现清单或帧授权。
                    inherited = (candidate.strict & self.base.active_platform_ids) - publication.strict_ids
                    if inherited:
                        record["inherited_strict"] = sorted(inherited)
                    config_store.save_publication(record)
                with self._commit:
                    self._candidate = candidate
                    if persist:
                        self._denied = frozenset()
                    self._withdraw(candidate.current(time.time()))
            return True

    def _derive(self, publication, restored_strict=None):
        old = self._candidate
        if publication is not None and old is not None:
            if publication.revision < old.publication.revision:
                return False
            if publication.revision == old.publication.revision and publication != old.publication:
                raise ValueError("conflicting publication at same revision")
        if publication is None and old is not None:
            publication = old.publication
        stamp = _stamp()
        if old and publication == old.publication and stamp and old.stamp == stamp:
            return False
        cross, programs, table = (_read(path) for path in _paths()[:3])
        static = get_intersection_result_config()
        scheduled = table.get("roads")
        discovered = cross.keys() | programs.keys() | (scheduled.keys() if isinstance(scheduled, dict) else set())
        extra = discovered - self.base.active_platform_ids - self._reserved
        if publication is None or (publication.controls is None and not publication.dedicated_source):
            with platform_scope(extra):
                self.discovery = {r: _precheck(r, cross, programs, table, static) or "待平台正式授权"
                                  for r in extra}
            if publication is None:
                return False
        # 实例专供本身提供范围依据。配置不完整进入拒发视图，未反馈不构成撤销。
        requested = publication.controls
        if requested is None:
            requested = self.base.active_platform_ids
            if publication.dedicated_source:
                requested |= extra
                if old and old.publication.dedicated_source and old.publication.controls is None:
                    # 所有输入都缺失时仍保留待核身份。资料恢复后不需要额外上线动作。
                    requested |= old.requested
        requested = requested - publication.revoked
        known = set(old.known if old else self.base.platform_ids)
        issues = dict.fromkeys(publication.revoked, "平台已明确撤销，等待新发布")
        for r in requested:
            if r in self._reserved:
                issues[r] = "平台核实名单中的历史路口或别名冲突"
            elif not _valid_road(r):
                issues[r] = "平台更正路口编号"
            elif r in publication.schedule_ids and not _valid_schedule(publication.schedule_ids[r]):
                issues[r] = "平台更正有效调度编号"
            elif self._limit is not None and r not in self._limit:
                issues[r] = "超出实例既有控制范围，由授权方核实"
            else:
                known.add(r)
        eligible = requested - issues.keys()
        # 存量维持原路；显式换调度、撤掉覆盖或带修订后须等对应时段，不能回默认号。
        inherited = old.strict if old else (restored_strict or frozenset())
        strict = (eligible - self.base.active_platform_ids) | (eligible & (publication.strict_ids | inherited))
        keys = {r: publication.key(r) for r in eligible}
        derived = set()
        with publication.scope(known):
            for road in strict:
                issue = _precheck(road, cross, programs, table, static)
                if issue:
                    issues[road] = issue
                    continue
                actual = road_fingerprint(road, cross, programs, table, static)
                wanted = publication.fingerprints.get(road)
                if (wanted is not None or (road not in self.base.active_platform_ids
                                           and not publication.dedicated_source)) and wanted != actual:
                    issues[road] = "未齐套或版本不一致，等待平台对应修订全部到达"
                elif (publication.auto_dynamic and road not in self.base.active_platform_ids
                      and _own_adjustable(road, cross[road], programs[road], table, static.get(road, {}))):
                    derived.add(road)
                keys[road] = (*keys[road], actual)
            controls = eligible - issues.keys()
            versions = self._next_epochs(old, keys)
            ready = self._build(publication, known, controls, cross, programs, issues, versions)
            stale = self._build(publication, known, controls - strict, cross, programs,
                                {**issues, **dict.fromkeys(strict, "配置变动，等待重新核验")}, versions)
            expired = self._build(publication, known, set(), cross, programs,
                                  dict.fromkeys(known, "平台授权已过期，等待有效发布"), {})
        if stamp != _stamp():
            stamp = None
        candidate = Prepared(publication, frozenset(known), frozenset(eligible), frozenset(strict), keys,
                             stamp, ready, stale, expired, frozenset(derived))
        return candidate

    def _next_epochs(self, old, keys):
        # 同一口的调度、授权和多源内容均未改变时，保留既有帧的复核资格。
        epochs = self._initial_epochs if old is None else old.ready.epochs
        if old and old.publication.expires_at is not None and time.time() >= old.publication.expires_at:
            epochs = {}
        return {
            r: epochs[r] if r in epochs and key == (
                old.keys.get(r) if old else (None, None, False, False)) else object()
            for r, key in keys.items()
        }

    def _changed(self, next_view):
        prior = self.active.epochs if self.active else self._initial_epochs
        revoked = {r for r, v in prior.items() if r not in next_view.epochs or next_view.epochs[r] is not v}
        return revoked

    def _withdraw(self, next_view):
        revoked = self._changed(next_view)
        if revoked:
            self._warehouse.withdraw_platform(revoked)

    def _build(self, pub, known, controls, cross, programs, issues, epochs):
        base = self.base
        blocked = known - controls
        existing = tuple(road for road in base.active_ids if road not in blocked)
        inputs = {k: tuple(r for r in roads if r not in blocked) for k, roads in base.inputs.items()}
        # 旧设备即使临时缺配置也不能被新口抢占。新口之间有冲突时全部暂停。
        prior, detector_issues = platform_detectors(base.active_platform_ids, cross, base.detector_routes, base.aliases)
        protected = {**base.detector_routes, **prior}
        extra = controls - base.active_platform_ids - issues.keys()
        _, conflicts = platform_detectors(extra, cross, protected, base.aliases)
        for r, reason in conflicts.items():
            issues[r] = f"运维核实检测器和车道配置后复核 ({reason})"
        selected = extra - conflicts.keys()
        routes = {k: v for k, v in prior.items() if v[0] not in blocked}
        reg = build_registry(existing, known, {}, cross, programs, routes, base.aliases, inputs,
                             revision=pub.revision, enrolled=selected)
        reg = reg.with_layout(routes=reg.detector_routes, issues=detector_issues, revision=pub.revision)
        records = dict(reg.records)
        for road, row in records.items():
            if not row.active:
                outside = "未获当前实例范围授权，待核实来源" if pub.controls is None else "平台清单已撤销，等待新发布"
                issues.setdefault(road, outside if road in blocked else f"运维修正后复核 ({row.issue})")
                records[road] = replace(row, issue=issues[road])
        return Registration.prepare(replace(reg, records=MappingProxyType(records)), issues,
                                    {r: epochs[r] for r in reg.active_platform_ids})

    def compilation_scope(self, source_ids=()):
        """Nacos 编译包含尚缺资料的新口，不授予回送，也不继承已撤销的调度。"""
        candidate = self._candidate
        if candidate is None:
            return nullcontext()
        publication = candidate.publication
        roads = candidate.requested
        if publication.dedicated_source and publication.controls is None:
            incoming = set(source_ids) - self._reserved - publication.revoked
            roads |= {r for r in incoming if _valid_road(r) and (self._limit is None or r in self._limit)}
        return publication.scope(roads)

    def dispatch_scope(self):
        candidate = self._candidate
        return (candidate.scope(candidate.current(time.time()))
                if candidate else nullcontext())

    def activate(self):
        """由唯一批次入口在锁内调用。整轮使用该发布，即使控制源在中途又发生变化。"""
        candidate = self._candidate
        if candidate is None:
            return nullcontext()
        active = candidate.current(time.time())
        self._withdraw(active)
        self.active = active
        return candidate.scope(active)

    def permits(self, road, now):
        """按口复核同一授权代次；撤销再恢复后，旧批次仍然无效。"""
        if road in self._denied:
            return False
        candidate = self._candidate
        if candidate is None:
            return True
        if road not in candidate.known:
            return road in self._static
        active = self.active.epochs if self.active else self._initial_epochs
        valid = candidate.current(now).epochs
        return road in valid and road in active and valid[road] is active[road]

    def select_with(self, guard):
        def select_frame(payload, batch_id=None, *, checked_at=None):
            candidate = self._candidate
            if candidate is None and not self._denied:
                return guard(payload, batch_id, checked_at=checked_at)
            try:
                road = str(payload["additional"]["tlLogic"]["id"])
            except (KeyError, TypeError):
                return None
            now = time.time() if checked_at is None else checked_at
            if not self.permits(road, now):
                return None
            if candidate is None:
                return guard(payload, batch_id, checked_at=checked_at)
            with candidate.scope(candidate.current(now)):
                return guard(payload, batch_id, checked_at=checked_at)
        return select_frame


def _read(path):
    try:
        return load_json_cached(path)
    except (OSError, TypeError, ValueError):
        return {}
