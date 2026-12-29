"""私有回环用的 Core / 只读桥 / 模型契约安装演练，沿用独立 Agent 的环境和切换逻辑。"""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

if __package__:
    from . import install_agent
else:  # python -I requirements/install_service.py
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import install_agent
    finally:
        sys.path.pop(0)

BASE = "80883e3b6b6b0aac08dd6ae816eb733108b2b56e"
ENTRY = {"core": "runtime/plan_core.py", "core-mcp": "runtime/plan_core.py",
         "model": "model/service.py", "agent": "agents/plan_cli.py"}
# 验收只装部署说明、检查器和合成替身，不带 0.6B 冒烟脚本、推理引擎或权重。
MODEL_PROFILE = ("model/__init__.py", "model/service.py", "model/qwen8b.json")
MODEL_FILES = (*MODEL_PROFILE, "test/fixtures/openai_stub.py")
_DEPS = ("requirements.txt", "requirements/core.txt")


def _source(src, version):
    if any((src / name).exists() or (src / name).is_symlink() for name in (".git", ".env")):
        raise ValueError("仅允许同一提交的干净 Git 导出")
    # 只核对 git archive 已有版本标记，评测模块不运行、不进入独立服务。
    marker = src / "tools/eval_ops_agent.py"
    if (marker.is_symlink() or marker.resolve() != marker
            or re.findall(r'^ARCHIVE_COMMIT = "([0-9a-f]{40})"$', marker.read_text(), re.M) != [version]):
        raise ValueError("请重新核对原始导出的 Git SHA")


def _files(service, src, version):
    _source(src, version)
    if service == "model":
        return MODEL_FILES
    # 80883e3 没有独立 Core 清单。仅此已核对的旧版使用兼容清单，禁止缺件时另选源码。
    manifests = Path(__file__).parent if version == BASE else src / "requirements"
    def manifest(name):
        path = manifests / name
        if path.resolve() != path or not path.is_file():
            raise ValueError("需要同一导出的独立安装清单")
        return path.read_text().splitlines()

    files = manifest("core-files.txt")
    if version == BASE:
        # 旧 Core 的实现仍在旧路径。旧桥按其实际导入单列，不进入本版 Core。
        files = [f for f in files if not f.startswith("core/")
                 and f not in {"contracts/tool_response.py", "infra/schema_types.py"}]
    if service == "core-mcp":
        bridge = "core-mcp-80883e3.txt" if version == BASE else "core-mcp-files.txt"
        files.extend(manifest(bridge))
    # 仅按两类既有号段表扩展，禁止递归复制整个时段目录或运行时经验。
    schedules = sorted((src / "time_schedule/schedule_json").glob("Time_schedule_*.json"))
    if not schedules or not all(re.fullmatch(r"Time_schedule_(?:weekend_)?\d+\.json", p.name) for p in schedules):
        raise ValueError("缺少分时表或存在未登记名称")
    files.extend(p.relative_to(src).as_posix() for p in schedules)
    if any(not f.endswith((".py", ".json", ".html", ".md"))
           or f.startswith(("test/", "model/", "qwen/", "lib/experience_pool/", "infra/model/"))
           or ((service == "core" or version != BASE) and f.startswith(("agent/", "agents/", "models/")))
           or (service == "core" and f.startswith("core/mcp/")) for f in files):
        raise ValueError("Core 源码清单包含越界资源")
    return files


_CHECK = """
import importlib.util, sys
from pathlib import Path
root = Path.cwd()
assert sys.prefix != sys.base_prefix and Path(sys.prefix) == root / ".venv"
sys.path.insert(0, str(root))
service = sys.argv[1]
files = set(sys.argv[2:])
packages = {Path(f.split('/')[0]).stem for f in files}
for name in ('langchain', 'langgraph', 'torch', 'vllm', 'transformers', 'langfuse'):
    assert importlib.util.find_spec(name) is None, name
if service == 'model':
    import model.service
    assert not {"core", "runtime", "Lambdas", "datahub", "agent", "agents", "models", "mcp"} & sys.modules.keys()
else:
    import runtime.plan_core, runtime.application, runtime.replay
    from app.config_store import validate
    validate(root)
    if service == 'core-mcp':
        import mcp, core.mcp.plans
        if "core/mcp/bridge.py" in files:
            import core.mcp.bridge, core.mcp.plan_server
        else:
            import agents.plan_bridge, agents.mcp_server
    else:
        assert importlib.util.find_spec("mcp") is None
    if "agents/plan_bridge.py" not in files:
        assert not {"agent", "agents", "models", "runtime.ops_session"} & sys.modules.keys()
for name, module in tuple(sys.modules.items()):
    if name.partition('.')[0] in packages and getattr(module, '__file__', None):
        path = Path(module.__file__).resolve()
        if not path.is_relative_to(root) or path.relative_to(root).as_posix() not in files:
            raise ImportError("加载了清单外的模块 " + name)
"""


def _verify(dst, receipt, service):
    files = receipt["files"]
    if service == "model" and set(files) != set(MODEL_FILES):
        raise ValueError("模型契约清单不符")
    if receipt["sha"] != dst.name or install_agent._fingerprints(dst, files, entry=ENTRY[service]) != files:
        raise ValueError("安装版本或文件指纹不符")
    install_agent._inventory(dst, files, f".{service}-install.json")
    python = dst / ".venv/bin/python"
    with TemporaryDirectory() as tmp:
        env = dict(PATH=os.defpath, HOME=tmp, AITC_RUN_MODE="replay", AITC_DATA_ROOT=tmp,
                   AITC_LLM_ENABLED="0", AITC_ENABLE_CONFIG_SYNC="0", AITC_EXPERIENCE_POOL_ENABLED="0",
                   OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1")
        def run(*args):
            subprocess.run([python, "-I", "-B", *args], cwd=dst, env=env, check=True, timeout=60)
        run("-m", "pip", "--isolated", "check")
        run("-c", _CHECK, service, *files)
        if service == "model":
            run("-c", "import sys,runpy;sys.path.insert(0,'.');runpy.run_module('model.service',run_name='__main__')", "check")


def install(service, root, src, version, wheels=None):
    src = Path(src).resolve()
    if service == "agent":
        _source(src, version)
        return install_agent.install(root, src, version, wheels)
    files = _files(service, src, version)
    deps = {"core": _DEPS, "core-mcp": (*_DEPS, "requirements/core-mcp.txt"), "model": ()}[service]
    return install_agent._prepare(
        root, src, version, wheels, files, entry=ENTRY[service], dependencies=deps,
        receipt_file=f".{service}-install.json", verify=lambda dst, info: _verify(dst, info, service),
    )


def activate(service, root, version):
    if service == "agent":
        return install_agent.activate(root, version)
    dst = install_agent._destination(root, version)
    _verify(dst, install_agent._receipt(dst, f".{service}-install.json"), service)
    install_agent._select(dst)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("service", choices=ENTRY)
    parser.add_argument("root", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--install", metavar="SHA")
    mode.add_argument("--activate", metavar="SHA")
    parser.add_argument("--wheels", type=Path)
    parser.add_argument("--source", type=Path)
    args = parser.parse_args()
    if bool(args.wheels) != bool(args.install and args.service != "model") or (args.activate and args.source):
        parser.error("仅安装 Core 或 Agent 时需要 --wheels，回切无需源码和轮子")
    os.umask(0o077)
    if args.install:
        src = args.source or Path(__file__).resolve().parents[1]
        dst = install(args.service, args.root, src, args.install, args.wheels)
        install_agent._select(dst)
    else:
        activate(args.service, args.root, args.activate)
    print(args.service, "current", args.install or args.activate)


if __name__ == "__main__":
    main()
