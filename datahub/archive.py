"""只在宿主指定的证据目录内发现原始日志，供查询和离线建索引共用。"""

from functools import lru_cache
import json
import os
from pathlib import Path
import re

from app import paths


def _inventory(root):
    # 只缓存完整校验过且文件集合、文件身份都没有改变的归档。
    from app.config_store import file_signature

    if root.resolve() != root:
        raise ValueError("日包路径含链接或越界")
    members = []
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ValueError("日包内不可使用链接")
        members.append((str(path.relative_to(root)), file_signature(path)))
    return tuple(sorted(members))


@lru_cache(maxsize=3)
def _verified(root, day, inventory):
    from datahub.daily_package import verify

    manifest = verify(root, day)
    if manifest["day"] != day or inventory != _inventory(root):
        raise ValueError("日包日期不符或校验期间发生变化")
    return manifest


def verified_day(root=None, day=None):
    """显式指定独立日包时，查询仅接受包内证据。旧版目录沿用已有规则。"""
    if root is None:
        if not os.getenv("AITC_DIAGNOSTIC_LOG_DIR"):
            return None
        root = os.environ["AITC_DIAGNOSTIC_LOG_DIR"]
    root = Path(root).absolute()
    if not any(os.path.lexists(root / name) for name in ("manifest.json", "SHA256SUMS")):
        return None
    if day is not None and root.name != day:
        raise ValueError(f"当前日包仅包含 {root.name} 的日志")
    return _verified(root, root.name, _inventory(root))


def day_snapshot(root, manifest, kind, name):
    """只接受各有效区间内容完全相同的一份资源，禁止猜选最新快照。"""
    table, key = {"config": ("config_versions", "config_id"),
                  "experience": ("experience_history", "experience_id")}[kind]
    refs = {point.get(key) for point in manifest["timeline"]}
    if not refs or None in refs:
        return None
    versions = {}
    for identity in refs:
        relative = f"{table}/{identity}/files/{name}"
        row = manifest["files"].get(relative)
        if not row:
            return None
        versions[row["sha256"]] = root / relative
    return next(iter(versions.values())) if len(versions) == 1 else None


def day_traces(root, manifest):
    paths = manifest["files"]
    day = manifest["day"]
    return [root / name for boot in manifest["boot_ids"] for part in ("", "part2/")
            if (name := f"server_logs/{boot}/{part}server.log.{day}") in paths]


def archive_dirs():
    base = Path(os.getenv("AITC_DIAGNOSTIC_LOG_DIR", paths.DATA_ROOT))
    if verified_day(base):
        return [base]
    dirs = [base] + [
        p for p in base.glob("*.*") if re.fullmatch(r"\d{1,2}\.\d{1,2}", p.name) and p.is_dir()
    ]
    if (base / "logs_data").is_dir():
        dirs.append(base / "logs_data")
    return dirs


def archives(kind):
    # 指定单日目录时，仅枚举该目录内部，绝不隐式借用相邻目录。
    if package := verified_day():
        day = package["day"]
        name = f"{day}_{kind}.txt"
        root = Path(os.environ["AITC_DIAGNOSTIC_LOG_DIR"])
        return {day: root / name} if name in package["files"] else {}
    found = {}
    for folder in archive_dirs():
        for directory in (folder, folder / kind):
            for f in directory.glob(f"????-??-??_{kind}.txt"):
                found.setdefault(f.name[:10], f)
    return found


def _full_scan(path):
    files = [path]
    if path.name.startswith("server.log.") and (package := verified_day(path.parent)):
        files = day_traces(path.parent, package)
        if path.name != f"server.log.{package['day']}" or not files:
            raise FileNotFoundError(path)
    for file in files:
        with file.open("rb") as stream:
            yield from enumerate(stream, 1)


def read_rows(path, audit, marker=None, *, lines=None):
    """索引结果和顺序扫描共用行解析与证据状态。空列表表示已查到零条。"""
    state = audit[str(path)] = {"state": "read_ok", "invalid": 0}
    try:
        if lines is None:
            lines = _full_scan(path)
        for n, line in lines:
            if not line.strip() or (
                marker and (marker not in line or b'"aitc.decision"' not in line)
            ):
                continue
            try:
                r = json.loads(line[line.find(b"{") :] if marker else line)
                if not isinstance(r, dict):
                    raise ValueError()
            except (ValueError, UnicodeError):
                state["invalid"] += 1
                continue
            yield n, r
    except FileNotFoundError:
        state["state"] = "file_missing"
    except OSError:
        state["state"] = "read_failed"
    if state["invalid"] and state["state"] == "read_ok":
        state["state"] = "parse_failed"


def first_file(*paths):
    return next((path for path in paths if path.is_file()), paths[0])


def filtered_records(path, id_field, roads, *, marker=None, audit=None, lines=None):
    """逐行读归档。诊断调用方可保留读失败与坏行；旧 CLI 仍使用快速预筛。"""
    if audit is not None:
        audit.update(file=path.name, state="reading", invalid_lines=0)
    roads_pattern = "|".join(re.escape(road) for road in sorted(roads))
    id_pattern = re.compile(rb'"' + id_field.encode() + rb'"\s*:\s*(?:"(?:' + roads_pattern.encode()
                            + rb')"|(?:' + roads_pattern.encode() + rb')(?=\s*[,}]))')
    try:
        if lines is None:
            lines = _full_scan(path)
        for _, line in lines:
            if not line.strip() or (marker is not None and marker not in line):
                continue
            hit = id_pattern.search(line)
            if not hit and audit is None:
                continue
            # 大型服务日志的非本口决策只做前筛，纯 JSON 文件同时检查语法。
            if not hit and marker in (b'"aitc.decision"', b'"aitc.green_wave_shadow"') and id_field.encode() in line:
                continue
            try:
                value = json.loads(line[line.find(b"{") :])
                if not isinstance(value, dict):
                    raise ValueError("expected object")
            except (UnicodeError, ValueError):
                if audit is not None:
                    audit["invalid_lines"] += 1
                continue
            if hit:
                yield value
    except FileNotFoundError:
        if audit is not None:
            audit["state"] = "file_missing"
        return
    except OSError as error:
        if audit is None:
            raise
        audit.update(state="read_failed", error=type(error).__name__)
        return
    if audit is not None:
        audit["state"] = "parse_failed" if audit["invalid_lines"] else "read_ok"


def diagnostic_root(day, *, archive=None):
    # 整个归档根及单日取证目录均可用；显式指定目录后绝不跨目录补证。
    root = archive if archive is not None else Path(os.environ.get("AITC_DIAGNOSTIC_LOG_DIR", paths.DATA_ROOT))
    if verified_day(root, day):
        return root
    for name in (f"{int(day[5:7])}.{int(day[8:])}", day[5:7] + "." + day[8:]):
        dated = root / name
        if dated.is_dir() and any(dated.glob(f"*{day}*")):
            return dated
    # 有些取证目录同时保存前一天的原始文件，例如 11.25 内含 11.24。
    for dated in sorted(root.glob("*.*")):
        if re.fullmatch(r"\d{1,2}\.\d{1,2}", dated.name) and (dated / f"{day}_flow.txt").is_file():
            return dated
    if (root / "logs_data").is_dir():
        return root / "logs_data"
    return root if archive is not None or "AITC_DIAGNOSTIC_LOG_DIR" in os.environ else paths.LOGS_DIR


def daily_files(day):
    root = diagnostic_root(day)
    if verified_day(root, day):
        return {"shadow": root / f"flow_time_allocator_{day}.jsonl", "trace": root / f"server.log.{day}",
                **{k: root / f"{day}_{k}.txt" for k in ("send", "flow", "extend", "queue", "stage")}}
    # 午夜轮转后先查该日专属日志，再兼容未轮转或跨日的 server.log。
    # 仅在已授权目录内拼文件名，不从 server.log 的软链接目标推导其他路径。
    roots = [root]
    if root == paths.LOGS_DIR and "AITC_DIAGNOSTIC_LOG_DIR" not in os.environ:
        roots.append(paths.PROJECT_ROOT)
    server = first_file(*(folder / name for name in (f"server.log.{day}", "server.log") for folder in roots))
    return {
        key: first_file(root / directory / name, root / name)
        for key, directory, name in [
            ("shadow", "shadow", f"flow_time_allocator_{day}.jsonl"),
            *((k, k, f"{day}_{k}.txt") for k in ("send", "flow", "extend", "queue", "stage")),
        ]
    } | {"trace": server}
