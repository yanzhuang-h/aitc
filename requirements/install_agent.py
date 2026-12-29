"""从已核对 SHA 的源码导出离线安装独立 Agent。仅用于隔离演练，不启停服务。"""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory


_RECEIPT = ".agent-install.json"


def _destination(root, version):
    if (not os.getuid() or sys.version_info[:2] != (3, 11)
            or {name for _, name in socket.if_nameindex()} != {"lo"}):
        raise ValueError("仅用于非特权 Python 3.11 私有回环环境")
    if not re.fullmatch("[0-9a-f]{40}", version):
        raise ValueError("请提供完整的 Git SHA")
    root = Path(root).absolute()
    if root.resolve() != root:
        raise ValueError("安装根路径不能包含链接或父目录跳转")
    for path in (root, root / "versions", root / "private", root / "sessions", root / "logs"):
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = path.stat()
        if path.resolve() != path or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("请使用当前账户专属的独立私有目录")
    dst = root / "versions" / version
    if dst.is_symlink():
        raise ValueError("版本目录不能是链接")
    return dst


def _fingerprints(base, files, *, entry="agents/plan_cli.py"):
    result = {}
    for rel in files:
        path = base / rel
        if (not rel or Path(rel).as_posix() != rel or rel in result
                or Path(rel).is_absolute() or ".." in Path(rel).parts
                or path.resolve() != path or not path.is_file()):
            raise ValueError("需要清单中的全部普通文件，禁止重复或越界")
        result[rel] = sha256(path.read_bytes()).hexdigest()
    if entry not in result:
        raise ValueError(f"清单缺少入口 {entry}")
    return result


# -I 排除开发机 PYTHONPATH 和用户 site，只显式加入当前版本。安装清单以外的
# 同名第三方模块不能替代缺失的独立服务源码。
_IMPORT_CHECK = """
from pathlib import Path
import sys
root = Path.cwd()
assert Path(sys.prefix) == root / ".venv" and sys.prefix != sys.base_prefix
sys.path.insert(0, str(root))
import agents.plan_cli, agents.ops_agent, agents.ops_runtime
files = set(sys.argv[1:])
if "agent/plan_cli.py" in files:
    from agent import plan_cli as cli
    assert agents.plan_cli.main is cli.main and agents.plan_cli.local_gateway is cli.local_gateway
    assert not {"core", "datahub", "runtime", "control", "safety"} & sys.modules.keys()
if "contracts/tool_response.py" in files:
    assert "app" not in sys.modules and not (root / "app").exists()
if "lib/_local_json_store.py" not in files:
    assert "lib" not in sys.modules
packages = {f.partition("/")[0] for f in files}
for name, module in tuple(sys.modules.items()):
    if name.partition(".")[0] in packages and getattr(module, "__file__", None):
        path = Path(module.__file__).resolve()
        if not path.is_relative_to(root) or path.relative_to(root).as_posix() not in files:
            raise ImportError("独立安装清单外的模块 " + name)
assert Path(agents.plan_cli.__file__).resolve() == root / "agents/plan_cli.py"
"""


def _receipt(dst, name):
    path = dst / name
    if path.is_symlink() or not path.is_file():
        raise ValueError("没有可复核的同服务收据")
    return json.loads(path.read_bytes())


def _inventory(dst, files, receipt_name):
    # 不扫描虚拟环境。拒绝额外源码、同名扩展、重复资源或运行数据混入。
    for node in dst.iterdir():
        if node.is_symlink():
            raise ValueError("版本目录不能混入链接")
        if node.name in {".venv", receipt_name}:
            continue
        for path in ([node] if not node.is_dir() else node.rglob("*")):
            if path.is_symlink() or (not path.is_dir() and path.relative_to(dst).as_posix() not in files):
                raise ValueError("版本目录存在收据之外的文件")


def _verify(dst, receipt):
    _inventory(dst, receipt["files"], _RECEIPT)
    if receipt["sha"] != dst.name or _fingerprints(dst, receipt["files"]) != receipt["files"]:
        raise ValueError("安装文件或版本不一致，保留当前版本")
    python = dst / ".venv/bin/python"
    env = dict(PATH=os.defpath, HOME=str(dst))
    subprocess.run([python, "-I", "-m", "pip", "--isolated", "check"], cwd=dst, env=env, check=True)
    subprocess.run([python, "-I", "-B", "-c", _IMPORT_CHECK, *receipt["files"]],
                   cwd=dst, env=env, check=True, timeout=40)


def _prepare(root, src, version, wheels, files, *, entry="agents/plan_cli.py",
             dependencies=("requirements.txt", "requirements/agent.txt"), receipt_file=_RECEIPT,
             verify=_verify):
    src = Path(src).resolve()
    if (src / ".git").exists() or (src / ".env").exists() or Path(root).resolve().is_relative_to(src):
        raise ValueError("需使用干净 Git 导出并另选独立安装根")
    dst = _destination(root, version)
    sources = _fingerprints(src, files, entry=entry)
    hashes = _fingerprints(src, dependencies, entry=dependencies[-1]) if dependencies else {}
    receipt = dict(sha=version, files=sources, dependencies=hashes)
    if dst.exists():
        if receipt != _receipt(dst, receipt_file):
            raise ValueError("该版本已安装且来源不一致，请核对导出版本")
        verify(dst, receipt)
        return dst
    if dependencies:
        wheels = Path(wheels).resolve(strict=True)
        if not wheels.is_dir():
            raise ValueError("需要本机离线轮子目录")
    # venv 脚本绑定绝对路径。在最终目录构建，校验通过前不改 current。
    dst.mkdir(mode=0o700)
    try:
        for rel in sources:
            (dst / rel).parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(src / rel, dst / rel)
        env = dict(PATH=os.defpath, HOME=str(dst))
        subprocess.run([sys.executable, "-I", "-m", "venv", dst / ".venv"], env=env, check=True)
        if dependencies:
            subprocess.run([dst / ".venv/bin/python", "-I", "-m", "pip", "--isolated", "--disable-pip-version-check",
                            "install", "-q", "--no-cache-dir", "--no-index", "--find-links", wheels, "--only-binary=:all:",
                            "-r", src / dependencies[-1]], env=env, check=True)
        verify(dst, receipt)
        (dst / receipt_file).write_text(json.dumps(receipt))
    except BaseException:
        # 仅清理由上面 mkdir 独占新建的目录，私有配置、会话、日志都在版本目录外。
        shutil.rmtree(dst)
        raise
    return dst


# 独立 Agent 只带响应契约、注册表和类型校验。旧导出只接受曾发布的 app 文件组合。
_TOOL_FILES = {"contracts/tool_response.py", "infra/__init__.py", "infra/schema_types.py",
               "infra/tool_registry.py"}
_EVIDENCE_FILES = {"contracts/evidence_time.py", "infra/evidence_trace.py"}
_LEGACY_APP = {"app/__init__.py", "app/core/__init__.py", "app/core/models/__init__.py",
               "app/core/models/contract_types.py", "app/core/models/decision_result.py",
               "app/core/models/tool_response.py", "app/core/tool_registry.py"}


def install(root, src, version, wheels):
    files = (Path(src) / "requirements/agent-files.txt").read_text().splitlines()
    # 旧导出仍使用三个 DataHub 模块。新版本只带纯契约，不允许混装。
    shared = {"contracts/__init__.py", "contracts/observation.py"}
    if (Path(src) / "contracts/observation.py").is_file() or any(f.startswith("contracts/") for f in files):
        # 旧版本只有 observation。新契约须随源码完整安装，禁止按目录放行。
        scope = "contracts/read_scope.py"
        if (Path(src) / scope).is_file() or scope in files:
            shared.add(scope)
        if not shared.issubset(files):
            raise ValueError("独立清单缺少只读观测契约")
    else:
        shared = {"datahub/archive_index.py", "datahub/classifier.py", "datahub/flow_index.py"}
    app = {name for name in files if name.startswith("app/")}
    if (Path(src) / "contracts/tool_response.py").is_file() or _TOOL_FILES.intersection(files):
        if app or not _TOOL_FILES.issubset(files) or "contracts/read_scope.py" not in files:
            raise ValueError("独立清单须包含完整的共享工具契约，不能混入旧 app")
        shared.update(_TOOL_FILES)
        if _EVIDENCE_FILES.intersection(files) or any((Path(src) / name).is_file() for name in _EVIDENCE_FILES):
            if not _EVIDENCE_FILES.issubset(files):
                raise ValueError("独立清单缺少取证时刻或追踪模块")
            shared.update(_EVIDENCE_FILES)
    elif app in (_LEGACY_APP, _LEGACY_APP | {"app/core/traffic_handlers.py"}):
        shared.update(app)
    else:
        raise ValueError("独立清单缺少旧版工具类型")
    # 旧 Agent 清单只用过这对文件。兼容整对旧声明，不再按 lib/ 目录放行。
    legacy = {name for name in files if name.startswith("lib/")}
    if legacy and legacy != {"lib/__init__.py", "lib/_local_json_store.py"}:
        raise ValueError("独立清单只兼容旧版 JSON 模块")
    shared.update(legacy)
    for name in files:
        if ((name not in shared and not name.startswith(("agent/", "agents/", "models/")))
                or not name.endswith((".py", ".md"))):
            raise ValueError("独立清单只允许 Agent 源码和资源")
    # 只校验新安装清单的资源位置。已安装旧版本仍按自己的收据复核和回切。
    resources = {name for name in files if name.endswith(".md")}
    # 兼容使用现行安装器复核旧版源码的回退演练。两个目录不可混用。
    owner = "agent" if (Path(src) / "agent/ops_prompts.py").is_file() else "agents"
    if resources != {f"{owner}/ops_prompts.md", f"{owner}/skills/aitc-timing-evidence/SKILL.md"}:
        raise ValueError("独立清单应只包含总控提示词与技能两份资源")
    return _prepare(root, src, version, wheels, files)


def _select(dst):
    root = dst.parents[1]
    current = root / "current"
    if current.exists() and not current.is_symlink():
        raise ValueError("current 已有非链接文件，拒绝替换")
    with TemporaryDirectory(dir=root) as work:
        link = Path(work) / "current"
        link.symlink_to(dst)
        link.replace(current)


def activate(root, version):
    dst = _destination(root, version)
    _verify(dst, _receipt(dst, _RECEIPT))
    _select(dst)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--install", metavar="SHA", help="准备版本，检查通过后原子切换链接")
    mode.add_argument("--activate", metavar="SHA", help="复核并选用已安装版本")
    parser.add_argument("--wheels", type=Path)
    args = parser.parse_args()
    if bool(args.install) != bool(args.wheels):
        parser.error("仅安装时需要 --wheels")
    os.umask(0o077)
    if args.install:
        dst = install(args.root, Path(__file__).resolve().parents[1], args.install, args.wheels)
        _select(dst)
    else:
        activate(args.root, args.activate)
    print("current", args.install or args.activate)


if __name__ == "__main__":
    main()
