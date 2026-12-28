"""仅供发布回归。交付树保持原样，测试和只读审计材料按发布提交单独导出。"""
from contextlib import contextmanager
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory

from .release_layout import ReleaseError


SUITES = ("test", "lib/data_ANS/tests", "lib/control_functions/tests",
          "lib/control_functions/global_processors/tests")
PROBE = "tools/phase5_probe.py"
# 对应 tools.control_config_audit.audit 的静态依据。不能把 .py 放回编译目录。
AUDIT_FILES = (
    "Lambdas.py", "lib/DQN_Select.py", "lib/road_groups.py", "lib/Global_intersection_coordinate.py",
    "lib/intersection_strategy.py", "lib/data_ANS/flow_allocator_shadow.py",
    "lib/data_ANS/lane_policy.py", "lib/data_ANS/cycle_quality.py",
    "lib/control_functions/global_processors/phase_adapter.py",
    "offline_tools/offline_trainer/phase_definitions.py", "lib/road_info.json", "lib/cross_info.json",
    "lib/road_state.json", "lib/plan_id_overrides.json",
)


def _sha(root):
    commit = json.loads((root / "release-info.json").read_bytes())["commit"]
    if not isinstance(commit, str) or not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise ReleaseError("发布回归缺少有效提交号")
    return commit


def _digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _snapshot(root):
    files = {}
    for path in root.rglob("*"):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ReleaseError(f"回归目录含链接或非普通文件 {rel}")
        st = path.stat()
        # 现场环境仅检查元数据，绝不读取、复制或向子进程传递其内容。
        if rel == ".env":
            files[rel] = (st.st_ino, st.st_mode, st.st_size, st.st_ctime_ns)
        elif path.is_file():
            files[rel] = (st.st_mode, _digest(path))
        else:
            files[rel] = (st.st_mode,)
    return files


def verified_audit_root(root: Path) -> Path:
    """供编译测试显式取得同 SHA 静态副本，失败不能改用开发机源码。"""
    path = Path(os.environ.get("AITC_RELEASE_AUDIT_ROOT", ""))
    commit = _sha(root)
    run = root.resolve().parent
    if (not path.is_absolute() or path.resolve() != path or run.name != "run"
            or path != run.parent / "audit" or any(path.is_relative_to(Path(p).resolve()) for p in sys.path)
            or os.environ.get("AITC_RELEASE_TEST_SHA") != commit):
        raise ReleaseError("静态审计目录或版本不可信")
    for rel in (*AUDIT_FILES, "manifest.json"):
        if not (path / rel).is_file() or (path / rel).resolve() != path / rel:
            raise ReleaseError(f"静态审计文件缺失或越界 {rel}")
    actual = {rel: _digest(path / rel) for rel in AUDIT_FILES}
    if json.loads((path / "manifest.json").read_bytes()) != {"commit": commit, "files": actual}:
        raise ReleaseError("静态审计文件或版本与清单不符")
    return path


def _inject(repository, work, target, commit, suites):
    # 从 Git 对象取材料，不能使用工作树的测试或在原树上取消裁剪。
    archive = work / "tests.tar"
    paths = (*suites, PROBE, *AUDIT_FILES)
    run = subprocess.run(["git", "archive", "--format=tar", "-o", archive, commit, "--", *paths],
                         cwd=repository, capture_output=True, timeout=90)
    if run.returncode:
        raise ReleaseError(f"无法从发布提交导出测试材料 {commit}")
    source = work / "audit"
    source.mkdir()
    with tarfile.open(archive) as tar:
        entries = tar.getmembers()
        if tar.pax_headers.get("comment") != commit or any(not (e.isfile() or e.isdir()) for e in entries):
            raise ReleaseError("Git 测试归档版本不符或含链接")
        tar.extractall(source, filter="data")
    for rel in (*suites, PROBE):
        if not (source / rel).exists():
            raise ReleaseError(f"测试材料缺少 {rel}")
        (target / rel).parent.mkdir(parents=True, exist_ok=True)
        (source / rel).rename(target / rel)
    manifest = dict(commit=commit, files={rel: _digest(source / rel) for rel in AUDIT_FILES})
    (source / "manifest.json").write_text(json.dumps(manifest))
    for rel in (*AUDIT_FILES, "manifest.json"):
        (source / rel).chmod(0o444)
    return source


@contextmanager
def isolated_copy(root: Path, repository: Path, suites):
    if not suites or suites[0] != "test" or len(set(suites)) != len(suites) or not set(suites) <= set(SUITES):
        raise ReleaseError("发布回归必须包含主套件，且每套只执行一次")
    before = _snapshot(root)
    if any(rel in before for rel in (*SUITES, PROBE)):
        raise ReleaseError("交付树已经混入测试材料")
    commit = _sha(root)
    with TemporaryDirectory(prefix="release-tests-") as tmp:
        work = Path(tmp).resolve()
        # pytest 收集带 __init__.py 的版本包时会将包的父目录加入 sys.path。
        # 静态源码放在 work/audit，绝不落入这个可导入目录。
        target = work / "run" / root.name
        try:
            shutil.copytree(root, target, ignore=shutil.ignore_patterns(".env"))
            delivery = {rel: info for rel, info in before.items() if rel != ".env"}
            if _snapshot(target) != delivery:
                raise ReleaseError("测试副本与交付树不符")
            audit = _inject(repository, work, target, commit, suites)
            info = {"commit": commit, "verified_files": sum(len(v) == 2 for v in delivery.values())}
            yield target, audit, info
            final = _snapshot(target)
            if any(final.get(name) != value for name, value in delivery.items()):
                raise ReleaseError("回归过程中交付模块副本已变化")
        finally:
            if _snapshot(root) != before:
                raise ReleaseError("回归前后交付树发生变化，禁止出包")
