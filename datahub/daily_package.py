"""离线按日证据包的受限导入与回读校验。禁止从宿主配置补齐引用。"""

from datetime import date, datetime, time, timedelta
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tarfile
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo
import zlib

from app import config_store

# 完整日包含大体量原始报文。只对清单和小型结构化控制文件整份反序列化。
MAX_FILES = 100_000
MAX_BYTES = 128 * 1024**3
MAX_META = 64 * 1024**2
BLOCK = 1024**2
CONFIG = "config_versions"
EXPERIENCE = "experience_history"
TABLE = "experience_pool/online_experience.json"
ACTIVE = "experience_versions/active_manifest.json"
HASH = re.compile(r"[a-f0-9]{64}")
BOOT = re.compile(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]*")


def _require(value, message):
    if not value:
        raise ValueError(message)


def _day(value):
    _require(isinstance(value, str) and date.fromisoformat(value).isoformat() == value, "日包日期无效")
    start = datetime.combine(date.fromisoformat(value), time.min, ZoneInfo("Asia/Shanghai"))
    return int(start.timestamp()) * 10**9


def _direct(path):
    path = Path(path).absolute()
    _require(path.resolve() == path and not path.is_symlink(), "日包路径含链接或上级目录")
    return path


def _regular(path):
    st = _direct(path).stat()
    _require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1, "日包文件非独立普通文件")
    return st


def _name(name):
    _require(isinstance(name, str) and 0 < len(name) <= 1024 and len(name.split("/")) <= 16
             and all(BOOT.fullmatch(part) for part in name.split("/")), "非法日包路径")
    _require(name == "SHA256SUMS" or name.endswith((".json", ".jsonl", ".txt", ".log"))
             or re.fullmatch(r"server_logs/[^/]+/(?:part2/)?server\.log\.\d{4}-\d\d-\d\d", name),
             "禁止的日包文件类型")
    return name


def _unique(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs), "日包 JSON 存在重复键")
    return result


def _object(path):
    _require(_regular(path).st_size <= MAX_META, "日包元信息超限")
    value = json.loads(path.read_bytes(), object_pairs_hook=_unique)
    _require(isinstance(value, dict), "日包元信息必须为对象")
    return value


def _sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _inventory(root, manifest):
    files = manifest["files"]
    _require(isinstance(files, dict) and len(files) <= MAX_FILES and
             not {"manifest.json", "SHA256SUMS"}.intersection(files), "日包清单异常")
    expected = set(files) | {"manifest.json", "SHA256SUMS"}
    dirs = {parent.as_posix() for name in expected for parent in Path(_name(name)).parents}
    actual = set()
    for path in root.rglob("*"):
        name = str(path.relative_to(root))
        if path.is_dir():
            _require(not path.is_symlink() and name in dirs, "日包出现未登记目录或链接")
        else:
            _require(name in expected, "日包存在未登记文件")
            _regular(path)
            actual.add(name)
    _require(actual == expected, "日包文件缺失")
    checks = {"manifest.json": _sha(root / "manifest.json")}
    total = 0
    for name, entry in files.items():
        target = root / name
        total += target.stat().st_size
        _require(total <= MAX_BYTES and type(entry["size"]) is int and entry["size"] == target.stat().st_size,
                 "日包文件大小不符或超限")
        _require(HASH.fullmatch(entry["source_sha256"]) and _sha(target) == entry["sha256"], "日包文件散列不符")
        checks[name] = entry["sha256"]
    sums = root / "SHA256SUMS"
    _require(sums.stat().st_size <= MAX_META and sums.read_bytes() ==
             "".join(f"{checks[k]}  {k}\n" for k in sorted(checks)).encode(), "SHA256SUMS 不符")
    return files


def _snapshots(root, files):
    groups = {CONFIG: {}, EXPERIENCE: {}}
    for name, entry in files.items():
        base = name.split("/", 1)[0]
        if base not in groups:
            continue
        kind, identity, tail = name.split("/", 2)
        _require(HASH.fullmatch(identity), "无效快照 ID")
        hashes = groups[kind].setdefault(identity, {})
        if tail != "manifest.json":
            _require(tail.startswith("files/"), "快照布局异常")
            hashes[tail[6:]] = entry["sha256"]
    for kind, versions in groups.items():
        for identity, hashes in versions.items():
            folder = root / kind / identity
            _require(_object(folder / "manifest.json") == hashes and
                     hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest() == identity,
                     "快照内容和引用 ID 不一致")
            if kind == CONFIG:
                _require(set(config_store.REQUIRED).issubset(hashes) and all(
                    n in (*config_store.FILES, *config_store.RUNTIME_FILES)
                    or (str(Path(n).parent) == config_store.SCHEDULE and n.endswith(".json"))
                    for n in hashes), "配置快照缺少必要资源或含未知资源")
                config_store.validate(folder / "files")
            else:
                _experience(folder / "files", hashes)
    return groups


def _experience(folder, hashes):
    _require({TABLE, ACTIVE}.issubset(hashes) and all(
        n in (TABLE, ACTIVE) or re.fullmatch(r"experience_versions/experience_[\w.-]+\.json", n)
        for n in hashes), "经验快照文件不完整")
    manifest = _object(folder / ACTIVE)
    for key, digest_key in (("version_path", "active_sha256"), ("rollback_version_path", "previous_sha256")):
        expected = manifest.get(digest_key)
        if key == "rollback_version_path" and not expected:
            continue
        # 清单中的宿主路径只是原始证据。只允许按名称在同一个不可变快照内取证。
        name = "experience_versions/" + Path(manifest[key]).name
        _require(name in hashes and name != ACTIVE, "经验版本文件缺失")
        for relative in ([TABLE, name] if key == "version_path" else [name]):
            value = _object(folder / relative)
            canonical = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
            _require(hashlib.sha256(canonical).hexdigest() == expected, "经验表与发布清单不一致")


def _timeline(root, manifest, groups):
    start = _day(manifest["day"])
    end = start + 86_400_000_000_000
    partial = manifest["status"] == "partial"
    keys = {"config_id": CONFIG, "experience_id": EXPERIENCE}
    timeline = manifest["timeline"]
    _require(isinstance(timeline, list) and timeline and timeline[0]["at_ns"] == start, "缺少日初基线")
    boots = manifest["boot_ids"]
    _require(isinstance(boots, list) and len(set(boots)) == len(boots), "重复启动段")
    runs = {}
    required = {start}
    for boot in boots:
        _require(BOOT.fullmatch(boot), "启动段 ID 异常")
        run = _object(root / "releases" / boot / "run.json")
        begin, stop = run["started_ns"], run["stopped_ns"]
        _require(run["boot_id"] == boot and type(begin) is int and begin < end
                 and (stop is None or (type(stop) is int and stop > max(begin, start))), "启动段日期异常")
        _require(BOOT.fullmatch(run["release"]["commit"]) and BOOT.fullmatch(run["release"]["version"]),
                 "启动版本信息异常")
        _require(re.fullmatch(r"\.|experience_reviews/[A-Za-z0-9_-][A-Za-z0-9._-]*/candidate", run["pool"]),
                 "启动段经验来源异常")
        for key, kind in keys.items():
            _require(partial or run[key] in groups[kind], "启动段快照引用缺项")
        required.update(t for t in (begin, stop) if t is not None and start <= t < end)
        runs[boot] = run
    events = {}
    for name, key in (("config_events", "config_id"), ("experience_events", "experience_id")):
        last = start
        for event in manifest[name]:
            at = event["at_ns"]
            identity = event[key]
            _require(type(at) is int and last <= at < end and
                     (identity in groups[keys[key]] or (identity is None and partial)), "变更事件引用异常")
            if key == "experience_id":
                _require(event["boot_id"] in runs or partial, "经验变更启动段缺失")
                events[at, key, event["boot_id"]] = identity
            else:
                events[at, key, None] = identity
            required.add(at)
            last = at

    prior = None
    for point in timeline:
        at, boot = point["at_ns"], point["boot_id"]
        _require(type(at) is int and start <= at < end and (not prior or at > prior["at_ns"]),
                 "时间线未按日期严格递增")
        required.discard(at)
        if boot is None:
            _require(partial and all(point[k] is None for k in (*keys, "commit")), "无启动段的非空引用")
            prior = point
            continue
        run = runs[boot]
        _require(point["commit"] == run["release"]["commit"]
                 and run["started_ns"] <= at < (run["stopped_ns"] or end), "程序版本或启动有效期错位")
        for key, kind in keys.items():
            identity = point[key]
            if identity is None and partial:
                continue
            _require(identity in groups[kind], "缺少时间线引用的快照")
            event_key = (at, key, boot if key == "experience_id" else None)
            if event_key in events:
                _require(identity == events[event_key], "变更事件与时间线快照错位")
            elif prior and prior["boot_id"] == boot:
                _require(identity == prior[key], "未登记的快照切换")
            elif at == run["started_ns"]:
                _require(identity == run[key], "启动快照与时间线错位")
        prior = point
    _require(not required, "时间线缺少事件或启动段边界")
    if not partial:
        ordered = sorted(runs.values(), key=lambda r: r["started_ns"])
        _require(ordered and all(a["stopped_ns"] == b["started_ns"] for a, b in zip(ordered, ordered[1:]))
                 and (ordered[-1]["stopped_ns"] or end) >= end, "完整包启动段有重叠或空档")


_BATCH = re.compile(rb"aitc\.config_batch batch_id=\S+ config_snapshot_id=([a-f0-9]{64}) "
                    rb"experience_id=([a-f0-9]{64})(?:\s|$)")


def _check_log_refs(root, manifest):
    # 跨午夜运行的启动元数据可能早于日初配置。用当天已记录的批次交叉核实引用。
    complete = manifest["status"] == "complete"
    files = manifest["files"]
    for name, entry in manifest["logs"]["files"].items():
        _name(name)
        if "state" not in entry:
            _require(name in files, "日志清单引用缺项")
    if not complete:
        return
    for boot in manifest["boot_ids"]:
        valid = {(point["config_id"], point["experience_id"]) for point in manifest["timeline"]
                 if point["boot_id"] == boot}
        found = False
        for part in ("", "part2/"):
            name = f"server_logs/{boot}/{part}server.log.{manifest['day']}"
            if name not in files:
                continue
            found = True
            with (root / name).open("rb") as stream:
                while line := stream.readline(16 * BLOCK):
                    if b"aitc.config_batch" in line:
                        match = _BATCH.search(line)
                        _require(match and tuple(x.decode("ascii") for x in match.groups()) in valid,
                                 "批次日志和时间线版本引用不一致")
        _require(found, "完整包缺少启动段运行日志")


def verify(root: Path, day: str) -> dict:
    """每次回放前重新校验已安装的原件，禁止用当前目录替换缺证。"""
    try:
        _day(day)
        root = _direct(root)
        manifest = _object(root / "manifest.json")
        _require(type(manifest["schema_version"]) is int and manifest["schema_version"] == 1
                 and manifest["day"] == day and manifest["timezone"] == "Asia/Shanghai"
                 and manifest["privacy"] == "screened", "日期或日包格式不符")
        _require(manifest["status"] in {"complete", "partial"} and isinstance(manifest["gaps"], list)
                 and bool(manifest["gaps"]) == (manifest["status"] == "partial"), "日包完整性声明不符")
        files = _inventory(root, manifest)
        _timeline(root, manifest, _snapshots(root, files))
        _check_log_refs(root, manifest)
        if manifest["status"] == "complete":
            _require(all(f"{day}_{kind}.txt" in files for kind in ("flow", "extend")), "完整包缺少核心输入")
        learning_day = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
        _require(manifest.get("learning_source_date", learning_day) == learning_day, "日更来源日不符")
        for entry in manifest["learning"]:
            name = entry["run"]
            _require(name in files and re.fullmatch(r"(?:learning_pools/\d+/)?experience_pool/runs/" +
                     re.escape(learning_day) + r"\.json", name) and _object(root / name)["source_date"] == learning_day,
                     "日更来源日不一致")
        return manifest
    except (TypeError, KeyError, OSError, IndexError, AttributeError, RecursionError, RuntimeError) as exc:
        raise ValueError("日包结构、源文件或引用异常") from exc


class _TarEntry(tarfile.TarInfo):
    """PAX 扩展在迭代器返回成员前解析，必须在读取扩展内容前限制长度。"""

    @classmethod
    def frombuf(cls, buf, encoding, errors):
        item = super(_TarEntry, cls).frombuf(buf, encoding, errors)
        if item.type == tarfile.XHDTYPE:
            _require(0 < item.size <= 65536, "日包 PAX 扩展超限")
        else:
            _require(item.type in (tarfile.REGTYPE, tarfile.AREGTYPE), "日包不允许目录、链接或设备")
        return item


def _unpack(archive, stage):
    original = _regular(archive)
    # 即使包内清单被同时伪造，也不分配无界的解压空间。
    ceiling = min(MAX_BYTES, max(MAX_META, original.st_size * 512))
    remaining = ceiling
    names = set()
    with gzip.open(archive, "rb") as source:
        with tarfile.open(fileobj=source, mode="r:", tarinfo=_TarEntry) as tar:
            for member in tar:
                name = _name(member.name)
                _require(member.isfile() and not member.issparse() and not member.linkname
                         and not set(member.pax_headers) - {"path", "mtime", "size", "uid", "gid", "uname", "gname"},
                         "不支持的归档成员")
                _require(name not in names and len(names) < MAX_FILES, "日包重复文件或条目过多")
                _require(0 <= member.size <= remaining and member.offset_data <= ceiling + MAX_META,
                         "日包解压体积异常")
                names.add(name)
                remaining -= member.size
                target = stage / name
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                # 只复制正文，不恢复元数据和权限，不调用 extract/extractall。
                with tar.extractfile(member) as src, target.open("xb") as dst:
                    left = member.size
                    while left:
                        chunk = src.read(min(BLOCK, left))
                        _require(chunk, "日包成员被截断")
                        left -= dst.write(chunk)
        # 读到 gzip 结束以校验 CRC，同时拒绝隐藏的第二段归档。
        tail = source.read(tarfile.RECORDSIZE + 1)
        _require(len(tail) <= tarfile.RECORDSIZE and not any(tail), "日包尾部存在额外内容")
    final = _regular(archive)
    _require((original.st_dev, original.st_ino, original.st_size, original.st_mtime_ns) ==
             (final.st_dev, final.st_ino, final.st_size, final.st_mtime_ns), "读取期间日包发生变化")


def unpack(archive: Path, dest: Path) -> Path:
    """只需 D.tar.gz。校验通过后在调用方私有临时目录返回独立包根，无持久化安装。"""
    try:
        archive, dest = _direct(archive), _direct(dest)
        match = re.fullmatch(r"(\d{4}-\d\d-\d\d)\.tar\.gz", archive.name)
        _require(match, "日包应为 YYYY-MM-DD.tar.gz")
        day = match.group(1)
        _day(day)
        dest.mkdir(mode=0o700, exist_ok=True)
        _require(dest.is_dir() and not any(dest.iterdir()), "解包目标必须是空临时目录")
        with TemporaryDirectory(prefix=".unpack-", dir=dest) as work:
            stage = Path(work) / "files"
            stage.mkdir(mode=0o700)
            _unpack(archive, stage)
            verify(stage, day)
            root = dest / day
            _require(not root.exists() and not root.is_symlink(), "私有解包目录已被占用")
            stage.rename(root)
        return root
    except (tarfile.TarError, OSError, EOFError, zlib.error, RuntimeError, OverflowError) as exc:
        raise ValueError("日包损坏或无法安全解包") from exc
