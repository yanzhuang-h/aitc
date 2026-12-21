"""生产经验的只读取证、隔离补跑和上线前复核。此入口不启停交通服务。"""

import argparse
from contextlib import contextmanager, ExitStack
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
import fcntl
from hashlib import file_digest
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from tempfile import mkdtemp, NamedTemporaryFile

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from lib.data_ANS.experience_release import _canonical_hash

TABLE = Path("experience_pool/online_experience.json")
SAMPLES = TABLE.with_name("online_experience_samples.json")
ROLLING = TABLE.with_name("online_experience_rolling.json")
MANIFEST = Path("experience_versions/active_manifest.json")
TIMETABLE = Path("datahub/runtime/controller_timetable.json")
CONFIG = ("lib/cross_info.json", "lib/road_info.json", "lib/plan_id_overrides.json")
REPORT = "review.json"


def _today():
    return datetime.now(ZoneInfo("Asia/Shanghai")).date()


def _history(shared, today):
    # 只记录已停写的来源日。当天仍在持续追加，迟到记录交给日更逻辑复查。
    result = {}
    logs = shared / "logs_data"
    for kind in ("flow", "extend", "queue"):
        for path in sorted((logs / kind).glob(f"????-??-??_{kind}.txt")):
            try:
                day = date.fromisoformat(path.name[:10])
            except ValueError:
                continue
            if day < today and path.is_file():
                stat = path.stat()
                result[str(path.relative_to(logs))] = [stat.st_ino, stat.st_size, stat.st_mtime_ns]
    return result


def _release(version):
    path = version / "release-info.json"
    return _read(path)["commit"] if path.is_file() else None


def _read(path):
    return json.loads(path.read_bytes())


def _save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _sha(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


@contextmanager
def _read_locks(live):
    # 依照日更的加锁顺序。只在复制/复核时持锁，绝不为只读操作创建生产锁文件。
    with ExitStack() as locks:
        for path in (SAMPLES, TABLE):
            handle = locks.enter_context(Path(str(live / path) + ".lock").open("rb"))
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("经验池正在更新，请在日更结束后重试") from None
        yield


def _files(root, *, original=None):
    """只收集经验数据、对应的版本和日记录，排除任意目录扫描、原始报文及凭据。"""
    yield TABLE
    yield SAMPLES
    yield MANIFEST
    if (root / ROLLING).is_file():
        yield ROLLING
    for item in sorted((root / "experience_pool/runs").glob("????-??-??.json")):
        if date.fromisoformat(item.stem).isoformat() == item.stem:
            yield item.relative_to(root)
    manifest = _read(root / MANIFEST)
    for field in ("version_path", "rollback_version_path"):
        value = manifest.get(field)
        if value:
            path = Path(value)
            if path.parent != (original or root) / MANIFEST.parent or not path.name.startswith("experience_") or path.suffix != ".json":
                raise ValueError(f"版本清单 {field} 与当前经验目录不符")
            relative = MANIFEST.parent / path.name
            # 首次从空表发布时清单仍预填回滚路径，但发布器没有写旧版快照。
            if field == "rollback_version_path" and not manifest.get("previous_sha256") and not (root / relative).exists():
                continue
            yield relative


def _validate(root):
    if (root / MANIFEST.with_suffix(".json.pending")).exists():
        raise ValueError("存在待完成的经验发布，请先核实当前版本")
    manifest = _read(root / MANIFEST)
    if Path(manifest.get("runtime_path", "")).resolve() != root / TABLE:
        raise ValueError("清单运行表路径不符，请核实正在使用的 shared 和经验目录")
    active = _canonical_hash(_read(root / TABLE))
    if active != manifest.get("active_sha256"):
        raise ValueError("运行表与活动清单指纹不一致")
    if not manifest.get("version_path"):
        raise ValueError("活动清单缺少版本快照")
    for key, expected in (("version_path", active), ("rollback_version_path", manifest.get("previous_sha256"))):
        if not expected:
            continue
        path = Path(manifest.get(key) or "")
        if path.resolve() != path or path.parent != root / MANIFEST.parent or _canonical_hash(_read(path)) != expected:
            raise ValueError(f"版本快照与活动清单指纹不一致：{key}")
    return active


def _copy(source, dest, relative):
    src = source / relative
    if src.resolve() != src or not src.is_file():
        raise ValueError(f"缺少普通文件或路径含链接：{relative}")
    out = dest / relative
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, out)


def _snapshot(live, shared, before):
    with _read_locks(live):
        _validate(live)
        for path in _files(live):
            _copy(live, before, path)
        _copy(shared, before, TIMETABLE)


def _seed(before, candidate):
    shutil.copytree(before, candidate)
    # 原清单留作证据。副本必须改用候选路径，即使本次没有新增经验点。
    manifest = _read(candidate / MANIFEST)
    manifest["runtime_path"] = str(candidate / TABLE)
    for key in ("version_path", "rollback_version_path"):
        if manifest.get(key):
            manifest[key] = str(candidate / MANIFEST.parent / Path(manifest[key]).name)
    _save(candidate / MANIFEST, manifest)
    _validate(candidate)


def _paths(candidate):
    return {
        "AITC_EXPERIENCE_RUNTIME_TABLE": candidate / TABLE,
        "AITC_EXPERIENCE_POOL_STATE_DIR": candidate / TABLE.parent,
        "AITC_EXPERIENCE_VERSIONS_DIR": candidate / MANIFEST.parent,
        "AITC_EXPERIENCE_MANIFEST": candidate / MANIFEST,
        "AITC_FLOW_ALLOCATOR_SHADOW_TABLE": candidate / TABLE,
    }


def _run(version, shared, candidate, log):
    # 保留真实流量的文件身份与修改时间。日更的原始输入检查和去重由同一入口负责。
    env = dict(
        PATH=os.defpath, HOME=str(candidate), TZ="Asia/Shanghai",
        AITC_DATA_ROOT=str(candidate), AITC_RUNTIME_OUTPUT_DIR=str(shared / "logs_data"),
        **{key: str(value) for key, value in _paths(candidate).items()},
        AITC_EXPERIENCE_POOL_ARTIFACT_DIR=str(candidate / "daily"),
        AITC_EXPERIENCE_CROSS_INFO=str(version / "lib/cross_info.json"),
        AITC_LLM_ENABLED="0", AITC_ENABLE_CONFIG_SYNC="0",
    )
    command = [sys.executable, "-B", "-u", "tools/backfill_experience.py",
               "--auto", "--roads", "tongzhou", "--apply"]
    with log.open("w", encoding="utf-8") as output:
        with subprocess.Popen(command, env=env, cwd=version, stdout=subprocess.PIPE, text=True) as proc:
            for line in proc.stdout:
                output.write(line)
                output.flush()
                print(line, end="", flush=True)
            return proc.wait()


def _fingerprints(root, *, original=None):
    return {str(path): _sha(root / path) for path in (*_files(root, original=original), TIMETABLE)}


def _pack(work, report):
    """不递归打包工作目录，只收本轮白名单内文件，最后才让完整压缩包可见。"""
    _save(work / REPORT, report)
    archive = work / (work.name + ".tar.gz")
    tmp = archive.with_suffix(".tmp")
    with tarfile.open(tmp, "w:gz", compresslevel=3) as tar:
        for name in [REPORT, *report["files"]]:
            path = work / name
            if not path.is_file() or path.resolve() != path:
                raise ValueError(f"回传材料不是独立普通文件：{name}")
            tar.add(path, arcname=name, recursive=False)
    tmp.replace(archive)
    print(f"请回传 {archive}", flush=True)
    return archive


def prepare(version, shared, live, *, collect_only=False):
    reviews = shared / "experience_reviews"
    reviews.mkdir(mode=0o700, exist_ok=True)
    if reviews.is_symlink():
        raise ValueError("请使用独立的经验复核目录")
    work = Path(mkdtemp(prefix=version.name + "-", dir=reviews))
    print(f"本次工作目录 {work}", flush=True)
    before, candidate = work / "before", work / "candidate"
    _snapshot(live, shared, before)
    today = _today()
    report = dict(version=version.name, commit=_release(version), date=today.isoformat(), source=str(live),
                  config={key: _sha(version / key) for key in CONFIG},
                  files={"before/" + k: v for k, v in _fingerprints(before, original=live).items()})
    if collect_only:
        report["mode"] = "collect"
        _pack(work, report)
        return 0
    _seed(before, candidate)
    log = work / "backfill.log"
    report["history"] = _history(shared, today)
    code = _run(version, shared, candidate, log)
    if not code:
        try:
            _validate(candidate)
            if _read(candidate / SAMPLES).get("state", {}).get("pending_publication"):
                raise ValueError("样本池有待发布记录")
            _fresh_history(report, shared, candidate)
        except (ValueError, OSError) as error:
            code = 1
            report["blocked"] = str(error)
            print(f"暂不切换：{error}", flush=True)
    report.update(mode="prepare", result=code)
    report["files"]["backfill.log"] = _sha(log)
    report["files"].update({"candidate/" + k: v for k, v in _fingerprints(candidate).items()})
    report["table_changed"] = (_read(before / MANIFEST)["active_sha256"]
                               != _read(candidate / MANIFEST)["active_sha256"])
    _pack(work, report)
    if not code:
        print("请在回放认可后再复核，任务编号", work.name)
    else:
        print(f"存在缺档、待复核记录或执行异常（退出码 {code}），请保留工作目录，暂不切换。")
    return code


def _review(shared, name):
    path = shared / "experience_reviews" / name
    if not name or Path(name).name != name or path.resolve() != path or not (path / REPORT).is_file():
        raise ValueError("复核任务编号无效")
    return path


def _fresh_history(report, shared, candidate):
    today = _today()
    if report["date"] != today.isoformat():
        raise ValueError("已跨日，需重新补齐新增的来源日并复核")
    yesterday = today - timedelta(days=1)
    if any(f"{k}/{yesterday}_{k}.txt" not in report["history"] for k in ("flow", "extend")) or not (
        candidate / "experience_pool/runs" / f"{yesterday}.json"
    ).is_file():
        raise ValueError("缺少昨天的成对来源或处理记录，请核实日志截止日")
    if report["history"] != _history(shared, today):
        raise ValueError("历史日志已变化，需复核补档")


def check(version, shared, work):
    """回放后复核同一任务，旧版仍在积累经验时不能只对比发布表。"""
    report = _read(work / REPORT)
    if report["version"] != version.name or report["mode"] != "prepare" or report["result"] != 0:
        raise ValueError("不是该版本已完成的补训任务，需核对结果")
    active = Path(report["source"])
    if active != shared and active != _review(shared, active.parent.name) / "candidate":
        raise ValueError("来源目录不在 shared 内")
    candidate = work / "candidate"
    _fresh_history(report, shared, candidate)
    if _release(version) != report["commit"]:
        raise ValueError("版本提交已变化")
    expected = report["files"]
    if any(_sha(version / key) != report["config"][key] for key in CONFIG):
        raise ValueError("版本或路口配置已变化，请重新补跑")
    if _sha(shared / TIMETABLE) != expected["before/" + str(TIMETABLE)]:
        raise ValueError("时段快照已变化，请重新补跑")
    if _fingerprints(candidate) != {k.removeprefix("candidate/"): v for k, v in expected.items()
                                    if k.startswith("candidate/")}:
        raise ValueError("候选文件已变化，不能使用旧的回放结论")
    _validate(candidate)
    with _read_locks(active):
        _validate(active)
        current = {"before/" + str(path): _sha(active / path) for path in _files(active)}
        if current != {k: v for k, v in expected.items()
                       if k.startswith("before/") and k != "before/" + str(TIMETABLE)}:
            raise ValueError("旧版经验或日记录有更新，需从最新副本重跑")
    print("候选与回传一致，旧版快照未变化。仍需人工确认回放结果并停旧后再启新。")
    return candidate


def _select(version, candidate):
    """仅供回放通过后在尚未启动的新版执行。保留旧版路径和原始 shared。"""
    path = version / ".env"
    original = path.read_text(encoding="utf-8")
    keys = _paths(candidate)
    if any(k in os.environ for k in keys) or path.is_symlink() or "#" in str(candidate):
        raise ValueError("存在外部路径覆盖或配置路径无效，请核对新版环境")
    if any(line.partition("=")[0].strip() == "AITC_EXPERIENCE_POOL_STATE_DIR" for line in original.splitlines()):
        raise ValueError("该版本已设置独立经验池，禁止再次切换")
    lines = [line for line in original.splitlines() if line.partition("=")[0].strip() not in keys]
    lines.extend(f"{key}={value}" for key, value in keys.items())
    with NamedTemporaryFile("w", dir=version, encoding="utf-8", delete=False) as stream:
        stream.write("\n".join(lines) + "\n")
    Path(stream.name).replace(path)
    (candidate.parent / "selected").touch()
    print("仅新版 .env 已绑定复核副本，旧版未变。请保留该副本并按原流程启动新版。")


def _source(version, shared, previous):
    # 已上线版本执行 collect 时，必须跟随该版本实际选择的经验池。
    current = shared
    config = (version / ".env").read_text(encoding="utf-8")
    for line in config.splitlines():
        if line.partition("=")[0].strip() == "AITC_EXPERIENCE_POOL_STATE_DIR":
            pool = Path(line.partition("=")[2].strip())
            current = _review(shared, pool.parent.parent.name) / "candidate"
            if pool != current / TABLE.parent:
                raise ValueError("无法确认当前版本使用的经验池路径")
    if previous:
        source = shared
        if previous != "shared":
            prior = _review(shared, previous)
            if not (prior / "selected").is_file():
                raise ValueError("所指定的旧任务未绑定上线版本")
            source = prior / "candidate"
        if current != shared and current != source:
            raise ValueError("指定来源与该版本正在使用的经验池不符")
        return source
    if current == shared and any((shared / "experience_reviews").glob("*/selected")):
        raise ValueError("检测到曾切换经验池，请指定 --from-review 在用编号，已回滚原池则填 shared")
    return current


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("prepare", "collect"):
        sub.add_parser(action).add_argument("--from-review", help="旧版已经启用的复核任务编号")
    for action in ("check", "select"):
        sub.add_parser(action).add_argument("review", help="已回传并完成复核的任务编号")
    args = parser.parse_args(argv)
    os.umask(0o077)
    shared = (ROOT.parent / "shared").resolve(strict=True)
    if args.action in ("prepare", "collect"):
        live = _source(ROOT, shared, args.from_review)
        return prepare(ROOT, shared, live, collect_only=args.action == "collect")
    work = _review(shared, args.review)
    candidate = check(ROOT, shared, work)
    if args.action == "select":
        _select(ROOT, candidate)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError) as error:
        sys.exit(f"未完成，请核对：{error}")
