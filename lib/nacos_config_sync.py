"""Nacos 运行期配置同步：拉取并原子写入本地配置文件。"""

import hashlib
import json
import logging
import os
import threading
from pathlib import Path
from time import monotonic
from urllib import error, parse, request

from app.config_store import CONTROLLER, SCHEDULE, config_path, file_signature, last_sources, read_lock, transaction
from lib._local_json_store import read_json_object, write_json_object
from lib.floating_value import FLOATING_VALUE_PATH, replace_floating_value_records
from lib.road_state import ROAD_STATE_PATH, replace_road_state_config
from phase_check import (
    INTERSECTION_CONFIG_PATH,
    replace_intersection_result_config,
)
from time_schedule.nacos_schedule_config import (
    MANIFEST_PATH,
    SCHEDULE_DIR,
    WORKDAY_PREFIX,
    WEEKEND_PREFIX,
    apply_time_schedule_config,
    load_time_schedule_config,
    load_time_schedule_manifest,
    save_time_schedule_manifest,
    validate_time_schedule_config,
    validate_time_schedule_manifest,
)


LOGGER = logging.getLogger(__name__)
REPEAT_ERROR_LOG_SECONDS = 300


_STATE = "nacos_sync_state.json"


def _shared():
    return bool(os.getenv("AITC_CONFIG_ROOT", "").strip())


def _sha256(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _read_state():
    path = config_path(_STATE, _STATE)
    return read_json_object(path)


def _fingerprint(path):
    try:
        with Path(path).open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except FileNotFoundError:
        return None


class NacosConfigSync:
    resource = "lib/floating_value.json"

    def __init__(self, path=FLOATING_VALUE_PATH):
        self.path = path
        self.server_url = os.getenv(
            "NACOS_SERVER_URL", "http://124.174.23.231:8080"
        ).rstrip("/")
        # 部分 Nacos 3 部署把 contextPath 设为根（空），旧版默认 /nacos
        self.context_path = os.getenv("NACOS_CONTEXT_PATH", "/nacos").rstrip("/")
        self.username = os.getenv("NACOS_USERNAME", "nacos")
        self.password = os.getenv("NACOS_PASSWORD", "")
        self.namespace = os.getenv("NACOS_NAMESPACE", "public")
        self.data_id = os.getenv("NACOS_DATA_ID", "floating_value.json")
        self.group = os.getenv("NACOS_GROUP", "DEFAULT_GROUP")
        self.poll_interval = max(float(os.getenv("NACOS_POLL_INTERVAL", "5")), 1.0)
        self.timeout = max(float(os.getenv("NACOS_TIMEOUT", "5")), 1.0)
        self.check_rules = os.getenv("NACOS_CHECK_RULES", "true").lower() not in {
            "0", "false", "no"
        }
        self._access_token = None
        self._remote_md5 = None
        self._checked = {}
        self._stop_event = threading.Event()
        self._thread = None
        self.config_name = "floating-value"
        self.thread_name = "nacos-floating-value-sync"

    @property
    def configured(self):
        return bool(self.server_url and self.username and self.password)

    def start(self):
        if not self.configured:
            LOGGER.warning(
                "Nacos %s sync is disabled: NACOS_PASSWORD is not set",
                self.config_name,
            )
            return False
        if self._thread and self._thread.is_alive():
            return True

        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name=self.thread_name,
            daemon=True,
        )
        self._thread.start()
        LOGGER.info(
            "Nacos %s sync started: data_id=%s group=%s namespace=%s path=%s manifest_path=%s poll_seconds=%s",
            self.config_name, self.data_id, self.group, self.namespace,
            self.path, getattr(self, "manifest_path", None), self.poll_interval,
        )
        return True

    def stop(self):
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=self.timeout + 1)

    def _baseline(self):
        if not _shared():
            return None
        with read_lock():
            baseline = _read_state().get(self.config_name)
            if baseline is not None and (
                not isinstance(baseline, dict) or not isinstance(baseline.get("files"), dict)
                or not isinstance(baseline.get("revision"), str)
            ):
                raise ValueError(f"invalid Nacos sync state for {self.config_name}")
            return baseline

    def _check_files(self, previous, files, revision, incoming=None):
        """只认可已提交指纹或双方内容一致的变更，删除不能由轮询悄悄撤销。"""
        sources = last_sources()
        for name, path in files.items():
            recorded = previous and name in previous["files"]
            expected = previous["files"][name] if recorded else None
            if recorded and incoming is None:
                # 重复轮询只复用本进程已验过且文件身份、大小、修改时间均未变的指纹。
                try:
                    signature = file_signature(Path(path))
                except FileNotFoundError:
                    signature = None
                if self._checked.get(name) == (signature, expected):
                    continue
            current = _fingerprint(path)
            origin = sources.get(name, "")
            protected = origin.startswith("http") or origin == "upgrade:handover"
            restoring_deletion = protected and current is None and incoming is not None and name in incoming
            if recorded and current == expected and not restoring_deletion:
                if incoming is None:
                    self._checked[name] = (signature, expected)
                continue
            if not recorded and not protected:
                continue
            # null 周末根本不会写该文件。首次认领可保留本地原件或已登记的删除。
            if not recorded and incoming is not None and name not in incoming:
                continue
            if current and incoming and name in incoming:
                if json.loads(Path(path).read_text(encoding="utf-8-sig")) == incoming[name]:
                    continue
            source = origin or "local"
            raise ValueError(
                f"Nacos conflict source={source} file={name} expected={expected} "
                f"local={current} remote_revision={revision}"
            )

    def _unchanged(self, previous, revision, files):
        if previous is None or revision != previous["revision"]:
            return False
        with read_lock():
            if _read_state().get(self.config_name) != previous:
                raise ValueError(f"Nacos conflict: concurrent sync for {self.config_name}")
            self._check_files(previous, files, revision)
        return True

    def _publish(self, previous, revision, files, apply, incoming=None):
        if not _shared():
            apply()
            if getattr(self, "registration_changed", None):
                self.registration_changed()
            return
        with transaction(f"nacos:{self.config_name}"):
            state = _read_state()
            if state.get(self.config_name) != previous:
                raise ValueError(f"Nacos conflict: concurrent sync for {self.config_name}")
            self._check_files(previous, files, revision, incoming)
            apply()
            state[self.config_name] = {
                "revision": revision,
                "files": {name: _fingerprint(path) for name, path in files.items()},
            }
            write_json_object(config_path(_STATE, _STATE), state)
        self._checked.clear()
        if getattr(self, "registration_changed", None):
            self.registration_changed()

    def _revision(self, content):
        # 同一 Data ID 可在不同环境出现。不要在状态文件中存储 URL 或令牌。
        return _sha256(json.dumps([self.server_url, self.context_path, self.namespace,
                                   self.group, self.data_id, content]))

    def _apply(self, value):
        replace_floating_value_records(value, path=self.path, check_rules=self.check_rules)

    def sync_once(self):
        if not self.configured:
            raise RuntimeError("NACOS_PASSWORD is not set")
        previous = self._baseline()
        response = self._get_config()
        content = response.get("content")
        if not isinstance(content, str):
            raise ValueError("Nacos response does not contain configuration content")
        remote_md5 = response.get("md5") or hashlib.md5(content.encode()).hexdigest()
        revision = self._revision(content)
        files = {self.resource: self.path}
        if self._unchanged(previous, revision, files) or (
            not _shared() and remote_md5 == self._remote_md5
        ):
            return False
        value = json.loads(content)
        self._publish(previous, revision, files, lambda: self._apply(value), {self.resource: value})
        self._remote_md5 = remote_md5
        LOGGER.info("Nacos configuration %s/%s synchronized to %s (revision=%s)",
                    self.group, self.data_id, self.path, revision)
        return True

    def _run(self):
        last_failure = None
        last_logged = 0.0
        while not self._stop_event.is_set():
            try:
                self.sync_once()
            except Exception as exc:
                failure = str(exc)
                now = monotonic()
                if failure != last_failure or now - last_logged >= REPEAT_ERROR_LOG_SECONDS:
                    LOGGER.error(
                        "Failed to synchronize %s configuration from Nacos: %s",
                        self.config_name,
                        failure,
                    )
                    last_failure = failure
                    last_logged = now
            else:
                if last_failure is not None:
                    LOGGER.info("Nacos %s configuration sync recovered", self.config_name)
                    last_failure = None
            self._stop_event.wait(self.poll_interval)

    def _login(self):
        body = parse.urlencode({
            "username": self.username,
            "password": self.password,
        }).encode("utf-8")
        payload = self._request_json(
            f"{self.context_path}/v3/auth/user/login",
            method="POST",
            data=body,
        )
        token = payload.get("accessToken")
        if isinstance(payload.get("data"), dict):
            token = payload["data"].get("accessToken") or token
        if not token:
            raise ValueError("Nacos login response does not contain an access token")
        self._access_token = token

    def _get_config(self, retry_login=True, data_id=None):
        if not self._access_token:
            self._login()

        selected_data_id = data_id or self.data_id
        try:
            return self._get_config_sdk(selected_data_id)
        except (error.HTTPError, ValueError):
            # Nacos 3 部分部署只暴露控制台 API，SDK 端点返回 404/500
            return self._get_config_console(
                selected_data_id, retry_login=retry_login
            )

    def _get_config_sdk(self, data_id):
        query = parse.urlencode({
            "dataId": data_id,
            "groupName": self.group,
            "namespaceId": self.namespace,
            "accessToken": self._access_token,
        })
        payload = self._request_json(
            f"{self.context_path}/v3/client/cs/config?{query}"
        )
        if payload.get("code") not in {None, 0, 200}:
            raise ValueError(f"Nacos returned error: {payload.get('message') or payload}")
        data = payload.get("data")
        return data if isinstance(data, dict) else payload

    def _get_config_console(self, data_id, retry_login=True):
        query = parse.urlencode({
            "dataId": data_id,
            "groupName": self.group,
            "namespaceId": self.namespace,
        })
        try:
            payload = self._request_json(
                f"{self.context_path}/v3/console/cs/config?{query}",
                headers={
                    "Authorization": f"Bearer {self._access_token}",
                    "accessToken": self._access_token,
                },
            )
        except error.HTTPError as exc:
            if exc.code in {401, 403} and retry_login:
                self._access_token = None
                self._login()
                return self._get_config_console(data_id, retry_login=False)
            raise

        if payload.get("code") in {401, 403} and retry_login:
            self._access_token = None
            self._login()
            return self._get_config_console(data_id, retry_login=False)
        if payload.get("code") not in {None, 0, 200}:
            raise ValueError(f"Nacos returned error: {payload.get('message') or payload}")
        data = payload.get("data")
        return data if isinstance(data, dict) else payload

    def _request_json(self, path, method="GET", data=None, headers=None):
        merged = {"Content-Type": "application/x-www-form-urlencoded"}
        if headers:
            merged.update(headers)
        req = request.Request(
            f"{self.server_url}{path}",
            data=data,
            method=method,
            headers=merged,
        )
        with request.urlopen(req, timeout=self.timeout) as response:
            return json.loads(response.read().decode("utf-8"))


class NacosIntersectionResultConfigSync(NacosConfigSync):
    resource = "intersection_result_config.json"

    def __init__(self, path=INTERSECTION_CONFIG_PATH):
        super().__init__(path=path)
        self.data_id = os.getenv(
            "NACOS_INTERSECTION_CONFIG_DATA_ID",
            "intersection_result_config.json",
        )
        self.config_name = "intersection-result"
        self.thread_name = "nacos-intersection-result-sync"

    def _apply(self, value):
        replace_intersection_result_config(value, path=self.path)


class NacosRoadStateSync(NacosConfigSync):
    resource = "lib/road_state.json"

    def __init__(self, path=ROAD_STATE_PATH):
        super().__init__(path=path)
        self.data_id = os.getenv(
            "NACOS_ROAD_STATE_DATA_ID",
            "road_state.json",
        )
        self.config_name = "road-state"
        self.thread_name = "nacos-road-state-sync"

    def _apply(self, value):
        replace_road_state_config(value, path=self.path)


class NacosControllerTimetableSync(NacosConfigSync):
    """两张表读齐后发布同一份快照。获取任一失败时，继续使用上次完整快照。"""

    def __init__(self, path=None):
        from app.paths import CONTROLLER_TIMETABLE_PATH
        super().__init__(path=path or CONTROLLER_TIMETABLE_PATH)
        self.namespace = os.getenv("NACOS_CONTROLLER_NAMESPACE", "").strip() or self.namespace
        self.data_id = "crossPlanConfig.json"
        self.schedule_id = "crossScheduleConfig.json"
        self.config_name = "controller-timetable"
        from contextlib import nullcontext
        self.thread_name = "nacos-controller-timetable-sync"
        self.platform_scope = nullcontext
        self._schedule_view = (None, ())

    def sync_once(self):
        previous = self._baseline()
        documents = [self._get_config(data_id=name) for name in (self.data_id, self.schedule_id)]
        contents = [document.get("content") for document in documents]
        if not all(isinstance(content, str) for content in contents):
            raise ValueError("controller plan or schedule content missing")
        revisions = [hashlib.sha256(content.encode()).hexdigest() for content in contents]
        # 专供源未必另有逐口通知。使用本次调度中的路口，在编译之前绑定实例策略。
        if self._schedule_view[0] != revisions[1]:
            schedule = json.loads(contents[1])
            if not isinstance(schedule, dict):
                raise ValueError("invalid controller schedule")
            self._schedule_view = (revisions[1], tuple(schedule))
        with self.platform_scope(self._schedule_view[1]):
            return self._sync_once(previous, contents, revisions)

    def _sync_once(self, previous, contents, revisions):
        from lib.intersection_strategy import timetable_policy
        from lib.platform_timetable import compile_timetable

        revision = self._revision([revisions, timetable_policy()])
        files = {CONTROLLER: self.path}
        if self._unchanged(previous, revision, files) or (
            not _shared() and revision == self._remote_md5 and os.path.exists(self.path)
        ):
            return False
        # 两个独立 Data ID 没有共同版本号。复读第一张，避免跨越它的一次更新。
        if self._get_config(data_id=self.data_id).get("content") != contents[0]:
            raise ValueError("controller plans changed while reading the schedule; retry on next poll")
        snapshot = compile_timetable(*(json.loads(content) for content in contents))
        snapshot.update(namespace=self.namespace, group=self.group,
                        revisions=dict(zip((self.data_id, self.schedule_id), revisions)))
        # 拉取失败或整表无法解析仍保留旧快照。复读确认新口的调度失效后，
        # 不再沿用该口旧依据；其余口仍以原快照复核。
        if not any(snapshot["roads"].values()):
            self._suspend_unselected(previous, snapshot)
            raise ValueError("controller timetable has no usable periods")
        self._publish(previous, revision, files, lambda: write_json_object(self.path, snapshot),
                      {CONTROLLER: snapshot})
        self._remote_md5 = revision
        LOGGER.info("Controller timetable synchronized: roads=%s usable_periods=%s issues=%s",
                    len(snapshot["roads"]), sum(map(len, snapshot["roads"].values())), snapshot["issues"])
        return True

    def _suspend_unselected(self, previous, rejected):
        """仅隔离已确认调度歧义或所选调度已消失的新口，不拼接新方案。"""
        invalid = {r for r, issue in rejected["issues"].items()
                   if issue.get("schedule") == "selected_schedule_missing"
                   or (issue.get("schedule") == "ambiguous_schedule" and rejected["schedule_counts"][r] > 1)}
        if not invalid:
            return
        saved = read_json_object(self.path)
        affected = {r for r in invalid if saved.get("roads", {}).get(r)}
        if not affected:
            return
        # 保留原快照的双表来源。失效依据单列，旧版只看 roads 也不会误发。
        for road in affected:
            saved["roads"][road] = []
            saved.setdefault("stage_chains", {}).pop(road, None)
            saved.setdefault("schedule_counts", {})[road] = rejected["schedule_counts"][road]
            saved.setdefault("issues", {})[road] = {
                "schedule": rejected["issues"][road]["schedule"], "rejected_revisions": rejected["revisions"],
            }
        revision = self._revision(["suspended", saved])
        self._publish(previous, revision, {CONTROLLER: self.path},
                      lambda: write_json_object(self.path, saved), {CONTROLLER: saved})
        # 下一轮若恰好恢复到上次成功的相同内容，仍须从源重新编译。
        self._remote_md5 = None
        LOGGER.warning("Controller timetable suspended: invalid selection roads=%s", sorted(affected))


class NacosTimeScheduleSync(NacosConfigSync):
    def __init__(self, schedule_dir=SCHEDULE_DIR, manifest_path=MANIFEST_PATH):
        super().__init__(path=str(schedule_dir))
        self.manifest_path = str(manifest_path)
        self.data_id = os.getenv(
            "NACOS_TIME_SCHEDULE_MANIFEST_DATA_ID",
            "time_schedule_manifest.json",
        )
        self.config_name = "time-schedule"
        self.thread_name = "nacos-time-schedule-sync"
        self._versions = {}
        if not _shared():
            self._load_local_versions()

    def _load_local_versions(self):
        if not os.path.exists(self.manifest_path):
            return
        try:
            with open(self.manifest_path, "r", encoding="utf-8-sig") as file:
                manifest = validate_time_schedule_manifest(json.load(file))
            for cross_id, item in manifest["items"].items():
                workday_path = os.path.join(
                    self.path,
                    f"Time_schedule_{cross_id}.json",
                )
                if os.path.exists(workday_path):
                    self._versions[cross_id] = item["version"]
        except Exception as exc:
            LOGGER.warning("Local time schedule manifest was ignored: %s", exc)

    def _fetch_schedule(self, cross_id, item):
        response = self._get_config(data_id=item["data_id"])
        content = response.get("content")
        if not isinstance(content, str):
            raise ValueError(f"configuration content is missing: {item['data_id']}")
        return validate_time_schedule_config(json.loads(content), expected_cross_id=cross_id)

    def _sync_shared(self, previous, content):
        # 清单和其引用的所有变更在锁外拉齐。读回清单只检验本轮是否跨版。
        manifest = validate_time_schedule_manifest(json.loads(content))
        revision = self._revision(content)
        manifest_name = f"{SCHEDULE}/time_schedule_manifest.json"
        files = {manifest_name: self.manifest_path}
        for road in manifest["items"]:
            for prefix in (WORKDAY_PREFIX, WEEKEND_PREFIX):
                name = f"{prefix}{road}.json"
                files[f"{SCHEDULE}/{name}"] = Path(self.path) / name
        if self._unchanged(previous, revision, files):
            return False

        with read_lock():
            template = previous is None and last_sources().get(manifest_name) == "install"
            local = None
            if not template and Path(self.manifest_path).exists():
                local = load_time_schedule_manifest(self.manifest_path)
        if local and manifest["version"] < local["version"]:
            raise ValueError(f"Nacos conflict: old manifest version={manifest['version']} local={local['version']}")
        updates, incoming = {}, {manifest_name: manifest}
        for road, item in manifest["items"].items():
            prior = local and local["items"].get(road)
            if prior and item["version"] < prior["version"]:
                raise ValueError(f"Nacos conflict: old schedule {road} revision={item['version']}")
            if previous and prior == item:
                continue
            schedule = self._fetch_schedule(road, item)
            updates[road] = schedule
            incoming[f"{SCHEDULE}/{WORKDAY_PREFIX}{road}.json"] = schedule["workday"]
            if schedule["weekend"] is not None:
                incoming[f"{SCHEDULE}/{WEEKEND_PREFIX}{road}.json"] = schedule["weekend"]
        if updates and self._get_config().get("content") != content:
            raise ValueError("Nacos schedule manifest changed while reading the schedules")

        def apply():
            for road, schedule in updates.items():
                if local and local["items"].get(road) == manifest["items"][road]:
                    # 首次迁入时不能只看旧版清单和工作日文件是否存在。
                    current = load_time_schedule_config(road, self.path)
                    if not current or any(schedule[key] is not None and schedule[key] != current[key]
                                          for key in ("workday", "weekend")):
                        raise ValueError(f"Nacos conflict: local schedule drift road={road} revision={revision}")
                apply_time_schedule_config(schedule, schedule_dir=self.path)
            for road in manifest["items"]:
                if load_time_schedule_config(road, self.path) is None:
                    raise ValueError(f"missing schedule for {road}")
            save_time_schedule_manifest(manifest, path=self.manifest_path)

        self._publish(previous, revision, files, apply, incoming)
        self._versions = {road: item["version"] for road, item in manifest["items"].items()}
        LOGGER.info("Nacos schedule manifest version=%s revision=%s updates=%s",
                    manifest["version"], revision, len(updates))
        return True

    def sync_once(self):
        if not self.configured:
            raise RuntimeError("NACOS_PASSWORD is not set")

        previous = self._baseline()
        response = self._get_config()
        content = response.get("content")
        if not isinstance(content, str):
            raise ValueError("Nacos response does not contain manifest content")

        remote_md5 = response.get("md5") or hashlib.md5(
            content.encode("utf-8")
        ).hexdigest()
        if _shared():
            if not self._sync_shared(previous, content):
                return False
            self._remote_md5 = remote_md5
            return True
        if remote_md5 == self._remote_md5:
            return False

        manifest = validate_time_schedule_manifest(json.loads(content))
        changed_count = 0
        failures = []
        for cross_id, item in manifest["items"].items():
            if self._versions.get(cross_id) == item["version"]:
                continue
            try:
                schedule = self._fetch_schedule(cross_id, item)
                apply_time_schedule_config(schedule, schedule_dir=self.path)
                self._versions[cross_id] = item["version"]
                changed_count += 1
                LOGGER.info(
                    "Nacos time schedule applied: cross_id=%s data_id=%s workday_path=%s weekend_path=%s",
                    cross_id, item["data_id"],
                    os.path.join(self.path, f"{WORKDAY_PREFIX}{cross_id}.json"),
                    os.path.join(self.path, f"{WEEKEND_PREFIX}{cross_id}.json")
                    if schedule["weekend"] is not None else None,
                )
            except Exception as exc:
                failures.append(f"{cross_id}: {exc}")

        if failures:
            raise ValueError(
                "failed time schedule updates: " + "; ".join(failures[:10])
            )

        save_time_schedule_manifest(manifest, path=self.manifest_path)
        self._remote_md5 = remote_md5
        LOGGER.info(
            "Nacos time schedule manifest version %s synchronized; "
            "%s intersection configs updated",
            manifest["version"],
            changed_count,
        )
        return True
