"""北京自然日归档。只从已登记的实例读取，不加载业务配置、模型或网络客户端。"""
import argparse
from datetime import date, datetime, timedelta
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import shutil
import sys
import tarfile
import tempfile
import time
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from tools import daily_logs, daily_sources

ZONE = ZoneInfo("Asia/Shanghai")
_PRIVATE = re.compile(
    rb'(?i)(?:authorization|access[_-]?token|api[_-]?key|password|cookie|private[_ -]key|'
    rb'license[_-]?plate|plate(?:num|number|no)?|ycsb_cthphm)["\x27 ]*[:=](?!\s*(?:null\b|""|\[\]))'
    rb'|-----BEGIN [A-Z ]*PRIVATE KEY|\bBearer\s+[a-z0-9._-]+'
)
_ALLOWED = {".json", ".jsonl", ".txt", ".log"}
_BLOCK = 1024 * 1024


def _hash(path):
    with path.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def _date(day):
    today = datetime.now(ZONE).date()
    chosen = date.fromisoformat(day) if day else today - timedelta(days=1)
    if (day and day != chosen.isoformat()) or chosen >= today:
        raise ValueError("请指定已结束的北京时间日期 YYYY-MM-DD")
    return chosen.isoformat()


class _Collection:
    def __init__(self, shared, day, stage):
        self.shared = shared
        self.day = day
        self.stage = stage
        self.files = {}
        self.gaps = []
        self.bytes_read = 0

    def gap(self, message):
        if message not in self.gaps:
            self.gaps.append(message)

    def add(self, src, relative, *, transform=None):
        name = Path(relative)
        if (name.is_absolute() or ".." in name.parts or str(name) != relative
                or "\\" in relative or any(ord(c) < 32 for c in relative)
                or relative in self.files or relative in {"manifest.json", "SHA256SUMS"}
                or name.name.startswith(".") or not (name.suffix in _ALLOWED or name.name == f"server.log.{self.day}")):
            raise ValueError("非法或重复的归档项")
        src.relative_to(self.shared)
        stamp = daily_sources._stamp(src)
        target = self.stage / name if self.stage else None
        if target:
            target.parent.mkdir(parents=True, exist_ok=True)
        source = hashlib.sha256()
        dest = hashlib.sha256()
        size, tail = 0, b""
        with src.open("rb") as inp, (target or Path(os.devnull)).open("wb") as out:
            if os.fstat(inp.fileno()).st_ino != stamp[1]:
                raise ValueError("源修订在打开时变化")
            while True:
                raw = inp.readline(16 * _BLOCK) if transform else inp.read(_BLOCK)
                if not raw:
                    break
                if transform and len(raw) == 16 * _BLOCK and not raw.endswith(b"\n"):
                    raise ValueError("超长日志行无法安全解析")
                source.update(raw)
                self.bytes_read += len(raw)
                data = transform(raw) if transform else raw
                if not data:
                    continue
                if _PRIVATE.search(tail + data):
                    raise ValueError(f"交付检查拦截敏感字段 {relative}，未发布")
                tail = data[-128:]
                dest.update(data)
                out.write(data)
                size += len(data)
        if stamp != daily_sources._stamp(src):
            raise ValueError(f"导出期间文件变化 {relative}，请稍后重试")
        self.files[relative] = dict(size=size, sha256=dest.hexdigest(), source_sha256=source.hexdigest())


def _write_manifest(stage, manifest):
    path = stage / "manifest.json"
    path.write_text(json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    checks = {name: row["sha256"] for name, row in manifest["files"].items()}
    checks["manifest.json"] = _hash(path)
    (stage / "SHA256SUMS").write_text("".join(f"{checks[n]}  {n}\n" for n in sorted(checks)), encoding="utf-8")
    checks["SHA256SUMS"] = _hash(stage / "SHA256SUMS")
    return checks


def _pack(stage, path, checks):
    import gzip
    with path.open("xb") as out, gzip.GzipFile(fileobj=out, filename="", mode="wb", compresslevel=1, mtime=0) as zipped, \
            tarfile.open(fileobj=zipped, mode="w|") as tar:
        for name in ["manifest.json", *sorted(checks.keys() - {"manifest.json"})]:
            info = tarfile.TarInfo(name)
            info.size = (stage / name).stat().st_size
            info.mode = 0o600
            with (stage / name).open("rb") as src:
                tar.addfile(info, src)
    remaining = checks.copy()
    with tarfile.open(path, "r|gz") as tar:
        for member in tar:
            if not member.isfile() or member.name not in remaining:
                raise ValueError("归档文件清单不一致")
            with tar.extractfile(member) as src:
                if hashlib.file_digest(src, "sha256").hexdigest() != remaining.pop(member.name):
                    raise ValueError("归档内容校验失败")
    if remaining:
        raise ValueError("归档缺项")


def _publish(work, base, manifest):
    checks = _write_manifest(work / "files", manifest)
    day = manifest["day"]
    name = day + ".tar.gz"
    path = daily_sources._checked(base / name)
    prepared = work / name
    _pack(work / "files", prepared, checks)
    with prepared.open("rb") as file:
        os.fsync(file.fileno())
    checksum = _hash(prepared)
    if path.exists():
        # 相同材料重复导出复用旧包。新材料不能用残缺包覆盖已有完整包。
        with tarfile.open(path, "r|gz") as old:
            before = {}
            for member in old:
                if member.name == "manifest.json" and member.isfile() and member.size <= 32 * 1024 * 1024:
                    before = json.load(old.extractfile(member))
                    break
        prior = _hash(path)
        if before == manifest and prior == checksum:
            return path, prior, True
        if before.get("status") == "complete" and manifest["status"] != "complete":
            raise ValueError("现有完整包已保留，当前材料缺项，未覆盖")
        backup = base / f".{day}-{prior}.tar.gz"
        if not backup.exists():
            os.link(path, backup)
    os.replace(prepared, path)
    return path, checksum, False


def collect(shared, day, stage):
    job = _Collection(shared, day, stage)
    sources = daily_sources.collect(shared, day, job.add, job.gap)
    logs = daily_logs.collect(shared, day, job.add, job.gap)
    if not job.files or not sources.get("timeline"):
        job.gap("缺少当日可核验的版本或文件")
    return dict(schema_version=1, day=day, timezone="Asia/Shanghai", files=job.files,
                learning_source_date=str(date.fromisoformat(day) - timedelta(days=1)),
                status="partial" if job.gaps else "complete", gaps=job.gaps, logs=logs,
                privacy="screened", **sources), job.bytes_read


def export(shared, day=None, *, check=False):
    started = time.monotonic()
    day = _date(day)
    shared = daily_sources._checked(Path(shared).absolute())
    if not shared.is_dir():
        raise ValueError("实例目录不存在")
    result = {"day": day, "check": check}
    if check:
        manifest, size = collect(shared, day, None)
    else:
        base = daily_sources._checked(shared / "daily_exports")
        base.mkdir(mode=0o700, exist_ok=True)
        lock = daily_sources._checked(base / ".export.lock")
        with lock.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with tempfile.TemporaryDirectory(dir=base, prefix=".partial-") as temp:
                work = Path(temp)
                (work / "files").mkdir()
                manifest, size = collect(shared, day, work / "files")
                path, digest, reused = _publish(work, base, manifest)
                result.update(path=str(path), size=path.stat().st_size, sha256=digest, reused=reused)
    warnings = list(manifest["warnings"])
    warnings.extend(f"{name} 不同路口交错记录 {info['interleaved']} 次，保留原顺序"
                    for name, info in manifest["logs"]["files"].items() if info.get("interleaved"))
    if warnings:
        result["warnings"] = warnings
    usage = resource.getrusage(resource.RUSAGE_SELF)
    result.update(status=manifest["status"], gaps=manifest["gaps"], files=len(manifest["files"]),
                  seconds=round(time.monotonic()-started, 3), source_bytes=size, peak_kib=usage.ru_maxrss,
                  deliverable=not check and manifest["status"] == "complete")
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--date")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    os.nice(10)
    try:
        from tools.deployment_guard import check_node
        shared = ROOT.parent / "shared"
        for path in (ROOT, shared, shared / ".aitc-upgrade"):
            check_node(path)
        check_node(shared / "daily_exports", optional=True)
        check_node(shared / "daily_exports/.export.lock", directory=False, optional=True)
        result = export(ROOT.parent / "shared", args.date, check=args.check)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, tarfile.TarError) as exc:
        detail = (f"系统错误 {exc.errno} {exc.strerror}" if isinstance(exc, OSError)
                  else str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
        print(f"失败，禁止交付。已保留旧包。请反馈错误并在排除后重试。{detail[:200]}")
        return 1
    print(json.dumps(result, ensure_ascii=False))
    if result["status"] != "complete":
        print("材料缺项，已标明可核验范围。")
        return 2
    print("预检通过，未打包" if args.check else "完整，已校验日包")
    return 0


if __name__ == "__main__":
    sys.exit(main())
