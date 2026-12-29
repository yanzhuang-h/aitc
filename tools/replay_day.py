"""按北京日期核对录制输入、同批决策和 SEND。只运行测试端已有源码，从不执行包内代码。"""
import argparse
from contextlib import closing
from datetime import date, datetime, time, timedelta
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
ZONE = ZoneInfo("Asia/Shanghai")


def _read(path):
    return json.loads(path.read_bytes())


def _write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n", encoding="utf-8")


def _offline(output):
    """命令专用进程。除私有输出（含临时文件）外不得写文件，网络、外部程序默认关闭。"""
    def guard(event, args):
        if event in {"socket.connect", "socket.bind", "socket.getaddrinfo", "socket.sendto",
                     "os.system", "os.exec", "os.posix_spawn", "subprocess.Popen"}:
            raise PermissionError("离线回放拒绝外部请求")
        if event == "open":
            if isinstance(args[0], int) or args[0] == os.devnull:
                return
            if not args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
                return
        elif event not in {"os.remove", "os.rmdir", "os.mkdir", "os.rename", "os.link", "os.symlink"}:
            return
        for name in args[:2 if event in {"os.rename", "os.link", "os.symlink"} else 1]:
            if not Path(os.fsdecode(name)).resolve().is_relative_to(output):
                raise PermissionError("离线回放拒绝修改归档及外部文件")
    sys.addaudithook(guard)


def _private_code(target):
    # 避免工程目录中的 .env、历史硬编码相对路径和本地表进入复算。
    target.mkdir()
    for name in ("app", "agent", "agents", "contracts", "core", "datahub", "runtime", "infra", "control", "models", "lib",
                 "safety", "time_schedule", "tools", "legacy", "offline_tools"):
        for src in (ROOT / name).rglob("*"):
            if src.suffix not in (".py", ".so"):
                continue
            dst = target / src.relative_to(ROOT)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
    for src in ROOT.iterdir():
        if src.suffix in (".py", ".so"):
            shutil.copyfile(src, target / src.name)


def _process(code, function, params, work, **env):
    # 只把经过筛选的运行参数传入新解释器，不能沿用机器上的经验表、网络、代理或模型配置。
    clean = dict(TZ="Asia/Shanghai", HOME=str(work), TMPDIR=str(work), OPENBLAS_NUM_THREADS="1",
                 OMP_NUM_THREADS="1", AITC_LLM_ENABLED="false", AITC_LLM_REQUIRED="false",
                 AITC_ENABLE_CONFIG_SYNC="false", AITC_EXPERIENCE_POOL_ENABLED="false",
                 AITC_ENABLE_PREDICTION_SCHEDULER="false", **env)
    cmd = [sys.executable, "-I", "-B", "-c",
           "import sys,json;sys.path.insert(0,sys.argv[1]);from tools import replay_day;"
           "getattr(replay_day,sys.argv[2])(json.load(sys.stdin))", str(code), function]
    subprocess.run(cmd, cwd=work, env=clean, input=json.dumps(params), text=True,
                   check=True, stdout=subprocess.DEVNULL)


def _index(task):
    _offline(Path(task["work"]))
    # 仅验包和读输入时，不能让包的 __init__ 预先装配在线应用和本机默认配置。
    # _process 已将隔离源码根放在首位，避免 datahub/contracts.py 遮蔽顶层 contracts。
    sys.path[1:1] = [str(ROOT / "datahub"), str(ROOT / "runtime")]
    from daily_package import unpack, verify
    from day_inputs import build_index, iter_records
    from tools.day_batches import select_batches

    root, work = Path(task["folder"]), Path(task["work"])
    day = task["day"]
    packages = list(root.glob("*.tar.gz"))
    if packages:
        if packages != [root / (day + ".tar.gz")] or (root / "manifest.json").exists():
            raise ValueError("日目录的包名不符或来源不唯一")
        root = unpack(packages[0], work / "extracted")
    sealed = any((root / key).exists() for key in ("manifest.json", "SHA256SUMS", "config_versions", "releases"))
    manifest = verify(root, day) if sealed else None
    db = work / "events.sqlite"
    inputs = build_index(root, day, db, manifest)
    start, end = task["start"], task["end"]
    groups, gaps = [], []
    if manifest:
        activations = {}
        groups, gaps = select_batches(root, manifest, start, end, task["batch"], activations=activations)
        for group in groups:
            group["warmup_versions"] = _warmup_versions(manifest["timeline"], activations, group,
                                                         manifest.get("config_events", ()))
        gaps.extend(manifest["gaps"])
    else:
        gaps.append("旧目录缺少同期版本清单、配置、控制器时段表、经验与批次绑定，仅复核原始输入")
    previous = str(date.fromisoformat(day) - timedelta(days=1))
    learning = {"source_date": previous, "records": []}
    if manifest:
        learning["records"] = manifest.get("learning", [])
    else:
        path = root / (previous + ".json")
        if path.is_file() and path.resolve() == path:
            try:
                report = _read(path)
                if isinstance(report, dict) and report.get("source_date") == previous:
                    learning["records"].append({"run": path.name, "status": report.get("status")})
                else:
                    gaps.append("旧目录日更来源日不符")
            except (ValueError, OSError):
                gaps.append("旧目录日更记录不可读")
    inputs["learning"] = learning
    if inputs["truncated"]:
        gaps.append("存在超长行，输入已截断")
    for info in [*inputs["sources"], inputs["send"], inputs["shadow"]]:
        if info and (info["invalid_lines"] or info["missing_timestamps"] or info["inferred_records"]):
            gaps.append(f"{info['kind']} 坏行 {info['invalid_lines']}，缺时钟 {info['missing_timestamps']}，"
                        f"推断时刻 {info['inferred_records']}")
    # 旧目录也实际顺序读取有效时段，不为缺失配置拼造历史决策。
    with closing(sqlite3.connect(db.as_uri()+"?mode=ro&immutable=1", uri=True)) as connection:
        inputs["at_end_excluded"] = connection.execute("SELECT count(*) FROM events WHERE stamp=?", (end,)).fetchone()[0]
        count = connection.execute("SELECT count(*) FROM events WHERE stamp>=? AND stamp<?", (start, end)).fetchone()[0]
    if not groups:
        consumed = sum(1 for row in iter_records(db, start, end) if row.received_at < end)
        if count != consumed:
            raise ValueError("取证时段记录数与索引不一致")
    _write(work / "selection.json", dict(root=str(root), groups=groups, gaps=gaps, inputs=inputs,
                                        selected_inputs=count, status=manifest["status"] if sealed else "legacy"))


def _warmup_versions(timeline, activations, group, events=()):
    """按批次切换时刻取预热版本，含窗口左侧生效版本和两次批次之间未产出结果的撤销。"""
    first = group["decision_times"][0]
    versions = []
    # 时间线对同一纳秒只保留最终态。不得丢失夹在两个相同配置间的撤权。
    revisions = {}
    for row in events:
        revisions.setdefault(row["at_ns"], []).append(row["config_id"])
    for index, point in enumerate(timeline):
        if point["at_ns"] > round(first * 1_000_000) * 1000:
            break
        if point["boot_id"] != group["boot_id"]:
            versions.clear()
            continue
        identity, activated = point["config_id"], activations.get(index)
        for interim in revisions.get(point["at_ns"], ())[:-1]:
            if not versions or versions[-1]["config_id"] != interim:
                versions.append(dict(config_id=interim, at=point["at_ns"] / 1e9, activated=None))
        if versions and versions[-1]["config_id"] == identity:
            # 日更或经验切换本身不清理路口输入。
            if versions[-1]["activated"] is None:
                versions[-1]["activated"] = activated
        else:
            versions.append(dict(config_id=identity, at=point["at_ns"] / 1e9, activated=activated))
        if activated is not None and activated <= first - 660:
            versions = versions[-1:]
    return versions if len(versions) > 1 else []


def _worker(task):
    _offline(Path(task["work"]))
    from runtime.replay import run_worker
    if task["options"].get("tongzhou"):
        from tools.replay_tongzhou import observe_flow
        with observe_flow() as observe_batch:
            return run_worker(task["options"], "replay", observe_batch=observe_batch)
    run_worker(task["options"], "replay")


def _bind_materials(root, identity, state):
    """仅复制日包中的有效字段。旧包可对照复算输出，无法证明核准底数与历史相同。"""
    from tools.daily_logs import decision_materials
    context = {"context_id": identity, "status": "disabled", "comparable": identity != "legacy"}
    if identity in ("legacy", "disabled"):
        if identity == "legacy":
            context["status"] = "legacy_unknown"
        return context, {}
    data = decision_materials(root, identity)
    approved = data["approved"]
    if approved is not None:
        if (not isinstance(approved, dict) or approved.get("status") != "approved"
                or not approved.get("version") or not isinstance(approved.get("roads"), dict)):
            raise ValueError("核准底数缺项")
        path = state / "approved_fine_turn.json"
        _write(path, approved)
        context.update(status="enabled", version=approved["version"],
                       sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    return context, data["learning_layout"]


def _run_segment(code, work, data, group, output, road, midnight):
    """每次切换配置/池/程序重新绑定，预热不越过本次启动或日界。"""
    root = Path(data["root"])
    config = root / "config_versions" / group["config_id"] / "files"
    pool = root / "experience_history" / group["experience_id"] / "files"
    boot = _read(root / "releases" / group["boot_id"] / "run.json")
    start = max(midnight, boot["started_ns"] / 1e9, group["decision_times"][0] - 660)
    state = output / "state"
    state.mkdir(parents=True)
    runtime = state / "datahub/runtime"
    runtime.mkdir(parents=True)
    table = config / "datahub/runtime/controller_timetable.json"
    if not table.is_file():
        raise ValueError("缺少该段控制器时段表")
    shutil.copyfile(table, runtime / table.name)
    versions = state / "config_versions"
    versions.mkdir()
    from app import config_store
    hashes = _read(config.parent / "manifest.json")
    if config_store.PUBLICATION in hashes:
        shutil.copyfile(config / config_store.PUBLICATION, state / config_store.PUBLICATION)
    context, layout = _bind_materials(root, group.get("context_id", "legacy"), state)
    _write(versions / "active.json", {"id": group["config_id"], "files": hashes, "learning_layout": layout})
    flags = {k: str(v) for k, v in boot["flags"].items() if k in {
        "AITC_FLOW_ALLOCATOR_PILOT_MODE", "AITC_FLOW_ALLOCATOR_PILOT_ROADS",
        "AITC_FLOW_ALLOCATOR_SHADOW_ENABLED", "AITC_FLOW_ALLOCATOR_SHADOW_ROADS",
        "AITC_GREEN_WAVE_SHADOW_ENABLED", "AITC_DECISION_INTERVAL_SECONDS"}}
    interval = float(flags.get("AITC_DECISION_INTERVAL_SECONDS", 50))
    opts = dict(day_index=str(work / "events.sqlite"), day_sources=data["inputs"]["sources"],
                approved_context=context, tongzhou=data.get("tongzhou", False),
                batch_ids=group["batch_ids"], decision_times=group["decision_times"],
                warmup_versions=group.get("warmup_versions", []),
                prediction_dir=str(root), start_at=start, interval=interval, output=str(output), road=road)
    _process(code, "_worker", dict(work=str(output), options=opts), output, **flags,
             AITC_DATA_ROOT=str(state), AITC_CONFIG_ROOT=str(config),
             AITC_EXPERIENCE_VERSIONS_DIR=str(pool / "experience_versions"),
             AITC_EXPERIENCE_RUNTIME_TABLE=str(pool / "experience_pool/online_experience.json"))
    path = output / "replay/summary.json"
    result = _read(path)
    # 临时解包路径随运行改变。比较时以校验过的同日日包文件摘要为准。
    result["prediction_dir"] = "verified_day"
    result["day_inputs"] = {**{k: group[k] for k in ("config_id", "experience_id", "boot_id")},
                            "flags": flags, "predictions": data["predictions"], "approved_context": context,
                            "records_before_start": result["records_before_start"], "warmup_start": start}
    _write(path, result)
    return dict(rounds=len(result["rounds"]), published=result["published_traces"],
                warmup_filter=result["warmup_filter"],
                registration=result["registration"], warmup_start=start, approved_context=context,
                **{k: group[k] for k in ("boot_id", "commit", "config_id", "experience_id")})


def _window(day, begin, finish):
    current = date.fromisoformat(day)
    if current.isoformat() != day:
        raise ValueError("日期须为 YYYY-MM-DD")
    def clock(value):
        stamp = time.fromisoformat(value)
        if stamp.tzinfo:
            raise ValueError("使用北京时间")
        return datetime.combine(current, stamp, ZONE).timestamp()
    midnight = clock("00:00")
    start = clock(begin)
    end = midnight + 86400 if finish == "24:00" else clock(finish)
    if end <= start:
        raise ValueError("需指定当日非空时段")
    return current, midnight, start, end


def _execute(args, work, output, observe_plan=None):
    current, midnight, start, end = _window(args.day, args.start, args.end)
    code = work / "src"
    _private_code(code)
    base = args.base.absolute()
    folder = base / args.day
    if not folder.exists():
        folder = next((base / name for name in (f"{current.month}.{current.day}", current.strftime("%m.%d"))
                       if (base / name).is_dir()), folder)
    if not folder.is_dir() or folder.resolve() != folder:
        raise ValueError("日期目录缺失或包含链接")
    _process(code, "_index", dict(day=args.day, folder=str(folder), work=str(work),
                                  start=start, end=end, batch=args.batch), work)
    data = _read(work / "selection.json")
    root = Path(data.pop("root"))
    groups = data.pop("groups")
    info = dict(day=args.day, start=start, end=end, road=args.road, batch=args.batch, **data,
                segments=[], servers_started=False, actual_send_attempted=False, field_verified=False,
                method="仅回读输入", history_verified=False)
    evidence = None
    if getattr(args, "tongzhou", False):
        from tools.replay_tongzhou import TongzhouEvidence
        evidence = TongzhouEvidence()
        data["tongzhou"] = True
    if groups:
        manifest = _read(root / "manifest.json")
        data["predictions"] = {k: v["sha256"] for k, v in manifest["files"].items()
                               if k.startswith(("flow_predictions/", "queue_predictions/"))}
        data["root"] = str(root)
        info["method"] = "当前代码按历史批次复算，切段后重新预热，未证明历史控制状态一致"
        for index, group in enumerate(groups, 1):
            if group["decision_times"][0] - midnight < 600:
                info["gaps"].append("日界前窗口未带入，仅可核对当日已到达的输入")
            try:
                result = _run_segment(code, work, data, group, output / f"{index:04d}", args.road, midnight)
            except (ValueError, subprocess.CalledProcessError) as exc:
                info["gaps"].append(f"第 {index} 段缺少必要材料或复算失败 ({type(exc).__name__})")
                continue
            info["segments"].append(dict(index=index, **result))
            if not result["approved_context"]["comparable"]:
                info["baseline_notice"] = "旧包没有核准底数启用及版本证据。仅可对照复算输出，不证明历史输入等价。"
            for message in result["warmup_filter"]["gaps"]:
                info["gaps"].append(f"第 {index} 段 {message}")
        if info["segments"]:
            from tools.day_batches import compare_history
            success = {item["index"] for item in info["segments"]}
            checked = [group if index in success else None for index, group in enumerate(groups, 1)]
            info["history"] = compare_history(root, checked, output, (info["inputs"]["send"] or {}).get("path"),
                                              observe_plan=observe_plan, tongzhou=evidence)
            if not info["history"]["rows"]:
                info["gaps"].append("所选路口没有匹配的复算结果")
            elif info["history"]["conflicting_decisions"] or info["history"]["invalid_lines"]:
                info["gaps"].append("存在冲突或无法解析的历史证据")
        if _read(root / "manifest.json") != manifest:
            raise ValueError("归档清单在复算时发生变化")
    if evidence:
        info["gaps"].extend(evidence.gaps())
        info["tongzhou"] = "tongzhou_roads.json"
        _write(output / info["tongzhou"], evidence.summary(info))
    info["program_sha256"] = _code_digest(code)
    return info


def _code_digest(code):
    digest = hashlib.sha256()
    for path in sorted(f for f in code.rglob("*") if f.suffix in (".py", ".so")):
        digest.update(str(path.relative_to(code)).encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day")
    parser.add_argument("--base", type=Path, default=Path("/srv/shared"))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--start", default="00:00")
    parser.add_argument("--end", default="24:00")
    focus = parser.add_mutually_exclusive_group()
    focus.add_argument("--road")
    focus.add_argument("--tongzhou", action="store_true", help="额外输出通州逐口证据 tongzhou_roads.json")
    parser.add_argument("--batch")
    parser.add_argument("--compare", type=Path)
    parser.add_argument("--brief", action="store_true", help="终端显示批次摘要。配合 --road 查看单口，仍计算全仓")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        _window(args.day, args.start, args.end)
        if args.road and not (args.road.isascii() and args.road.isdigit()):
            raise ValueError("路口编号无效")
        if args.output:
            output = args.output.absolute()
            if output.resolve() != output or output.is_relative_to(args.base.resolve()):
                raise ValueError("请在归档根目录外指定全新输出目录")
            output.mkdir(mode=0o700)
        else:
            output = Path(tempfile.mkdtemp(prefix="aitc-replay-" + args.day + "-", dir="/tmp"))
        if args.brief:
            from tools.replay_brief import Brief
            brief = Brief(args.road)
        with tempfile.TemporaryDirectory(dir=output) as folder:
            info = _execute(args, Path(folder), output, brief.observe if args.brief and args.road else None)
        if args.compare:
            from tools.compare_release_replays import compare_replays
            left = _read(args.compare / "report.json")
            keys = ("day", "start", "end", "road", "batch")
            if (not info["segments"] or any(info[k] != left[k] for k in keys)
                    or [s["index"] for s in left["segments"]] != [s["index"] for s in info["segments"]]):
                raise ValueError("不可比，筛选条件或可复算段不一致")
            info["comparisons"] = [compare_replays(args.compare / path, output / path)
                                   for path in [f"{s['index']:04d}/replay" for s in info["segments"]]]
        _write(output / "report.json", info)
        if args.brief:
            brief.show(info, output, args.compare)
        else:
            print(json.dumps(dict(report=str(output / "report.json"), status=info["status"],
                                  inputs=info["selected_inputs"], segments=len(info["segments"]),
                                  gaps=info["gaps"][:8]), ensure_ascii=False))
        if info["gaps"] or not info["segments"]:
            return 2
        return int(any(c["status"] != "identical_in_sample" for c in info.get("comparisons", [])))
    except (ValueError, TypeError, KeyError, OSError, subprocess.CalledProcessError) as exc:
        detail = "隔离子进程退出，见前述校验错误" if isinstance(exc, subprocess.CalledProcessError) else str(exc)[:210]
        print("无法完成回放", detail, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    sys.exit(main())
