"""仅供 Linux 测试机干净源码导出与私有回环演练，不属于发布包或部署流程。

python -B -m test.fixtures.pilot_install delivery SHA
python -B -m test.fixtures.pilot_install agent SHA BASE_EXPORT OLD_SHA WHEELS
"""
from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
from secrets import token_hex
import shutil
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from agents.plan_bridge import PlanBackend
from test.test_plan_bridge import ASK, DIRECT, GENERATED, ROAD, live_core


def wait_for(check, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except OSError:
            pass
        time.sleep(0.1)
    raise TimeoutError("就绪或退出超时")


def health(port):
    with closing(HTTPConnection("127.0.0.1", port, timeout=2)) as conn:
        conn.request("GET", "/health")
        response = conn.getresponse()
        return response.status == 200 and bool(response.read())


def delivery(parent, sha, *, prepare=None, exercise=None):
    version, shared = parent / "AITC-V3.0.lab", parent / "shared"
    ignore = shutil.ignore_patterns("test", ".git", ".env*", ".venv", "__pycache__")
    shutil.copytree(Path.cwd(), version, ignore=ignore)
    (version / "release-info.json").write_text(json.dumps(dict(version=version.name, commit=sha)))
    (version / ".env").write_text("AITC_DATA_ROOT=../shared\n")
    # 复用已校验依赖，模拟安装标记，实际运行预检和原启动脚本。
    env_dir = version / ".venv"
    (env_dir / "bin").mkdir(parents=True)
    launcher = env_dir / "bin/python"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    launcher.chmod(0o700)
    (env_dir / ".aitc-release").write_text(str(version))
    port, key = 18095, token_hex(32)
    env = dict(PATH=os.defpath, HOME=str(parent), OPENBLAS_NUM_THREADS="1", TZ="Asia/Shanghai",
               AITC_DATA_ROOT=str(shared), AITC_CONFIG_ROOT=str(shared / "config"),
               AITC_RUN_MODE="replay", AITC_HTTP_HOST="127.0.0.1", AITC_TCP_HOST="127.0.0.1",
               AITC_HTTP_PORT="18098", AITC_TCP_PORT="18099", AITC_ENABLE_CONFIG_SYNC="0",
               AITC_EXPERIENCE_POOL_ENABLED="0", AITC_LLM_ENABLED="0", AITC_ENABLE_PREDICTION_SCHEDULER="0",
               AITC_PLAN_BRIDGE_PORT=str(port), AITC_PLAN_BRIDGE_ROAD=ROAD, AITC_CORE_READ_KEY=key)
    for mode in ("default", "enabled", "occupied"):
        if prepare:
            prepare(version, env, mode)
        if mode != "default":
            env["AITC_PLAN_BRIDGE_ENABLED"] = "1"
        with socket.socket() as other:
            if mode == "occupied":
                other.bind(("127.0.0.1", port))
                other.listen()
            for cmd in ([".venv/bin/python", "-I", "-B", "tools/experience_review.py", "preflight"],
                        ["bash", "tools/start.sh"]):
                subprocess.run(cmd, check=True, cwd=version, env=env, timeout=110, stdout=subprocess.DEVNULL)
            pid = json.loads((shared / ".aitc-upgrade/active.json").read_text())["pid"]
            cwd = Path("/proc") / str(pid) / "cwd"
            assert cwd.readlink() == version
            try:
                assert health(18098) and (shared / "export_daily.sh").is_file()
                state = "disabled"
                if mode == "enabled":
                    backend = PlanBackend(port=port, token=key)
                    wait_for(backend.scope)
                    scope = backend.scope()
                    assert list(scope.roads) == [ROAD] and scope.tools == {GENERATED}
                    state = backend.invoke_scoped(GENERATED, {"cross_id": ROAD},
                                                  expected_scope=scope.ref)["data"]["status"]
                    assert state in ("published", "no_match")
                elif mode == "default":
                    other.bind(("127.0.0.1", port))
                else:
                    state = "occupied"
                    wait_for(lambda: any("只读 MCP 不可用" in f.read_text() for f in shared.rglob("server.log")))
                assert health(18098)
                if exercise:
                    exercise(parent / mode, pid, key, mode)
                print(json.dumps(dict(delivery=mode, health=200, bridge=state, handover=True)), flush=True)
            finally:
                if cwd.exists() and cwd.readlink() == version:
                    os.kill(pid, signal.SIGTERM)
                    wait_for(lambda: not cwd.exists(), 65)


def _old_files(src):
    # 仅为回退演练复现没有独立清单的上一版。
    for package in ("agent", "agents", "app", "models", "datahub", "lib", "safety", "infra", "offline_tools", "time_schedule", "tools"):
        for path in (src / package).rglob("*.py"):
            yield path.relative_to(src).as_posix()
    yield from ("Lambdas.py", "phase_check.py", "intersection_result_config.json", "agents/ops_prompts.md",
                "agents/skills/aitc-timing-evidence/SKILL.md")


def install(root, src, sha, wheels, *, previous=False):
    from requirements import install_agent

    src = Path(src).resolve()
    legacy = previous and not (src / "requirements/agent-files.txt").exists()
    if legacy:
        # 只有旧版验收需要清单出现之前的文件范围。入口不提供宽松安装开关。
        dst = install_agent._prepare(root, src, sha, wheels, _old_files(src))
    else:
        dst = install_agent.install(root, src, sha, wheels)
    _inspect(root, dst, legacy)
    return dst


def _inspect(root, dst, legacy):
    files = json.loads((dst / ".agent-install.json").read_text())["files"]
    size = sum((dst / name).stat().st_size for name in files)
    print(json.dumps(dict(version=dst.name[:8], legacy=legacy, source_files=len(files), source_bytes=size)), flush=True)
    if not legacy:
        # 只从独立安装目录导入，禁止源码、用户 site 或同名第三方包兜底。
        probe = """
from pathlib import Path
import sys
import agents.plan_cli, agents.ops_agent, agents.ops_runtime, agents.ops_specialists

root = Path.cwd()
assert Path(sys.prefix) == root / ".venv" and sys.prefix != sys.base_prefix
if (root / "agent/models/answer_json.py").is_file():
    for name in ("agents.tools", "agents.qwen_agent", "app.core.traffic_handlers"):
        assert name not in sys.modules and not (root / (name.replace(".", "/") + ".py")).exists(), name
if (root / "contracts/tool_response.py").is_file():
    assert not (root / "app").exists() and "app" not in sys.modules
    assert {"infra.tool_registry", "contracts.tool_response"} <= sys.modules.keys()
if (root / "contracts/observation.py").is_file():
    assert "contracts.observation" in sys.modules
    assert "datahub" not in sys.modules and not (root / "datahub").exists()
else:
    import datahub
    assert list(datahub.__path__) == [str(root / "datahub")]
for name, module in tuple(sys.modules.items()):
    if name.partition(".")[0] in {"agent", "agents", "contracts", "datahub", "models", "app", "lib", "infra"} and getattr(module, "__file__", None):
        assert Path(module.__file__).resolve().is_relative_to(root / name.partition(".")[0]), name
for name in ("phase_check", "Lambdas", "datahub.config", "agents.observation_queries", "app.paths"):
    assert name not in sys.modules, name
for name in ("intersection_result_config.json", "phase_check.py", "Lambdas.py", "datahub/__init__.py", ".env"):
    assert not (root / name).exists(), name
"""
        subprocess.run([dst / ".venv/bin/python", "-B", "-s", "-E", "-c", probe],
                       cwd=dst, env=dict(PATH=os.defpath, HOME=str(root)), check=True, timeout=30)


def agent(root, sha, base, previous, wheels):
    def select(*args, fails=False):
        cmd = [sys.executable, "-B", "-I", "requirements/install_agent.py", root, *args]
        run = subprocess.run(cmd, env=dict(PATH=os.defpath, HOME=str(root)), timeout=180,
                             stderr=subprocess.PIPE if fails else None)
        if fails:
            # pip 各版本对空离线目录的错误文案不同。核对失败、旧链接和随后的同版本重试。
            assert run.returncode > 0
        else:
            run.check_returncode()

    current = root / "current"
    before = install(root, Path(base), previous, wheels, previous=True)
    select("--activate", previous)
    with TemporaryDirectory() as empty:
        select("--install", sha, "--wheels", empty, fails=True)
        assert current.resolve() == before and not (root / "versions" / sha).exists()
    select("--install", sha, "--wheels", wheels)
    after = root / "versions" / sha
    assert current.resolve() == after
    _inspect(root, after, False)
    secret = token_hex(32)
    with live_core(secret, 18095) as (core, port, _):
        for index, dst in enumerate((after, before)):
            if index:
                select("--activate", previous)
            assert current.resolve() == dst
            config = root / "private" / (dst.name + ".json")
            with config.open("x") as file:
                json.dump(dict(port=18096, bridge=port), file)
            ports = json.loads(config.read_text())
            token = token_hex(32)
            env = dict(HOME=str(root), PATH=os.defpath, AITC_AGENT_SESSION_KEY=token, AITC_CORE_READ_KEY=secret)
            memory = root / "sessions" / (dst.name + ".db")
            cmd = [current / ".venv/bin/python", "-B", "-s", "-E", "-m", "agents.plan_cli", "--core-port", str(ports["bridge"]),
                   "--port", str(ports["port"]), "--memory", memory]
            logfile = root / "logs" / (dst.name + ".log")
            with logfile.open("a") as log:
                process = subprocess.Popen(cmd, cwd=current, env=env, stdout=log, stderr=log)
                try:
                    def ready():
                        if process.poll() is not None:
                            raise RuntimeError("独立入口启动失败")
                        return health(ports["port"])
                    wait_for(ready)
                    row = core(2 * index)
                    start = core("counts")
                    for kind, status in (("first", 200), ("next", 200), ("dialog", 200), ("revoked", 503)):
                        if status == 503:
                            core("revoke")
                        with closing(HTTPConnection("127.0.0.1", ports["port"], timeout=10)) as conn:
                            conn.request("POST", "/api/agent/query", json.dumps(ASK if kind == "dialog" else DIRECT),
                                         {"Content-Type": "application/json", "Authorization": "Bearer " + token})
                            result = conn.getresponse()
                            assert result.status == status
                            answer = json.load(result)
                        trace, counts = answer["meta"]["trace"], core("counts")
                        assert trace["model_usage"]["calls"] == 0
                        if kind == "dialog":
                            # 直查不会打开会话库。无模型的自然语言补问才验证私有 SQLite。
                            assert answer["data"]["status"] == "clarify"
                        elif status == 200:
                            assert answer["data"]["batch_id"] == row["batch_id"]
                            assert answer["data"]["plan"]["greens"] == row["greens"]
                        else:
                            assert row["batch_id"] not in json.dumps(answer)
                        print(json.dumps(dict(version=dst.name[:8], kind=kind, status=status, host_ms=trace["host_ms"],
                                              scope_ms=[s["elapsed_ms"] for s in trace["steps"] if s.get("operation") == "scope"],
                                              cumulative_directories=counts["catalog"] - start["catalog"],
                                              reads=counts["reads"] - start["reads"])), flush=True)
                    assert counts["reads"] - start["reads"] == 2
                    assert memory.is_file() and not (memory.stat().st_mode & 0o077)
                finally:
                    if process.poll() is None:
                        process.terminate()
                        assert process.wait(8) == 0
            assert core(2 * index + 1)["batch_id"] != row["batch_id"]
            core("rotate")
            print(json.dumps(dict(version=dst.name[:8], stopped=True, next_core_cycle_received=True)))
            if index == 0:
                keep = {path: path.read_bytes() for path in (config, memory, logfile)}
                select("--install", sha, "--wheels", wheels)
                assert current.resolve() == after and all(path.read_bytes() == raw for path, raw in keep.items())
                print(json.dumps(dict(install_failed_kept_old=True, repeat_preserved_private=True)))


if __name__ == "__main__":
    import re
    if (not __debug__ or not os.getuid() or {name for _, name in socket.if_nameindex()} != {"lo"}
            or (Path.cwd() / ".env").exists() or (Path.cwd() / ".git").exists()
            or not re.fullmatch("[a-f0-9]{40}", sys.argv[2])):
        raise SystemExit("仅用于非特权私有回环与干净源码副本")
    os.umask(0o077)
    with TemporaryDirectory() as tmp:
        if sys.argv[1] == "delivery":
            delivery(Path(tmp) / "TLSserver", sys.argv[2])
        elif sys.argv[1] == "agent" and re.fullmatch("[a-f0-9]{40}", sys.argv[4]):
            agent(Path(tmp) / "srv/aitc-agent", *sys.argv[2:])
        else:
            raise SystemExit("无效试验参数")
