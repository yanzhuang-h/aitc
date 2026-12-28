"""非特权私有回环，验证独立安装和回切。仅操作新建临时目录，无持久化服务。"""
import argparse
import json
import os
from pathlib import Path
import secrets
import selectors
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory


def _run(cmd, cwd, env, fails=False):
    result = subprocess.run(cmd, cwd=cwd, env=env, check=False, capture_output=True, timeout=240)
    if fails:
        assert result.returncode > 0, "无效安装或切换没有被拒绝"
    elif result.returncode:
        # 安装检查只记录异常类别和缺失模块名。不要输出服务日志、配置或凭据。
        import re
        failures = re.findall(rb"^([a-zA-Z.]+Error):", result.stderr, re.M)
        missing = re.findall(rb"ModuleNotFoundError: No module named '([a-zA-Z_.0-9]+)'", result.stderr)
        raise RuntimeError((result.returncode, failures[-3:], missing[-1:]))
    return result


def _check_model(dst, env):
    python = dst / ".venv/bin/python"
    stub = dst / "test/fixtures/openai_stub.py"
    env = dict(env, AITC_MODEL_API_KEY=secrets.token_hex(32))
    proc = subprocess.Popen([python, "-I", "-B", stub, "--port", "0"], cwd=dst, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        with selectors.DefaultSelector() as ready:
            ready.register(proc.stdout, selectors.EVENT_READ)
            assert ready.select(12), "替身就绪超时"
            port = json.loads(proc.stdout.readline())["port"]
        assert type(port) is int and 0 < port <= 65535
        result = _run([python, "-B", "-s", "-E", "-m", "model.service", "probe", "--port", str(port)], dst, env)
        evidence = json.loads(result.stdout)
        assert evidence["status"] == "ok" and evidence["models_http"] == evidence["completions_http"] == 200
        print(json.dumps(dict(mode="model-stub", sha=dst.name, pid=proc.pid, status="pass")), flush=True)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(5)
        proc.stdout.close()


def _check_core(dst, env, bridge):
    # 验收宿主使用原测试客户端，独立 Core 子进程只从自身虚拟环境和安装目录加载。
    from test.fixtures.pilot_install import GENERATED, ROAD, PlanBackend, health, wait_for

    launch = ("import sys,runpy;sys.path.insert(0,sys.argv.pop(1));"
              "runpy.run_module('runtime.plan_core',run_name='__main__')")
    cmd = [dst / ".venv/bin/python", "-I", "-B", "-c", launch, dst]
    with TemporaryDirectory() as state:
        env = dict(env, HOME=state, AITC_DATA_ROOT=state, AITC_RUN_MODE="replay", AITC_LLM_ENABLED="0",
                   AITC_ENABLE_CONFIG_SYNC="0", AITC_ENABLE_PREDICTION_SCHEDULER="0",
                   AITC_EXPERIENCE_POOL_ENABLED="0", OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1",
                   AITC_HTTP_HOST="127.0.0.1", AITC_TCP_HOST="127.0.0.1",
                   AITC_HTTP_PORT="18098", AITC_TCP_PORT="18099")
        if bridge:
            env["AITC_CORE_READ_KEY"] = secrets.token_hex(32)
            cmd.extend(("--port", "18095", "--road", ROAD))
        proc = subprocess.Popen(cmd, cwd=state, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            def ready():
                if proc.poll() is not None:
                    raise RuntimeError("独立 Core 未就绪")
                return health(18098)

            wait_for(ready, 40)
            status = "disabled"
            if bridge:
                client = PlanBackend(port=18095, token=env["AITC_CORE_READ_KEY"])
                wait_for(client.scope)
                scope = client.scope()
                assert scope.tools == {GENERATED} and list(scope.roads) == [ROAD] and not scope.all_roads
                status = client.invoke_scoped(GENERATED, {"cross_id": ROAD}, expected_scope=scope.ref)["data"]["status"]
                assert status in {"no_match", "published"}
            else:
                with socket.socket() as check:
                    check.bind(("127.0.0.1", 18095))
            assert ready()
            print(json.dumps(dict(sha=dst.name, pid=proc.pid, health=200, bridge=status)), flush=True)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    assert proc.wait(65) == 0
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(5)
                    raise


def exercise(service, lab, new, sha, old, base, wheels):
    root = lab / "srv" / {"agent": "aitc-agent", "model": "aitc-llm"}.get(service, "aitc-" + service)
    current = root / "current"
    env = dict(PATH=os.defpath, HOME=str(lab), TZ="Asia/Shanghai")
    command = [sys.executable, "-B", "-I", new / "requirements/install_service.py", service, root]

    def prepare(source, version, *, empty=False, fails=False):
        args = ["--install", version, "--source", source]
        if service != "model":
            args.extend(("--wheels", lab / "empty" if empty else wheels))
        _run([*command, *args], lab, env, fails)

    def select(version, *, fails=False):
        _run([*command, "--activate", version], lab, env, fails)

    before, after = (root / "versions" / v for v in (base, sha))
    prepare(old, base)
    assert current.resolve() == before and sha != base
    sentinel = root / "private" / "marker"
    sentinel.write_text("untouched")
    prepare(new, base, fails=True)
    assert current.resolve() == before
    if service != "model":
        prepare(new, sha, empty=True, fails=True)
        assert not after.exists() and current.resolve() == before
    prepare(new, sha)
    assert current.resolve() == after
    receipt = json.loads((after / f".{service}-install.json").read_bytes())
    assert receipt["sha"] == sha
    wrong = {"core": "core-mcp", "core-mcp": "core", "agent": "model", "model": "agent"}[service]
    _run([*command[:4], wrong, root, "--activate", base], lab, env, fails=True)
    assert current.resolve() == after
    prepare(new, sha)
    assert current.resolve() == after
    if service == "model":
        _check_model(after, env)
    elif service.startswith("core"):
        _check_core(after, env, service == "core-mcp")
    select(base)
    assert current.resolve() == before
    if service == "model":
        _check_model(before, env)
    elif service.startswith("core"):
        _check_core(before, env, service == "core-mcp")

    # 仅在新建的隔离副本临时移走资源、制造重复文件。失败仍指向旧版，恢复后可重试。
    sample = {"agent": "agent/ops_prompts.md", "model": "model/qwen8b.json"}.get(service, "lib/road_info.json")
    path = after / sample
    parked = lab / "parked"
    path.rename(parked)
    try:
        select(sha, fails=True)
        assert current.resolve() == before
        path.symlink_to(parked)
        try:
            select(sha, fails=True)
            assert current.resolve() == before
        finally:
            path.unlink()
    finally:
        parked.rename(path)
    duplicate = after / path.name
    with duplicate.open("xb") as extra:
        extra.write(path.read_bytes())
    try:
        select(sha, fails=True)
        assert current.resolve() == before
    finally:
        duplicate.unlink()
    select(sha)
    assert current.resolve() == after and sentinel.read_text() == "untouched"
    print(json.dumps(dict(service=service, baseline=base, candidate=sha, files=len(receipt["files"]),
                          missing_wheels="rejected" if service != "model" else "not_applicable",
                          mismatch="rejected", duplicate="rejected", missing="rejected", wrong_service="rejected",
                          linked="rejected", retry=True, rollback=True, private_unchanged=True)), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("service", choices=("core", "core-mcp", "agent", "model"))
    parser.add_argument("sha")
    parser.add_argument("previous", type=Path)
    parser.add_argument("base")
    parser.add_argument("--wheels", type=Path)
    args = parser.parse_args()
    if (not __debug__ or not os.getuid() or {name for _, name in socket.if_nameindex()} != {"lo"}
            or bool(args.wheels) != (args.service != "model")):
        parser.error("需要非特权私有回环，只有模型契约无需轮子")
    os.umask(0o077)
    with TemporaryDirectory() as tmp:
        lab = Path(tmp)
        (lab / "empty").mkdir()
        exercise(args.service, lab, Path.cwd(), args.sha, args.previous.resolve(), args.base,
                 args.wheels.resolve() if args.wheels else None)


if __name__ == "__main__":
    main()
