"""仅由 verify_root_move.sh 在私有根内执行。区分历史源码、编译候选与双原件，均使用合成数据。"""
from datetime import date, datetime, timedelta
import fcntl
import http.client
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tarfile
import zipfile
import time
from zoneinfo import ZoneInfo


def sandbox():
    if not (__debug__ and os.getpid() == 1 and os.geteuid() == os.getegid() == 0
            and sys.version_info[:2] == (3, 11) and sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):
        raise SystemExit("只能在隔离演练入口运行")
    uid, mode, old, label, target, digest, sha = sys.argv[1:]
    assert int(uid) > 0 and Path("/proc/self/uid_map").read_text().split() == ["0", uid, "1"]
    assert Path("/proc/self/root").readlink() == Path("/") and not Path("/srv/shared").exists()
    assert any(row.split()[1:3] == ["/", "tmpfs"] for row in Path("/proc/mounts").read_text().splitlines())
    assert Path(sys.executable).resolve(strict=True).is_relative_to("/opt/python")
    assert socket.if_nameindex() == [(1, "lo")] and len(list(Path("/proc").glob("[0-9]*"))) == 1
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        arg = struct.pack("16sH22x", b"lo", 0)
        flags = struct.unpack("16sH22x", fcntl.ioctl(sock, 0x8913, arg))[1]
        fcntl.ioctl(sock, 0x8914, struct.pack("16sH22x", b"lo", flags | 1))
    print(json.dumps(dict(mode=mode, mapped_from=uid, sha=sha, python=sys.version.split()[0], synthetic=True)))
    return mode, sha, (old, label, target, digest)


MODE, HELPER_SHA, EXPECTED_PAIR = sandbox()
HELPER = Path("/srv/aitc/helper")
sys.path.insert(0, str(HELPER))
from root_move import data, materials as m

PYTHON = Path(sys.executable).resolve(strict=True)
ENV = dict(PATH=f"{PYTHON.parent}:/usr/sbin:/usr/bin:/sbin:/bin", HOME="/root", LANG="C.UTF-8",
           TZ="Asia/Shanghai", OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", SUDO_UID="1000")
HTTP, TCP = 27811, 27812
MATERIAL = HELPER.parent / "material"
BASE = HELPER.parent / "TLSserver"
SOURCE = Path("/home/user/Server_AITC/TLSserver")
ORIGINALS = Path("/root/originals")
RELEASE_PAIR = EXPECTED_PAIR[1] == m.RELEASE
ESSENTIAL = RELEASE_PAIR and MODE == "direct"
assert ORIGINALS.exists() == RELEASE_PAIR and not (RELEASE_PAIR and Path("/root/build.tar").exists())
UPGRADE = m.RELEASE if RELEASE_PAIR else m.FIX if Path("/root/build.tar").is_file() else m.NEXT
OLD, FIRST, RESERVE, NEW = SOURCE / m.OLD, BASE / m.OLD, BASE / m.RESERVE, BASE / UPGRADE
# 仅限 tmpfs，版本号是合成标识，commit 使用本次实测 SHA。
DEV = BASE / "AITC-V3.0.9999.1"
SHARED = BASE / "shared"
ACTIVE = SHARED / ".aitc-upgrade/active.json"
STATE = BASE / ".root-move/state.json"
START = time.monotonic()
ROAD = "1700125"


def log(event, **fields):
    print(json.dumps(dict(event=event, elapsed=round(time.monotonic() - START, 3), **fields), sort_keys=True))


def read(path):
    return json.loads(path.read_bytes())


def write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, sort_keys=True))


def experience(count):
    # 与回环路口隔离。1700344 北向 2 号车道为 1B，两个版本均可验证。
    return {"1700344": {"U": {"50": [0, 0, count, 0, 0, 0, 0, 0, 0, 0]}}}


def synthetic_env(version):
    (version / ".env").write_text(f"""AITC_TCP_HOST=127.0.0.1
AITC_HTTP_HOST=127.0.0.1
AITC_DATA_ROOT=../shared
AITC_EXPERIENCE_VERSIONS_DIR=../shared/experience_versions
AITC_RUN_MODE=replay
AITC_TCP_PORT={TCP}
AITC_HTTP_PORT={HTTP}
AITC_ENABLE_CONFIG_SYNC=0
AITC_ENABLE_PREDICTION_SCHEDULER=0
AITC_EXPERIENCE_POOL_ENABLED=0
AITC_LLM_ENABLED=0
AITC_PLAN_BRIDGE_ENABLED=0
AITC_DECISION_INTERVAL_SECONDS=10
AITC_RESULT_SEND_INTERVAL_SECONDS=2
""")


def original_pair(site):
    """导入时验证完整原件。原始环境仅作一致性核对，绝不交给业务进程。"""
    from root_move.cli import _settings

    assert m.RELEASE_SHA256.keys() == site.commits.keys()
    approvals = {name: dict(path=str(ORIGINALS / (name + ".zip")), sha256=sha)
                 for name, sha in m.RELEASE_SHA256.items()}
    assert {p.name for p in ORIGINALS.iterdir()} == {name + ".zip" for name in approvals}
    MATERIAL.rmdir()  # shell 只交付两份未解包 ZIP，拒绝混入任何预置材料。
    write(HELPER / "approval.json", approvals)
    invoke(HELPER, PYTHON, "-I", "-B", "-S", HELPER / "root_move/import_kit.py")
    assert m.Site.load(HELPER) == site
    original = m.verify(site)
    assert _settings(MATERIAL / m.OLD / ".env") == _settings(MATERIAL / UPGRADE / ".env"), "原件环境不一致"

    # 保留导入结果，单独构造运行副本，不复制原始 .env、不改版本标识或离线依赖。
    approved = HELPER.parent / "approved"
    MATERIAL.rename(approved)
    shutil.copytree(approved, MATERIAL, ignore=shutil.ignore_patterns(".env"))
    files = read(approved / "manifest.json")
    assert files == original
    for name in site.commits:
        version = MATERIAL / name
        synthetic_env(version)
        files[name] = {**original[name], ".env": m.digest(version / ".env")}
    write(MATERIAL / "manifest.json", files)
    assert m.verify(site) == files
    # 此处只移除临时私有根内的敏感副本，宿主原件从未挂入；启动前仅留下合成环境。
    for name in site.commits:
        (approved / name / ".env").unlink()
        (ORIGINALS / (name + ".zip")).unlink()
    ORIGINALS.rmdir()
    log("import", files=sum(map(len, files.values())), synthetic_zip=False, original_env_equal=True,
        isolated_changes=[".env"], original_manifest=m.digest(approved / "manifest.json"))


def synthetic_pair(site):
    manifest = {}
    assert {p.name for p in MATERIAL.glob("AITC-V*")} == site.commits.keys()
    wheels = sorted(Path("/opt/wheels").glob("*.whl"))
    if UPGRADE == m.FIX:
        rows = Path("/root/wheels.sha256").read_text().splitlines()
        wheels = []
        for row in rows:
            digest, name = row.split()
            assert name == Path(name).name and name.endswith(".whl")
            wheel = Path("/opt/wheels") / name
            assert not wheel.is_symlink() and m.digest(wheel) == digest
            wheels.append(wheel)
        assert len(set(wheels)) == len(wheels) > 0
    for name, commit in site.commits.items():
        version = MATERIAL / name
        synthetic_env(version)
        identity = dict(version=name.removeprefix("AITC-V"), commit=commit)
        if name == m.FIX:
            assert read(version / "release-info.json") == identity
        else:
            write(version / "release-info.json", identity)
        folder = version / "offline_wheels"
        folder.mkdir()
        (version / "requirements.txt").rename(folder / "requirements.txt")
        for wheel in wheels:
            assert wheel.is_file() and not wheel.is_symlink()
            shutil.copyfile(wheel, folder / wheel.name)
        manifest[name] = m.inventory(version)
    write(MATERIAL / "manifest.json", manifest)
    # 只在隔离根内拼装两个不可发布的合成输入，模拟不可信的上传暂存区。
    fixture = Path("/root/source-fixture")
    MATERIAL.rename(fixture)
    approvals = {}
    for name, files in manifest.items():
        upload = Path("/tmp") / (name + ".zip")
        with zipfile.ZipFile(upload, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
            for rel in files:
                entry = zipfile.ZipInfo(name + "/" + rel)
                entry.external_attr = 0o644 << 16
                archive.writestr(entry, (fixture / name / rel).read_bytes(),
                                 compress_type=zipfile.ZIP_DEFLATED, compresslevel=1)
        approvals[name] = dict(path=str(upload), sha256=m.digest(upload))
    write(HELPER / "approval.json", approvals)
    invoke(HELPER, PYTHON, "-I", "-B", "-S", HELPER / "root_move/import_kit.py")
    imported = m.Site.load(HELPER)
    assert imported == site and m.verify(imported) == manifest
    log("import", files=sum(map(len, manifest.values())), synthetic_zip=True)


def setup():
    assert not SOURCE.exists() and not BASE.exists()
    if MODE == "direct":
        assert UPGRADE in m.REPAIRED and not (MATERIAL / m.NEXT).exists() and not Path("/root/development").exists()
    site = m.Site(SOURCE, BASE, MATERIAL, PYTHON, HTTP, TCP, UPGRADE,
                  history="essential-v1" if ESSENTIAL else "all")
    receipt = site.rehearsal_identity(*EXPECTED_PAIR)
    write(HELPER / "instance.json", dict(source=str(SOURCE), target=str(BASE), material=str(MATERIAL),
                                         python=str(PYTHON), http=HTTP, tcp=TCP, upgrade=UPGRADE, history=site.history))
    if RELEASE_PAIR:
        original_pair(site)
    else:
        synthetic_pair(site)
    log("version_verified", mode=MODE, helper_commit=HELPER_SHA, synthetic=True,
        synthetic_zip=not RELEASE_PAIR, **receipt)
    # 旧目录混合属主由 verify_deploy_permissions 单独核验。这里仅构造 0777 源，不修改迁入后的任何权限。
    origin = FIRST if MODE in ("blocked", "retry") else OLD
    shutil.copytree(MATERIAL / m.OLD, origin)
    shared = origin.parent / "shared"
    for rel in ("", "experience_pool", "experience_versions", "datahub", "logs_data", "experience_reviews"):
        path = shared / rel
        path.mkdir()
        if origin == OLD:
            path.chmod(0o777)
    period = dict(start="00:00", end="24:00", program="2", stage_numbers=["3", "4", "1"],
                  phase_times=[45, 25, 50], schedule_id="1")
    write(shared / "datahub/runtime/controller_timetable.json",
          dict(roads={ROAD: [period]}, issues={}, stage_chains={ROAD: {"2": period["stage_numbers"]}}))
    table = shared / "experience_pool/online_experience.json"
    sample = table.with_name("online_experience_samples.json")
    snap = shared / "experience_versions/experience_demo.json"
    prev = snap.with_name("experience_demo_previous.json")
    for p in (table, snap, prev):
        write(p, experience(1 if p == prev else 2) if MODE == "direct" else {})
    write(sample, dict(roads={}, state={}))
    for p in (table, sample):
        Path(str(p) + ".lock").touch()
    write(snap.with_name("active_manifest.json"), dict(schema_version=1, release_id="demo",
          runtime_path=str(table), version_path=str(snap), rollback_version_path=str(prev),
          active_sha256=data._canonical(read(snap)), previous_sha256=data._canonical(read(prev))))
    log("sources", manifest=m.digest(MATERIAL / "manifest.json"), source_mode=oct(stat.S_IMODE(shared.stat().st_mode)))
    return origin


def invoke(folder, *args, rc=0):
    p = subprocess.run(args, cwd=folder, env=ENV, stdin=subprocess.DEVNULL, timeout=480,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if p.returncode != rc:
        if RELEASE_PAIR:
            raise RuntimeError((folder.name, Path(args[0]).name, p.returncode))
        raise RuntimeError((Path(args[0]).name, p.returncode, p.stdout[-600:]))
    return p.stdout


def cli(action, *, reject=False, background=False):
    args = (PYTHON, "-I", "-B", "-S", HELPER / "root_move/cli.py", action)
    if background:
        return subprocess.Popen(args, cwd=HELPER, env=ENV, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    output = invoke(HELPER, *args, rc=1 if reject else 0)
    if reject:
        assert "禁止停旧" in output
        log("rejected", action=action)
    else:
        result = json.loads(output)
        log(action, phase=result["phase"], may_stop=result.get("may_stop"))
        return result


def audit(when, root=BASE):
    counts = {}
    for p in (root, *root.rglob("*")):
        try:
            s = p.lstat()
        except FileNotFoundError:
            continue  # 运行期原子替换的临时文件
        assert (s.st_uid, s.st_gid) == (0, 0)
        if stat.S_ISLNK(s.st_mode):
            target = p.resolve(strict=True)
            assert target.is_relative_to(root) or target == PYTHON
            continue
        assert not s.st_mode & 0o022
        if stat.S_ISDIR(s.st_mode):
            assert "system.posix_acl_default" not in os.listxattr(p)
        else:
            assert stat.S_ISREG(s.st_mode)
        mode = oct(stat.S_IMODE(s.st_mode))
        counts[mode] = counts.get(mode, 0) + 1
    log("ownership", after=when, counts=counts, uid=0)


def writer(version):
    """PID 1 只处理本次演练亲自创建或收养的子进程。"""
    found = []
    for pid in Path("/proc/1/task/1/children").read_text().split():
        proc = Path("/proc") / pid
        if (proc / "cmdline").read_bytes().split(b"\0")[1:-1] in ([b"Server_AITC.py"], [b"-s", b"Server_AITC.py"]):
            assert proc.stat().st_uid == 0 and (proc / "cwd").readlink() == version
            assert (proc / "exe").readlink() == PYTHON
            found.append(int(pid))
    if version is None:
        assert not found
        return
    pid, = found
    m.binding(version, PYTHON)
    return pid


def stop(version):
    pid = writer(version)
    fd = os.pidfd_open(pid)
    try:
        assert writer(version) == pid
        signal.pidfd_send_signal(fd, signal.SIGTERM if version in (NEW, DEV) else signal.SIGINT)
    finally:
        os.close(fd)
    limit = time.monotonic() + 45
    while time.monotonic() < limit:
        done, code = os.waitpid(pid, os.WNOHANG)
        if done:
            assert done == pid and code == 0
            return writer(None)
        time.sleep(.1)
    raise TimeoutError("service stop")


def api(endpoint, **payload):
    conn = http.client.HTTPConnection("127.0.0.1", HTTP, timeout=10)
    try:
        conn.request("POST" if payload else "GET", "/" + endpoint, json.dumps(payload) if payload else None,
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        value = json.loads(response.read())
        assert response.status == 200 and value["status"] == "success"
        return value
    finally:
        conn.close()


def pair(version):
    root = SHARED / "config" if version in (NEW, DEV) else version
    state = {name: api(name + "?full=true")["items"] for name in ("cross_info", "road_info")}
    for name, items in state.items():
        assert items == read(root / "lib" / (name + ".json"))
    return state


def edit(road, seconds):
    phase = dict(phase=["U", "L"], min_pass_time=[seconds, 25], max_pass_time=[100, 100],
                 platform_min_pass_time=[seconds, 25], platform_max_pass_time=[100, 100], phase_weight=[0, 0])
    assert api("road_info/update", Cross_id=road, road_info={"1": phase})["saved"]


def compiled(version, pid):
    """核实本次运行进程实际映射的模块。同版迁根、恢复及兼容副本均对照旧原件。"""
    if version == DEV or not (RELEASE_PAIR or version == NEW and UPGRADE == m.FIX):
        return
    name = UPGRADE if version == NEW else m.OLD
    origin = MATERIAL / name
    marker = "run_history" if version == NEW else "config"
    ext, = (version / "app").glob(marker + ".*so")
    assert not (version / "app" / (marker + ".py")).exists()
    release = read(version / "release-info.json")
    assert release == read(origin / "release-info.json")
    assert m.digest(version / "Server_AITC.py") == m.digest(origin / "Server_AITC.py")
    assert m.digest(ext) == m.digest(origin / ext.relative_to(version))
    maps = Path(f"/proc/{pid}/maps").read_text().splitlines()
    assert any("r-x" in row and row.endswith(" " + str(ext)) for row in maps)
    modules = {}
    if MODE == "direct" or RELEASE_PAIR:
        for line in maps:
            fields = line.split(maxsplit=5)
            if len(fields) != 6 or "r-x" not in fields[1]:
                continue
            path = Path(fields[5])
            if not path.is_relative_to(version):
                continue
            rel = path.relative_to(version)
            if rel.parts[0] == ".venv":
                continue
            assert not fields[5].endswith(" (deleted)")
            if path.suffix != ".so":
                continue
            info = path.stat()
            device = tuple(int(part, 16) for part in fields[3].split(":"))
            assert (os.major(info.st_dev), os.minor(info.st_dev)) == device and info.st_ino == int(fields[4])
            digest = m.digest(path)
            assert path.resolve(strict=True) == path and digest == m.digest(origin / rel)
            assert not path.with_name(path.name.split(".")[0] + ".py").exists()
            modules[str(rel)] = digest
        assert any(key.startswith("app/config.") for key in modules)
        assert str(ext.relative_to(version)) in modules
    log("mapped", pid=pid, version=version.name, marker=marker, sha256=m.digest(ext),
        business=release["commit"], extensions=len(modules), inventory=data._canonical(modules))


def direct_identity(version, pid, current):
    from root_move import cli as migration
    proof = migration.check.inspect_instance(SOURCE, BASE, online=version,
            expected_env=migration._settings(version / ".env"), http_port=HTTP, tcp_port=TCP)
    assert proof["pid"] == pid and proof["experience_root"] == str(version.parent / "shared")
    release = read(version / "release-info.json")
    assert release["commit"] == (m.FIX_COMMIT if version == NEW else m.COMMITS[m.OLD])
    origin = MATERIAL / (UPGRADE if version == NEW else m.OLD)
    assert m.digest(version / "Server_AITC.py") == m.digest(origin / "Server_AITC.py")
    assert not DEV.exists() and not (BASE / m.NEXT).exists()
    if version == NEW:
        journal = read(ACTIVE.with_name("handover.json"))
        assert journal["permit_id"] == journal["permit"]["permit_id"]
        assert journal["permit"]["release_target"] == release and journal["status"] == "listening"
        assert journal["permit"]["selected_pool"] == str(SHARED)
        assert stat.S_IMODE((SHARED / "export_daily.sh").stat().st_mode) == 0o600
        boot, = (path.parent for path in (SHARED / "server_logs").glob("*/server.log")
                 if (version / "server.log").samefile(path))
        run = read(boot / "run.json")
        assert run["boot_id"] == boot.name and run["release"] == release
        assert run["config_id"] == read(SHARED / "config_versions/active.json")["id"]
        archive = SHARED / "experience_history" / run["experience_id"]
        files = read(archive / "manifest.json")
        assert {"experience_versions/active_manifest.json", "experience_pool/online_experience.json"} <= files.keys()
        assert len(files) == 4
        for rel, digest in files.items():
            assert m.digest(SHARED / rel) == digest == m.digest(archive / "files" / rel)
        log("boot", config_id=run["config_id"], experience_id=run["experience_id"], pid=pid,
            permit_hash=data._canonical(journal["permit_id"]), boot_id=run["boot_id"])
    info = read(version.parent / "shared/experience_versions/active_manifest.json")
    log("identity", **proof, commit=release["commit"], config=data._canonical(current),
        green=current["road_info"].get("9900981", {}).get("1", {}).get("min_pass_time", [None])[0],
        experience=info["release_id"], active=info["active_sha256"], previous=info["previous_sha256"])


def online(version, expected=None, start=False, experience_version=None):
    if start:
        writer(None)
        invoke(version, "/bin/bash", "tools/start.sh")
    pid = writer(version)
    current = pair(version)
    if expected:
        assert current == expected
    compiled(version, pid)
    if version in (NEW, DEV):
        if version == NEW and UPGRADE in m.REPAIRED:
            from root_move import cli as migration
            migration.check._runtime(Path(f"/proc/{pid}"), version, migration._settings(version / ".env"), (HTTP, TCP))
        active = read(ACTIVE)
        assert active["pid"] == pid and active["service_uid"] == 0
        assert active["release"] == read(version / "release-info.json")
        assert read(ACTIVE.with_name("handover.json"))["commit"] == active
    if version.parent == BASE:
        info = read(SHARED / "experience_versions/active_manifest.json")
        if experience_version is not None:
            assert info == experience_version
        for field in ("runtime_path", "version_path", "rollback_version_path"):
            p = Path(info[field])
            key = "previous_sha256" if field == "rollback_version_path" else "active_sha256"
            assert p.resolve(strict=True) == p and p.is_relative_to(SHARED)
            assert data._canonical(read(p)) == info[key]
        if MODE == "direct":
            assert info["active_sha256"] != info["previous_sha256"]
        assert read(SHARED / "experience_pool/online_experience_samples.json") == {"roads": {}, "state": {}}
        audit(version.name)
    if MODE == "direct":
        direct_identity(version, pid, current)
    log("online", pid=pid, version=version.name, roads=len(current["road_info"]))
    return pid


def loopback(version, instrumented=None):
    """等同一轮的实际决策、发送日志和完整 TCP 帧，不以相同方案号代替同批关联。"""
    pid = writer(version) if instrumented is None else instrumented.pid
    cross = pair(version)["cross_info"][ROAD]
    camera, direction = next(iter(cross["jtll_ddbh"].items()))
    lane, movement = next(iter(cross["LaneNo"][direction].items()))
    root = version.parent / "shared/logs_data"
    offset = (version / "server.log").stat().st_size
    stamp = time.time_ns() // 1_000_000
    records = [dict(jtll_ddbh=camera, ycsb_cdbh=int(lane), ycsb_xsfx=movement, ts=stamp),
               dict(interId=ROAD, CrossId=ROAD, time=stamp, stagePlanNo="2", curStageNo="3", curStageRemainLen=20)]

    def rows(kind):
        for path in (root / kind).glob(f"*_{kind}.txt"):
            with path.open("rb") as src:
                for line in src:
                    if line.endswith(b"\n"):
                        yield json.loads(line)

    def batch(sent):
        with (version / "server.log").open("rb") as stream:
            stream.seek(offset)
            for line in stream:
                if b'"aitc.decision"' not in line or not line.endswith(b"\n"):
                    continue
                row = json.loads(line[line.index(b"{"):])
                if (row.get("intersection_id") == ROAD and row["batch_id"] == sent["AITC_DECISION_BATCH_ID"]
                        and (row.get("input_timestamp") or 0) >= stamp / 1000):
                    assert row["status"] == "published" and row["plan_sha256"] == sent["AITC_PLAN_SHA256"]
                    assert row["formatted_plan"] == sent["additional"]["tlLogic"] and row["safety_report"]
                    assert row["flow_dispatch"]["mode"] == "reference"
                    return row["batch_id"]

    until = time.monotonic() + 50
    with socket.create_connection(("127.0.0.1", TCP), timeout=12) as sock, sock.makefile("rb") as stream:
        sock.sendall((json.dumps(records) + "\n").encode())
        while time.monotonic() < until:
            frame = json.loads(stream.readline())
            if str(frame["additional"]["tlLogic"]["id"]) != ROAD:
                continue
            # 本地 send 在 socket 写出后追加。下一次广播会再次校验，禁止取另一轮的相同绿时。
            time.sleep(.1)
            for sent in rows("send"):
                if sent.get("AITC_SOCKET_SENT_AT_MS", 0) < stamp or not frame.items() <= sent.items():
                    continue
                if identity := batch(sent):
                    assert (writer(version) == pid if instrumented is None else instrumented.poll() is None)
                    info = read(version.parent / "shared/experience_versions/active_manifest.json")
                    assert sent["AITC_EXPERIENCE_PROVENANCE"]["release_id"] == info["release_id"]
                    for kind, data_in in zip(("flow", "extend"), records):
                        assert any(data_in.items() <= row.items() for row in rows(kind))
                    plan = frame["additional"]["tlLogic"]
                    assert int(plan["programID"]) == 2 and [p["duration"] for p in plan["phase"]] == [45, 25, 50]
                    log("loopback", pid=pid, batch=identity, plan=sent["AITC_PLAN_SHA256"],
                        experience=info["release_id"], version=version.name)
                    return
    raise AssertionError("未核对到本轮决策、发送和回环实收")


def preflight(origin, target=NEW):
    pid = writer(origin)
    invoke(target, "/bin/bash", "tools/deploy.sh")
    path = target / ".aitc-config-plan.json"
    plan = read(path)
    ready = read(ACTIVE.with_name("ready.json"))
    ticket = (target / ".aitc-deploy-attempt").read_text()
    assert ticket and ticket == ready["permit_id"] == plan["permit_id"] and m.digest(path) == ready["sha256"]
    assert plan["pid"] == writer(origin) == pid and plan["directory"] == origin.name and plan["binding"]["uid"] == 0
    assert plan["release_target"] == read(target / "release-info.json")
    audit("preflight")


def install_candidate():
    Path("/root/development").rename(DEV)
    assert (DEV / "requirements.txt").read_bytes() == (MATERIAL / UPGRADE / "offline_wheels/requirements.txt").read_bytes()
    shutil.copytree(MATERIAL / UPGRADE / "offline_wheels", DEV / "offline_wheels")
    shutil.copyfile(MATERIAL / UPGRADE / ".env", DEV / ".env")
    write(DEV / "release-info.json", dict(version=DEV.name.removeprefix("AITC-V"), commit=HELPER_SHA))


def rejected():
    if MODE == "retry" and UPGRADE == m.NEXT:
        install_candidate()
        target = DEV
    else:
        shutil.copytree(MATERIAL / UPGRADE, NEW)
        target = NEW
    before = pair(FIRST)
    pid = writer(FIRST)
    preflight(FIRST, target)
    ready = ACTIVE.with_name("ready.json")
    receipt = m.digest(ready)
    # 独立负例，故障注入后保留现场直到测试环境销毁，不修权重试。
    if MODE == "retry":
        SHARED.chmod(0o777)
        reason = "组或其他用户可写"
    else:
        acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", tag, bits, 0xffffffff)
                                                for tag, bits in ((1, 7), (4, 7), (32, 5)))
        os.setxattr(SHARED, "system.posix_acl_default", acl, os.XATTR_CREATE)
        reason = "ACL"
    failed = invoke(target, "/bin/bash", "tools/deploy.sh", rc=1)
    assert reason in failed and "停旧" in failed
    assert writer(FIRST) == pid and pair(FIRST) == before and not ACTIVE.exists()
    assert m.digest(ready) == receipt and not (target / ".aitc-deploy-attempt").exists()
    log("refused", pid=pid, revoked=True, target=target.name, reason=reason)
    loopback(FIRST)
    stop(FIRST)


def wait_phase(proc, expected):
    limit = time.monotonic() + 60
    while proc.poll() is None and time.monotonic() < limit:
        if STATE.exists() and read(STATE)["phase"] == expected:
            return
        time.sleep(.002)
    raise AssertionError(("未观察到预定交接阶段", expected, proc.poll()))


def migrate():
    since = None
    if ESSENTIAL:
        logs = SOURCE / "shared/logs_data"
        archive = logs / "data-20261112.tar.gz"
        with archive.open("xb") as out:
            out.truncate(180027342)
        original_archive = data._identity(archive.stat())
        day = datetime.now(ZoneInfo("Asia/Shanghai")).date() - timedelta(days=3)
        recent = Path("flow_pre") / f"{day}_flow_pre.txt"
        retained = Path("EXP/9900981") / f"EXP_{day}-00-00.json"
        write(logs / recent, {"synthetic": True})
        write(logs / retained, {"EXP": []})
    check = cli("check")
    assert not check["may_stop"] and not BASE.exists()
    if ESSENTIAL:
        assert check["history"] == "essential-v1"
    first, removed, added = "9900981", "9900982", "9900983"
    edit(first, 25)
    edit(removed, 26)
    pid = writer(OLD)
    if MODE == "full":
        proc = cli("prepare", background=True)
        wait_phase(proc, "preparing")
        cli("prepare", reject=True)
        assert proc.poll() is None
        output = proc.communicate(timeout=460)[0]
        assert proc.returncode == 0 and json.loads(output)["may_stop"]
    else:
        prepared = cli("prepare")
        assert prepared["may_stop"]
        if ESSENTIAL:
            assert prepared["history"] == "essential-v1"
            since = date.fromisoformat(prepared["history_since"])
    assert writer(OLD) == pid and not SHARED.exists()
    audit("prepared")
    if MODE == "full":
        cli("switch", reject=True)
        assert writer(OLD) == pid
        loopback(OLD)
    edit(first, 30)
    edit(added, 32)
    assert api("road_info/delete", Cross_id=removed)["deleted"]
    latest = pair(OLD)
    assert latest["road_info"][first]["1"]["min_pass_time"][0] == 30
    assert removed not in latest["road_info"] and added in latest["road_info"]
    begin = time.monotonic()
    stop(OLD)
    stopped = time.monotonic()
    frozen = data.inspect(OLD, FIRST, since=since)
    if MODE == "full":
        with socket.socket() as conflict:
            conflict.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            conflict.bind(("127.0.0.1", HTTP))
            conflict.listen(1)
            cli("switch", reject=True)
        proc = cli("switch", background=True)
        wait_phase(proc, "syncing")
        proc.kill()  # 仅终止本验证器新建且尚未回收的 switch 子进程，不按外部 PID 操作。
        assert proc.wait(timeout=15) == -signal.SIGKILL
        assert read(STATE)["phase"] in {"syncing", "staged"} and frozen == data.inspect(OLD, FIRST, since=since)
        writer(None)
    if MODE == "recovery":
        proc = cli("switch", background=True)
        wait_phase(proc, "starting")
        with socket.socket() as conflict:
            conflict.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            conflict.bind(("127.0.0.1", HTTP))
            conflict.listen(1)
            assert proc.wait(timeout=140) == 1 and read(STATE)["phase"] == "starting"
        writer(None)
        assert cli("recover")["phase"] == "recovered"
        online(RESERVE, latest)
        loopback(RESERVE)
        stop(RESERVE)
    else:
        retry = time.monotonic()
        assert cli("switch")["phase"] == "running"
        online(FIRST, latest)
        if ESSENTIAL:
            target = SHARED / "logs_data"
            assert read(target / recent) == {"synthetic": True}
            assert not (target / retained).exists() and not (target / archive.name).exists()
            assert not os.path.samefile(target / recent, logs / recent)
            log("essential", history_since=since.isoformat(), independent=True)
        end = time.monotonic()
        log("handoff", interrupted=MODE == "full", requested=end - begin, stopped=end - stopped, retry=end - retry)
        loopback(FIRST)
        stop(FIRST)
        online(FIRST, latest, start=True)
        assert cli("status")["current_verified"]["pid"] == writer(FIRST)
        if MODE in ("full", "direct"):
            assert cli("upgrade-ready")["phase"] == "upgrade-ready"
            upgrades(first)
        else:
            stop(FIRST)
    assert frozen == data.inspect(OLD, FIRST, since=since)
    if ESSENTIAL:
        assert data._identity(archive.stat()) == original_archive and read(logs / retained) == {"EXP": []}
    log("source_unchanged", inventory=data._canonical(frozen))


def midnight(version):
    """合成实例用另一个入口调用服务 main，仅模拟 logging.handlers 的墙钟。"""
    writer(None)
    source = Path("/root/logger-clock.py")
    clock = source.with_suffix(".tick")
    clock.write_text("0")
    source.write_text("""
import logging.handlers, os, sys, time
from pathlib import Path
os.umask(0o077)
sys.path.insert(0, str(Path.cwd()))
class HandlerClock:
    def time(self):
        return time.time() + int(Path(__file__).with_suffix('.tick').read_text()) * 86400

    def __getattr__(self, name):
        return getattr(time, name)

logging.handlers.time = HandlerClock()
from Server_AITC import main
main()
""")
    env = dict(ENV, AITC_CONFIG_ROOT=str(SHARED / "config"), AITC_DATA_ROOT=str(SHARED))
    alias = version / "server.log"
    prior = alias.stat()
    with (version / "AITC.log").open("ab") as out:
        proc = subprocess.Popen([".venv/bin/python", "-I", "-B", source], cwd=version, env=env,
                                stdin=subprocess.DEVNULL, stdout=out, stderr=out)
    try:
        limit = time.monotonic() + 30
        while time.monotonic() < limit:
            assert proc.poll() is None
            try:
                if not os.path.samestat(prior, alias.stat()) and pair(version):
                    break
            except (ConnectionRefusedError, FileNotFoundError):
                pass
            time.sleep(.2)
        else:
            raise TimeoutError("隔离服务启动超时")
        compiled(version, proc.pid)
        boot, = (p for p in (SHARED / "server_logs").glob("*/server.log") if alias.samefile(p))
        loopback(version, proc)
        for number in (1, 2):
            previous = alias.stat()
            day = (datetime.now(ZoneInfo("Asia/Shanghai")).date() + timedelta(days=number - 1)).isoformat()
            next_tick = clock.with_suffix(".next")
            next_tick.write_text(str(number))
            os.replace(next_tick, clock)
            limit = time.monotonic() + 25
            while time.monotonic() < limit:
                try:
                    if not os.path.samestat(previous, alias.stat()) and alias.samefile(boot):
                        break
                except FileNotFoundError:  # 在替换其中一条链接的瞬间继续等，随后仍须核验两者 inode。
                    pass
                assert proc.poll() is None
                time.sleep(.1)
            archive = boot.with_name("server.log." + day)
            assert os.path.samestat(previous, archive.stat()) and archive.stat().st_size > 0
            assert archive.stat().st_nlink == 1 and boot.stat().st_nlink == 2 and alias.samefile(boot)
            for path in (boot, archive, alias):
                info = path.lstat()
                assert info.st_uid == info.st_gid == 0 and info.st_mode & 0o777 == 0o600
            loopback(version, proc)
            assert proc.poll() is None
            log("midnight", pid=proc.pid, rotation=number, simulated_logger_clock=True, mode="0600")
    finally:
        if proc.poll() is None:
            proc.terminate()
        assert proc.wait(timeout=45) == 0
    invoke(version, ".venv/bin/python", "-I", "-B", "-c",
           "import sys; from pathlib import Path; sys.path.insert(0, str(Path.cwd())); "
           "from tools import deployment_guard; deployment_guard.check(Path.cwd())")
    audit("post-midnight")



def pickup(shared, day, result):
    """只在隔离演练中模拟受权取件。接收进程仅获本次日包的只读描述符。"""
    path = shared / "daily_exports" / f"{day}.tar.gz"
    if (result.get("deliverable") is not True or result.get("status") != "complete"
            or result.get("day") != day or result.get("path") != str(path)):
        return False
    assert path.resolve(strict=True) == path
    before = {p: p.lstat() for p in (shared, path.parent, path)}
    assert stat.S_IMODE(before[path.parent].st_mode) == 0o700
    assert stat.S_IMODE(before[path].st_mode) == 0o600
    assert all(s.st_uid == s.st_gid == 0 for s in before.values())
    assert stat.S_ISREG(before[path].st_mode) and before[path].st_nlink == 1
    if m.digest(path) != result.get("sha256"):
        return False
    # 接收端没有原目录视图。不同账号的 SFTP 认证另需现场验证。
    receive = """
import hashlib, os, sys
os.chroot(".")
os.chdir("/")
assert not os.listdir("/")
try:
    os.open(sys.argv[1], os.O_RDONLY)
except FileNotFoundError:
    pass
else:
    raise AssertionError("接收端能直接访问原路径")
with open("received.tar.gz", "xb") as dst:
    while block := sys.stdin.buffer.read(1024 * 1024):
        dst.write(block)
with open("received.tar.gz", "rb") as src:
    print(hashlib.file_digest(src, "sha256").hexdigest())
"""
    from tempfile import TemporaryDirectory
    with TemporaryDirectory() as inbox, path.open("rb") as src:
        assert os.path.samestat(before[path], os.fstat(src.fileno()))
        incoming = subprocess.run([PYTHON, "-I", "-B", "-S", "-c", receive, path], cwd=inbox,
                                  stdin=src, stdout=subprocess.PIPE, timeout=30, check=True, env=ENV)
        saved = Path(inbox) / "received.tar.gz"
        assert stat.S_IMODE(saved.stat().st_mode) == 0o600
        assert incoming.stdout.decode().strip() == m.digest(saved) == result["sha256"]
        assert saved.stat().st_size == result["size"]
    for p, original in before.items():
        now = p.lstat()
        assert os.path.samestat(now, original) and original.st_ctime_ns == now.st_ctime_ns
    log("pickup", day=day, receiver="empty_chroot", direct_access=False, mode="0600",
        sha256=result["sha256"], size=result["size"])
    return True


def activate_fixture(version, count, *, masked=False):
    """仅在映射 root 夹具里，用所在版本的发布器更换合成经验。"""
    writer(None)
    manifest = SHARED / "experience_versions/active_manifest.json"
    prior = read(manifest)
    cross = (SHARED / "config" if version == NEW else version) / "lib/cross_info.json"
    invoke(version, ".venv/bin/python", "-I", "-B", "-c", """
import json, os, sys
sys.path.insert(0, os.getcwd())
from lib.data_ANS.experience_release import activate_validated_experience_table
result = activate_validated_experience_table(json.loads(sys.argv[1]), sys.argv[2], sys.argv[3],
    sys.argv[4], required_road_ids=["1700344"], **json.loads(sys.argv[5]))
assert result["activated"] and result["validation"]["valid"]
""", json.dumps(experience(count)), prior["runtime_path"], cross, manifest.parent,
           json.dumps({"seeded_point_lane_masks": {"1700344/U/50": [2]}} if masked else {}))
    result = read(manifest)
    assert result["previous_release_id"] == prior["release_id"]
    assert result["previous_sha256"] == prior["active_sha256"] == data._canonical(experience(count - 1))
    assert result["active_sha256"] == data._canonical(experience(count))
    assert result["release_id"] != prior["release_id"] and result["runtime_path"] == prior["runtime_path"]
    assert data._canonical(read(Path(prior["version_path"]))) == prior["active_sha256"]
    log("experience", count=count, release=result["release_id"], previous=prior["release_id"], masked=masked)
    return result


def rollback(version, rc=0):
    writer(None)
    script = Path("tools/config_upgrade.py")
    if MODE == "direct":
        assert version == NEW and m.digest(version / script) == m.digest(MATERIAL / UPGRADE / script)
    return invoke(version, ".venv/bin/python", "-I", "-B", script, "prepare-rollback", "--legacy", FIRST, rc=rc)


def refuse_lossy(latest):
    masked = activate_fixture(NEW, 5, masked=True)
    assert masked["seeded_point_lane_masks"] == {"1700344/U/50": [2]}

    def snapshot():
        paths = [ACTIVE, ACTIVE.with_name("legacy.json"), ACTIVE.with_name("handover.json"),
                 SHARED / "export_daily.sh", SHARED / "config_versions/active.json"]
        for root in ("config", "experience_pool", "experience_versions"):
            paths.extend(p for p in (SHARED / root).rglob("*") if p.is_file())
        return ({p: m.digest(p) for p in paths}, set(BASE.glob(m.OLD + "-compat-*")))

    before = snapshot()
    assert "旧版不支持已发布的车道掩码" in rollback(NEW, rc=1)
    assert snapshot() == before
    log("lossy_refused", unchanged=True, reason="lane_mask")
    online(NEW, latest, start=True, experience_version=masked)
    loopback(NEW)
    stop(NEW)
    log("recovered", masked=True)


def via_development(road):
    install_candidate()
    preflight(NEW, DEV)
    edit(road, 35)
    latest = pair(NEW)
    stop(NEW)
    online(DEV, latest, start=True)
    loopback(DEV)
    stop(DEV)
    midnight(DEV)
    online(DEV, latest, start=True)
    stop(DEV)
    return latest


def upgrades(road):
    preflight(FIRST)
    edit(road, 33)
    latest = pair(FIRST)
    preserved = m.digest(FIRST / "lib/road_info.json")
    stop(FIRST)
    online(NEW, latest, start=True)
    loopback(NEW)
    launcher = m.digest(SHARED / "export_daily.sh")
    edit(road, 34)
    latest = pair(NEW)
    assert latest["road_info"][road]["1"]["min_pass_time"][0] == 34
    stop(NEW)
    pid = online(NEW, latest, start=True)
    # 真实启动段没有昨日完整输入，必须如实返回 partial。
    output = invoke(BASE, "/bin/bash", "shared/export_daily.sh", rc=2)
    partial = json.loads(output.splitlines()[0])
    assert partial["status"] == "partial" and not partial["deliverable"] and writer(NEW) == pid
    assert not pickup(SHARED, partial["day"], partial)
    log("incomplete_day", deliverable=False, status=partial["status"])
    stop(NEW)
    midnight(NEW)
    online(NEW, latest, start=True)
    if MODE == "direct":
        target = NEW
        stop(NEW)
        revision = activate_fixture(NEW, 3)
        online(NEW, latest, start=True, experience_version=revision)
        loopback(NEW)
        stop(NEW)
    else:
        target = DEV
        revision = None
        latest = via_development(road)
    active = read(ACTIVE)
    assert active["directory"] == target.name
    if MODE == "direct":
        with (SHARED / ".aitc-start.lock").open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert "升级检查失败" in rollback(target, rc=1)
            assert not ACTIVE.with_name("legacy.json").exists() and not list(BASE.glob(m.OLD + "-compat-*"))
            assert read(ACTIVE) == active
        log("lock_refused", unchanged=True)
    rollback(target)
    log("rollback_prepared", business=active["release"]["commit"], target=m.COMMITS[m.OLD])
    copy = BASE / read(ACTIVE.with_name("legacy.json"))["directory"]
    assert copy.parent == BASE and copy.resolve() == copy and copy.name.startswith(m.OLD + "-compat-")
    assert read(copy / ".aitc-compat.json")["active"] == active and not (copy / ".venv").exists()
    invoke(copy, "/bin/bash", "tools/deploy.sh")
    online(copy, latest, start=True, experience_version=revision)
    loopback(copy)
    if MODE == "direct":
        stop(copy)
        revision = activate_fixture(copy, 4)
        online(copy, latest, start=True, experience_version=revision)
        loopback(copy)
    preflight(copy, target)
    edit(road, 36)
    if MODE == "direct":
        edit("9900984", 37)
        assert api("road_info/delete", Cross_id="9900983")["deleted"]
    latest = pair(copy)
    if MODE == "direct":
        assert latest["road_info"][road]["1"]["min_pass_time"][0] == 36
        assert "9900984" in latest["road_info"] and not {"9900982", "9900983"} & latest["road_info"].keys()
    stop(copy)
    online(target, latest, start=True, experience_version=revision)
    stop(target)
    online(target, latest, start=True, experience_version=revision)
    loopback(target)
    stop(target)
    if MODE == "direct":
        assert read(ACTIVE) != active == read(ACTIVE.with_name("legacy.json"))["active"]
        refuse_lossy(latest)
        assert m.digest(SHARED / "export_daily.sh") == launcher
        for lock in (SHARED / ".aitc-start.lock", NEW / ".aitc-maintenance.lock",
                     SHARED / "config_versions/.lock", SHARED / "daily_exports/.export.lock",
                     SHARED / "experience_pool/online_experience.json.lock",
                     SHARED / "experience_pool/online_experience_samples.json.lock"):
            with lock.open("rb") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        log("locks_released", count=6, launcher=launcher)
    assert m.digest(FIRST / "lib/road_info.json") == preserved
    audit("shutdown")
    # 北京相邻两日独立合成材料，完全隔离于上面真实启动、升级、回滚的实例。
    sys.path[:0] = ["/root/fixture", str(MATERIAL / UPGRADE)]
    from test.test_daily_export import prepare

    for offset in (2, 1):
        day = str(datetime.now(ZoneInfo("Asia/Shanghai")).date() - timedelta(days=offset))
        root = Path("/root") / day
        prepare(root, day)
        demo = root / "demo"
        assert m.digest(demo / "tools/daily_export.py") == m.digest(MATERIAL / UPGRADE / "tools/daily_export.py")
        if RELEASE_PAIR:
            assert m.digest(root / "shared/export_daily.sh") == launcher
            for module in ("app/config_store", "infra/send_evidence"):
                ext, = demo.glob(module + ".*so")
                assert not (demo / (module + ".py")).exists()
                assert m.digest(ext) == m.digest(MATERIAL / UPGRADE / ext.relative_to(demo))
        args = ["--date", day] if offset == 2 else []
        result = json.loads(invoke(root, "/bin/bash", "shared/export_daily.sh", *args).splitlines()[0])
        assert result["day"] == day and result["deliverable"] and m.digest(Path(result["path"])) == result["sha256"]
        with tarfile.open(result["path"]) as tar:
            assert json.load(tar.extractfile("manifest.json"))["gaps"] == []
        assert not pickup(root / "shared", day, dict(result, path=str(root / "wrong.tar.gz")))
        assert not pickup(root / "shared", day, dict(result, sha256="0" * 64))
        assert pickup(root / "shared", day, result)
        audit(day, root)
        log("daily", simulated=True, day=day, sha256=result["sha256"])


origin = setup()
invoke(origin, "/bin/bash", "tools/deploy.sh")
online(origin, start=True)
loopback(origin)
if MODE in ("blocked", "retry"):
    rejected()
else:
    migrate()
writer(None)
log("complete", mode=MODE, writers=0)
