"""受信安装树的一次性移交。使用指定 Python 3.11 -I -B -S，禁止从源实例导入。"""
from contextlib import contextmanager, ExitStack
from datetime import date, datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time

if __package__:
    from . import check, data, materials as m
else:
    if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):
        raise SystemExit("需用可信解释器 -I -B -S 运行独立工具")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from root_move import check, data, materials as m


def _sync(folder):
    fd = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(dest, raw):
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(handle.name, dest)
    _sync(dest.parent)


def _fingerprint(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def _settings(path):
    # 只接受发布工具生成的单行值，不加载到当前解释器，也不用 shell source。
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        value = value.strip()
        m.require(sep and key.startswith(("AITC_", "NACOS_")) and key.isidentifier()
                  and key not in values, "发现未核实的环境配置")
        if value.startswith(("'", '"')):
            m.require(value.count(value[0]) == 2 and value.endswith(value[0]), "请核对环境引号")
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].strip()
        values[key] = value
    m.require(values.get("AITC_DATA_ROOT") == "../shared"
              and values.get("AITC_EXPERIENCE_VERSIONS_DIR") == "../shared/experience_versions",
              "部署根或经验路径不匹配")
    return values


@contextmanager
def _lock(directory):
    m.trusted(directory)
    with data._directory(directory) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _copy_version(source, version, expected):
    """只改新树的受管数据。未在最终清单出现的包内模板或预备副本不留在运行位置。"""
    names = {k.removeprefix("version/"): v for k, v in expected.items() if k.startswith("version/")}
    for rel in data.version_files(version) - names.keys():
        (version / rel).unlink()
    for rel, sha in names.items():
        item = version / rel
        item.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        m.trusted(item.parent)
        if not item.exists() or m.digest(item) != sha:
            # 长日志以固定大小流式复制。
            with (source / rel).open("rb") as src, tempfile.NamedTemporaryFile(dir=version.parent / ".root-move", delete=False) as out:
                shutil.copyfileobj(src, out, 1 << 20)
                out.flush()
                os.fsync(out.fileno())
            os.replace(out.name, item)
            _sync(item.parent)
        m.require(m.digest(item) == sha, "同版运行配置回读不符")
    m.require(data.version_files(version) == names.keys(), "安装副本混入源端不存在的数据")


def _fixed_files(version, approved, python):
    m.binding(version, python)
    mutable = data.version_files(version)
    for rel in mutable:
        m.trusted(version / rel, folder=False)
    for name in (".aitc-maintenance.lock", ".aitc-backfill"):
        path = version / name
        if os.path.lexists(path):
            m.require(name != ".aitc-backfill", "目标出现未经确认的补训标记")
            m.trusted(path, folder=False)
    for rel, sha in approved.items():
        if (rel in mutable or rel in data._CONFIG or rel.startswith(data._SCHEDULE + "/")
                or rel.startswith("datahub/runtime/")):
            continue
        entry = version / rel
        m.trusted(entry, folder=False)
        m.require(m.digest(entry) == sha, "清洁安装材料发生变化")


def _durable(tree):
    for parent, _, files in os.walk(tree, topdown=False, onerror=_raise):
        for name in files:
            with (Path(parent) / name).open("rb") as handle:
                os.fsync(handle.fileno())
        _sync(parent)


def _raise(exc):
    raise exc


def _check_publish(stage, receipt):
    pending = stage / "publish"
    expected = {name[7:]: sha for name, sha in receipt["files"].items() if name.startswith("shared/")}
    prefix = Path(receipt["pool"]).relative_to("shared") / "experience_pool"
    for leaf in ("online_experience", "online_experience_samples"):
        expected[str(prefix / (leaf + ".json.lock"))] = hashlib.sha256(b"").hexdigest()
    m.require(m.inventory(pending) == expected, "待启用数据与停写凭据不一致")


def _space(files, site, snapshot):
    packages = sum((site.material / version / rel).stat().st_size
                   for version, items in files.items() for rel in items)
    # 两个同版副本、后续升级和回退环境，加上预备、最终、恢复及在线工作副本。
    m.capacity(site, max(2 << 30, packages * 10) + snapshot["bytes"] * 6)


def _history_start():
    # 预测最多需要前 10 个工作日，另留当天已写数据。跨夜使用准备时的下界。
    return datetime.now(timezone(timedelta(hours=8))).date() - timedelta(days=14)


class Transfer:
    def __init__(self, site):
        self.site = site
        self.origin = site.source / m.OLD
        self.first = site.target / m.OLD
        self.reserve = site.target / m.RESERVE
        self.work = site.target / ".root-move"
        self.shared = site.target / "shared"
        self.path = self.work / "state.json"
        self.state = {}
        self.since = None
        self.host = os.uname().nodename

    def _save(self, phase, **fields):
        self.state.update(fields, phase=phase)
        _write(self.path, json.dumps(self.state, sort_keys=True).encode())

    def _load(self, phases, *, status=False):
        m.trusted(self.path, folder=False)
        self.state = json.loads(self.path.read_bytes(), object_pairs_hook=m.unique_fields)
        m.require(self.state["phase"] in phases, "当前交接阶段不允许该操作，请查 status")
        legacy = status and "host" not in self.state and self.state["identity"] == self.legacy_identity
        if not legacy:
            m.require(self.state.get("host") == self.host, "主机与准备阶段不符，保留现场")
            m.require(self.state["identity"] == self.identity, "实例、解释器或可信清单已改变")

    def _observe(self, online):
        site = self.site
        check.check_handoff(site.target)
        if not os.path.lexists(self.shared):
            check.check_handoff(site.source)
        return check.inspect_instance(site.source, site.target, online=online, expected_env=self.env,
                                      http_port=site.http, tcp_port=site.tcp)

    def _source(self):
        ids = []
        for folder in (self.site.source, self.origin, self.site.source / "shared"):
            with data._directory(folder) as fd:
                info = os.fstat(fd)
                ids.append([info.st_dev, info.st_ino])
        for rel in ("release-info.json", ".env"):
            path = self.origin / rel
            info = path.lstat()
            m.require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 1 << 20,
                      "旧版来源记录不可核实")
            with data._source_file(path, data._identity(info)) as stream:
                m.require(hashlib.file_digest(stream, "sha256").hexdigest() == self.files[m.OLD][rel],
                          "旧版来源或环境与受信同版不符，禁止执行原目录程序")
        return ids

    def _locks(self):
        return (self.origin / ".aitc-maintenance.lock", self.site.source / "shared/.aitc-start.lock")

    def _snapshot(self, online):
        stage = Path(tempfile.mkdtemp(prefix="pre-" if online else "end-", dir=self.work))
        result = data.copy_snapshot(self.origin, self.first, stage, online=online, since=self.since)
        _write(stage / "receipt.json", json.dumps(result, sort_keys=True).encode())
        _durable(stage)
        return stage, result

    def _prepare(self, readonly):
        site = self.site
        exists = os.path.lexists(site.target)
        if exists:
            self._load({"preparing", "prepared"})
            m.require(not os.path.lexists(self.shared), "准备期间已存在正式数据")
        original = self._source()
        for lock in self._locks():
            info = lock.lstat()
            m.require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "原服务启动锁缺失或不独立")
            with data._source_file(lock, data._identity(info)) as handle:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        m.require(os.access(site.python, os.X_OK), "解释器不可执行")
        writer = self._observe(self.origin)
        scope = {}
        if site.history == "essential-v1":
            self.since = _history_start()
            scope = dict(history=site.history, history_since=self.since.isoformat())
        snap = data.inspect(self.origin, self.first, online=True, since=self.since)
        m.require(writer["experience_root"] == str(site.source / snap["pool"]), "在用经验来源不符")
        _space(self.files, site, snap)
        if readonly:
            return dict(phase="checked", host=self.host, writer=writer, bytes=snap["bytes"], may_stop=False,
                        retained_archives=snap.get("retained_archives", []), **scope)
        self.state.update(identity=self.identity, host=self.host, original=original, writer=writer,
                          phase="preparing", **scope)
        if exists:
            self._save("preparing")
        else:
            # 首份记录和目录同时可见。首写中断只留下私有暂存，不接管无记录的既有树。
            stage = Path(tempfile.mkdtemp(prefix=".initial-", dir=site.target.parent))
            (stage / self.work.name).mkdir(mode=0o700)
            _write(stage / self.work.name / self.path.name, json.dumps(self.state, sort_keys=True).encode())
            _sync(stage)
            m.require(not os.path.lexists(site.target), "准备目标已被占用")
            stage.rename(site.target)
            _sync(site.target.parent)
        for version in (self.first, self.reserve):
            if os.path.lexists(version):
                # 仅在尚未交接的私有目标保全中断现场，另建干净环境。
                m.trusted(version)
                version.rename(Path(tempfile.mkdtemp(dir=self.work)) / version.name)
            m.install(site, version.name, self.files)
        stage, snap = self._snapshot(True)
        _copy_version(stage / "version", self.reserve, snap["files"])
        for version in (self.first, self.reserve):
            _fixed_files(version, self.files[m.OLD], site.python)
        m.require(original == self._source() and writer == self._observe(self.origin)
                  and writer["experience_root"] == str(site.source / snap["pool"]),
                  "准备期间实例或在用经验发生变化")
        self._save("prepared", prepared_ns=time.time_ns(), backup=stage.name,
                   backup_digest=m.digest(stage / "receipt.json"))
        return dict(phase="prepared", host=self.host, writer=writer, bytes=snap["bytes"], may_stop=True,
                    retained_archives=snap.get("retained_archives", []), **scope)

    @contextmanager
    def _stopped(self):
        with ExitStack() as stack:
            guards = []
            locks = self._locks()
            if os.path.lexists(self.shared):
                try:
                    self.site.source.lstat()
                except FileNotFoundError:
                    locks = ()  # 旧根已整棵退役，仍需双根扫描和端口排他。
            for path in locks:
                info = path.lstat()
                m.require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "旧版锁无效")
                parent = stack.enter_context(data._directory(path.parent))
                fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                stack.callback(os.close, fd)
                # 旧脚本在尝试 flock 前会先截断这把锁，只以其物理身份判断替换。
                m.require(os.path.samestat(os.fstat(fd), info), "停写锁已被替换")
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                guards.append((path, info))
            self._observe(None)
            def confirm():
                self._observe(None)
                m.require(all(os.path.samestat(info, path.lstat()) for path, info in guards),
                          "停写锁已被替换")
            yield confirm

    def _launch(self, version, phase, confirm):
        _fixed_files(version, self.files[m.OLD], self.site.python)
        m.inventory(self.shared)
        confirm()
        env = m.clean_env(self.site)
        env.pop("AITC_PYTHON")
        subprocess.run(["/bin/bash", "tools/start.sh"], cwd=version, env=env,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=True, timeout=125)
        self._save(phase, writer=self._observe(version))
        return dict(phase=phase, writer=self.state["writer"])

    def _verify_backup(self):
        backup = self.work / self.state["backup"] / "receipt.json"
        m.require(m.digest(backup) == self.state["backup_digest"], "预备备份凭据不符")
        if self.site.history == "essential-v1":
            self.since = date.fromisoformat(self.state["history_since"])
            m.require(self.since <= _history_start() and
                      json.loads(backup.read_bytes())["history_since"] == self.since.isoformat(),
                      "历史范围与准备凭据不一致")

    def _verify_source(self, snapshot):
        m.require(self._source() == self.state["original"], "原数据根已被替换")
        current = data.inspect(self.origin, self.first, since=self.since)
        data.require_unchanged(snapshot["source"], current["source"], "原数据发生变动，保留现场并核对来源")

    def _switch(self):
        self._load({"prepared", "syncing", "staged"})
        m.require(self._source() == self.state["original"], "原数据根已被替换")
        m.require(not os.path.lexists(self.shared), "数据已启用，禁止重新从旧根复制")
        self._verify_backup()
        with self._stopped() as confirm:
            for version in (self.first, self.reserve):
                _fixed_files(version, self.files[m.OLD], self.site.python)
            self._save("syncing")
            stage, snap = self._snapshot(False)
            for version in (self.first, self.reserve):
                _copy_version(stage / "version", version, snap["files"])
            pending = stage / "publish"
            shutil.copytree(stage / "shared", pending)
            for rel in ("online_experience", "online_experience_samples"):
                (stage / "publish" / Path(snap["pool"]).relative_to("shared") /
                 "experience_pool" / (rel + ".json.lock")).touch(mode=0o600, exist_ok=False)
            _check_publish(stage, snap)
            _durable(pending)
            _sync(stage)
            self._save("staged", final=stage.name, receipt=m.digest(stage / "receipt.json"))
            self._verify_source(snap)
            confirm()
            # 先持久记录意图。此后绝不再从旧根同步，含 rename 失败或启动前断电。
            self._save("starting")
            m.require(not os.path.lexists(self.shared), "目标在核验期间已被占用")
            pending.rename(self.shared)
            _sync(self.site.target)
            return self._launch(self.first, "running", confirm)

    def _recover(self):
        self._load({"starting", "running", "recovering", "reserve-starting"})
        pending_start = self.state["phase"]
        reserve = pending_start == "reserve-starting"
        if pending_start in ("starting", "reserve-starting") and os.path.lexists(self.shared):
            version = self.reserve if reserve else self.first
            try:
                writer = self._observe(version)
            except ValueError:
                # 下方必须重新证明双根均停写。任何不可见、冲突、占用仍会阻止恢复。
                pass
            else:
                _fixed_files(version, self.files[m.OLD], self.site.python)
                self._save("recovered" if reserve else "running", writer=writer)
                return dict(phase=self.state["phase"], writer=writer)
        with self._stopped() as confirm:
            final = self.work / self.state["final"]
            m.require(m.digest(final / "receipt.json") == self.state["receipt"], "最终凭据不符")
            if not os.path.lexists(self.shared):
                m.require(self.state["phase"] == "starting" and (final / "publish").is_dir(),
                          "缺少已启用的共享数据")
                # 记录 starting 到首次发布之间断线。旧根可能短暂恢复过写入，不能接管过期副本。
                self._verify_backup()
                receipt = json.loads((final / "receipt.json").read_bytes())
                _check_publish(final, receipt)
                _fixed_files(self.first, self.files[m.OLD], self.site.python)
                expected = {k: v for k, v in receipt["files"].items() if k.startswith("version/")}
                actual = {"version/" + rel: m.digest(self.first / rel) for rel in data.version_files(self.first)}
                data.require_unchanged(expected, actual, "启用前安装副本变动，保留现场")
                self._verify_source(receipt)
                confirm()
                m.require(not os.path.lexists(self.shared), "目标在核验期间已被占用")
                (final / "publish").rename(self.shared)
                _sync(self.site.target)
            # 保留新根的最新配置与在用池，启动过的实例不得从旧根倒灌。
            current = self.reserve if reserve else self.first
            # 仅计算摘要，检查路径从不创建。待恢复副本可能已写入，不可反向覆盖。
            probe = self.site.target.parent / ".restore-check" / current.name
            snap = data.inspect(current, probe)
            if not reserve:
                self._save("recovering")
                _copy_version(self.first, self.reserve, snap["files"])
            m.require(data.inspect(current, probe) == snap, "恢复中检测到写入")
            self._save("reserve-starting")
            return self._launch(self.reserve, "recovered", confirm)

    def execute(self, action):
        site = self.site
        m.capacity(site, 0)
        with _lock(site.target.parent):
            self.files = m.verify(site)
            binding = vars(site).copy()
            if site.history == "all":
                binding.pop("history")  # 保留旧交接记录的状态查询。
            if site.upgrade == m.NEXT:
                binding.pop("upgrade")  # 保留旧双版本的查询指纹
            self.legacy_identity = _fingerprint([binding, self.files])
            self.identity = _fingerprint([self.legacy_identity, self.host])
            self.env = _settings(site.material / m.OLD / ".env")
            m.require(_settings(site.material / site.upgrade / ".env") == self.env, "两版环境或 Nacos 不一致")
            if action in ("prepare", "check"):
                return self._prepare(action == "check")
            if action == "switch":
                return self._switch()
            if action == "recover":
                return self._recover()
            if action == "wait-exit":
                self._load({"prepared"})
                result = check.wait_exit(self.state["writer"])
                if result["outcome"] == "exited":
                    self._observe(None)
                return dict(phase="prepared", host=self.host, may_stop=False, **result)
            if action == "probe":
                self._load({"prepared", "running", "recovered", "upgrade-ready"})
                writer = self.state["writer"]
                version = Path(writer["cwd"])
                m.require(self._observe(version) == writer, "探测前写入者变化")
                result = check.probe_http(site.http)
                m.require(self._observe(version) == writer, "探测期间写入者变化")
                return dict(phase=self.state["phase"], host=self.host, may_stop=False, **result)
            if action == "status":
                self._load({"preparing", "prepared", "syncing", "staged", "starting", "running",
                            "recovering", "reserve-starting", "recovered", "upgrading", "upgrade-ready"}, status=True)
                result = dict(phase=self.state["phase"], host=self.host, prepared_host=self.state.get("host"),
                              last_verified=self.state["writer"], may_stop=False)
                if self.state["phase"] in ("running", "recovered"):
                    result["current_verified"] = self._observe(Path(self.state["writer"]["cwd"]))
                return result
            m.require(action == "upgrade-ready", "未知操作")
            self._load({"running", "recovered", "upgrading"})
            version = Path(self.state["writer"]["cwd"])
            writer = self._observe(version)
            pending = site.target / site.upgrade
            if os.path.lexists(pending):
                m.require(self.state["phase"] == "upgrading", "目标升级版本已存在")
                m.trusted(pending)
                pending.rename(Path(tempfile.mkdtemp(dir=self.work)) / site.upgrade)
            self._save("upgrading")
            m.install(site, site.upgrade, self.files)
            m.require(self._observe(version) == writer, "准备升级时写入者改变")
            self._save("upgrade-ready", writer=writer)
            return dict(phase="upgrade-ready", may_stop=False)


def main():
    os.umask(0o077)
    try:
        m.require(os.geteuid() == os.getegid() == 0 and len(sys.argv) == 2,
                  "请由 root 调用独立工具并指定一项操作")
        site = m.Site.load(Path(__file__).resolve().parents[1])
        m.require(Path(sys.executable).resolve() == site.python, "工具解释器与预定来源不一致")
        result = Transfer(site).execute(sys.argv[1])
        print(json.dumps(result, ensure_ascii=False))
        if result.get("outcome") not in (None, "http_200", "exited"):
            return 1
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        reason = str(exc) if type(exc) is ValueError else type(exc).__name__
        print("迁根未通过，禁止停旧或强行启动。保留原件与交接记录。", reason, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
