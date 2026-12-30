"""发布布局与检查。路径一律由调用方传入，独立于仓库、运行环境和版本账本。"""

from __future__ import annotations

import importlib.machinery
from pathlib import Path
import re


class ReleaseError(RuntimeError):
    """可直接展示给使用者的失败原因。"""


# ---- 需要编译加密的包（递归全部 .py，__init__.py 保持源码）----
PROTECT_DIRS = [
    "core",
    "lib",
    "time_schedule",
    "app",
    "contracts",
    "control",
    "datahub",
    "models",
    "agent",
    "agents",
    "safety",
    "runtime",
    "infra",
    "qwen",
    "model",
    "legacy",
    "offline_tools/offline_trainer",
]

# ---- 顶层业务模块也要编译；Server_AITC.py 是启动入口，必须保持可执行源码 ----
PROTECT_ROOT_MODULES = ["Flow_predict.py", "Queue_predict.py", "Lambdas.py", "phase_check.py"]

# ---- 需要 python -m 启动的模块 ----
# 编译成 .so 后没有 code object，`python -m runtime.replay` 会失败。
# 做法：实现编译到私有名（runtime._replay），再生成一层极薄的 .py 包装保留 -m 入口。
ENTRY_WRAPPERS = {
    "runtime/plan_core.py": ("runtime.plan_core", "runtime._plan_core"),
    "agents/plan_cli.py": ("agents.plan_cli", "agents._plan_cli"),
    "runtime/replay.py": ("runtime.replay", "runtime._replay"),
    "runtime/capture.py": ("runtime.capture", "runtime._capture"),
    "runtime/safety_audit.py": ("runtime.safety_audit", "runtime._safety_audit"),
    "agents/mcp_server.py": ("agents.mcp_server", "agents._mcp_server"),
}

WRAPPER_TEMPLATE = '''"""入口包装：实现已编译为 {impl}。

保留 `python -m {public}` 和直接执行本文件两种启动方式，业务逻辑全在 {impl} 里。
"""

import sys
from pathlib import Path

_ENTRY = Path(__file__).resolve()
_ROOT = _ENTRY.parents[{depth}]
# 直接执行脚本时去掉入口子目录，避免 agents/tools.so 遮蔽项目的 tools 包。
if __name__ == "__main__" and sys.path and sys.path[0] == str(_ENTRY.parent):
    sys.path.pop(0)
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from {impl} import *  # noqa: E402,F401,F403
from {impl} import main  # noqa: E402,F401


if __name__ == "__main__":
    main()
'''

# ---- 删掉的目录（任意层级按名字匹配）----
PRUNE_DIR_NAMES = {
    "__pycache__", ".git", ".github", ".idea", ".vscode", ".codex",
    ".venv", "venv", "build", "dist", "logs_data", "tests",
}
# ---- 只在顶层删掉的目录 ----
PRUNE_ROOT_DIRS = {"docs", "todo-done", "test", "logs_data", "requirements"}

# ---- 删掉的文件（按文件名/后缀匹配）----
PRUNE_FILE_NAMES = {
    ".gitignore", ".gitattributes", ".python-version",
    "requirements.txt", "setup_lib.py", "AGENTS.md", "README.md",
    "server.log", "phase5_probe.py",  # 仅隔离验收使用，依赖已裁掉的测试夹具
}
PRUNE_FILE_SUFFIXES = (".pyc", ".pyo", ".log", ".tmp", ".bak", ".egg-info")

# 这些目录里的 .md 保留（tools/、legacy/ 是用户要求保留的目录）
KEEP_MD_UNDER = {"tools", "legacy"}
# 只保留总控运行时读取的两份资源，普通开发文档继续裁剪。
RUNTIME_MARKDOWN = {
    "agent/ops_prompts.md",
    "agent/skills/aitc-timing-evidence/SKILL.md",
}

# 冒烟测试：这些模块必须能导入
CRITICAL_IMPORTS = [
    "core.mcp.plans",
    "core.mcp.plan_server",
    "core.mcp.bridge",
    "core.queries.plans",
    "core.queries.diagnostics",
    "core.queries.store",
    "agents.tools",
    "contracts.evidence_time",
    "infra.evidence_trace",
    "core.queries.observations",
    "core.queries.round_diagnosis",
    "core.queries.learning",
    "datahub.learning_evidence",
    "core.queries.round_replay",
    "core.queries.green_wave_evidence",
    "agent.ops_backend",
    "agent.ops_mcp",
    "agent.plan_service",
    "agent.plan_backend",
    "agent.plan_cli",
    "agent.ops_agent",
    "agent.ops_runtime",
    "agent.ops_plan",
    "agent.ops_answer",
    "agent.ops_routing",
    "agent.ops_prompts",
    "agent.ops_specialists",
    "agent.ops_coordination_review",
    "agent.ops_legacy",
    "agent.harness",
    "agent.registry",
    "agent.ops_memory",
    "agent.local_session",
    "runtime.local_queries",
    "agent.ops_metrics",
    "agent.ops_reports",
    "agent.ops_monitor",
    "agent.ops_conversation",
    "agent.endpoint_breaker",
    "agent.ops_trace",
    "agent.ops_projection",
    "agent.models.errors",
    "agent.models.gateway",
    "agent.models.openai_compatible",
    "agent.models.providers",
    "agent.models.schemas",
    "agent.models.answer_json",
    "agent.models.usage",
    "agent.models.usage_log",
    "agent.ops_time",
    "Server_AITC",
    "runtime",
    "runtime.application",
    "runtime.decision_pipeline",
    "core.runtime.input_diagnostics",
    "runtime.input_diagnostics",
    "runtime.tcp_server",
    "runtime.http_server",
    "runtime.plan_core",
    "agents.plan_cli",
    "runtime.replay",
    "runtime.capture",
    "runtime.safety_audit",
    "agents.mcp_server",
    "app",
    "app.config",
    "core.signal_timing",
    "app.core.tools.signal_timing",
    "contracts.observation",
    "contracts.read_scope",
    "contracts.tool_response",
    "infra.tool_registry",
    "infra.schema_types",
    "control",
    "control.policies",
    "control.schemas",
    "safety",
    "safety.service",
    "datahub",
    "datahub.traffic_schemas",
    "core.datahub.validation",
    "core.datahub.prediction_windows",
    "datahub.prediction_windows",
    "datahub.validation",
    "models",
    "agent",
    "agents",
    "agents.qwen_agent",
    "agents.control_agent",
    "lib",
    "lib.AITC_tool",
    "lib.cha",
    "lib.cycle_experience_timing",
    "lib.cha1",
    "lib.movement_experience_timing",
    "lib.lvbotest",
    "lib.green_wave_coordination",
    "lib.Global_intersection_coordinate",
    "time_schedule",
    "Flow_predict",
    "Queue_predict",
    "Lambdas",
    "phase_check",
    "offline_tools.offline_trainer",
    "offline_tools.offline_trainer.cli",
]

DELIVERY_SCRIPTS = (
    "deploy.sh", "backfill.sh", "export_experience.sh", "start.sh",
    "update_env.sh", "backfill_experience.py", "experience_review.py", "config_upgrade.py", "deployment_guard.py",
    "export_daily.sh", "daily_export.py", "daily_sources.py", "daily_logs.py",
)



def check_runtime_resources(root: Path) -> None:
    for resource in sorted(RUNTIME_MARKDOWN):
        path = root / resource
        if not path.is_file() or path.resolve() != path or not path.stat().st_size:
            raise ReleaseError(f"发布包缺少 {resource}，请核对总控提示词是否已归档")
        if any(other != path for other in root.rglob(resource.partition("/")[2])):
            raise ReleaseError(f"发布包存在重复资源 {resource}")


def sanitize_module_name(path: Path, root: Path) -> tuple[str, bool]:
    """py 相对路径 → 模块名；非法标识符做字符净化（如 a.b 形式）。"""
    rel = path.relative_to(root)
    dirs = [p for p in rel.parts[:-1]]
    stem = rel.stem
    renamed = False
    if not stem.isidentifier():
        stem = re.sub(r"\W", "_", stem)
        if not stem or stem[0].isdigit():
            stem = "_" + stem
        renamed = True
    return ".".join(dirs + [stem]), renamed


def collect_modules(root: Path) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    modules, renamed = [], []
    for pkg in PROTECT_DIRS:
        base = root / pkg
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            if path.name == "__init__.py":
                continue
            name, was_renamed = sanitize_module_name(path, root)
            rel = str(path.relative_to(root))
            if rel in ENTRY_WRAPPERS:
                name = ENTRY_WRAPPERS[rel][1]
                was_renamed = False
            modules.append((name, rel))
            if was_renamed:
                renamed.append((rel, name))
    for name in PROTECT_ROOT_MODULES:
        path = root / name
        if path.is_file():
            modules.append((path.stem, name))
    return modules, renamed


def _check_compile_plan(root: Path, modules: list[tuple[str, str]]) -> None:
    # 不允许先丢失入口再由生成器补出一个无法执行的空壳。
    if not (root / "Server_AITC.py").is_file():
        raise ReleaseError("缺少启动入口 Server_AITC.py")
    names = {name for name, _ in modules}
    if len(names) != len(modules):
        raise ReleaseError("编译模块名重复，请检查改名或入口实现冲突")
    sources = {rel: name for name, rel in modules}
    for rel in PROTECT_ROOT_MODULES:
        if sources.get(rel) != Path(rel).stem:
            raise ReleaseError(f"缺少根模块 {rel}")
    for rel, (public, impl) in ENTRY_WRAPPERS.items():
        expected = ".".join(Path(rel).with_suffix("").parts)
        prefix, _, leaf = expected.rpartition(".")
        if (public != expected or impl != f"{prefix}._{leaf}"
                or public in names or sources.get(rel) != impl):
            raise ReleaseError(f"入口缺失或模块名错误 {rel}")


def _check_extensions(root: Path, modules: list[tuple[str, str]]) -> None:
    # 总数相同不能证明各模块都在正确位置，按当前解释器可以解析的真实后缀逐个核对。
    def extensions(name):
        path = root.joinpath(*name.split("."))
        paths = (path.with_name(path.name + ext) for ext in importlib.machinery.EXTENSION_SUFFIXES)
        return [item for item in paths if item.is_file()]

    for name, _ in modules:
        matches = extensions(name)
        if len(matches) != 1 or matches[0].resolve() != matches[0]:
            raise ReleaseError(f"编译产物缺失或重复 {name}")
    for name in ["Server_AITC", *(public for public, _ in ENTRY_WRAPPERS.values())]:
        if extensions(name):
            raise ReleaseError(f"编译产物遮蔽源码入口 {name}")
