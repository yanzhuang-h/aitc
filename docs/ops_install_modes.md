# 单口只读试点的安装与回退

以下命令仅供隔离验证。使用 Linux、CPython 3.11、同一提交的全新源码、无 `.env` 的独立目录和私有回环网络。不得在运行中的版本目录、共享数据根或生产网络上执行。命令从仓库根目录运行。

| 模式 | 安装清单 | 能力与边界 |
| --- | --- | --- |
| Core | `requirements/core.txt` | 保留 TCP、HTTP、计算、协调、校验、发送与回放。无 MCP、LangChain、LangGraph、Langfuse 或 vLLM。 |
| Core 加只读适配器 | `requirements/core-mcp.txt` | 复用 Core 进程内的结果仓。MCP SDK 在 Linux 上一并安装其 ASGI、回环 HTTP 依赖。无 LangChain 和模型服务。 |
| 独立 Agent | `requirements/agent.txt` | 独立进程、会话 SQLite 和受限 MCP 客户端。复用报文定义，不启用调度器，不挂载 Core 配置、日志或经验。 |
| 原整包 | `requirements.txt` | 保留原入口、整包依赖和离线升级方式。无需启动另两个服务。 |

## 安装

```bash
umask 077
lab=$(mktemp -d)
for mode in core core-mcp full; do
  req="requirements/$mode.txt"
  if [ "$mode" = full ]; then req=requirements.txt; fi
  python3.11 -m venv "$lab/$mode" || break
  "$lab/$mode/bin/python" -m pip install -r "$req" || break
  "$lab/$mode/bin/python" -m pip check || break
done
```

有配套轮子时，在 `pip install` 后加 `--no-index --find-links "$WHEELS" --only-binary=:all:`。三份源码清单通过 `-c` 复用整包版本约束。正式交付仍走原 `requirements.txt` 和部署脚本，裁剪时排除源码清单。新入口按现有 `python -m` 包装方式登记，编译清单测试不等于正式出包验证。

### 独立 Agent 的源码范围

旧入口 `agents.plan_cli` 经 `plan_bridge`、`plan_service` 和 Harness 导入 `observation_queries` 和 `round_diagnosis` 以复用参数和答复。这也加载本地归档与结果仓。`datahub/__init__.py` 会加载 `datahub.config`，接着加载 `phase_check`、`Lambdas` 和路口安全基准。因此旧演练复制了大批业务文件。

新安装逐项读取 [源码清单](../requirements/agent-files.txt)。在非特权、只有回环网卡的临时环境，从干净 Git 导出目录执行。先在外部核对导出版本的 40 位 `sha`，准备匹配的本机离线轮子目录 `wheels`。下面只操作独立临时根，模拟 `/srv/aitc-agent/`。

```bash
umask 077
root="${lab:?}/srv/aitc-agent"
agent_install=(python3.11 -I requirements/install_agent.py "$root")
"${agent_install[@]}" --install "$sha" --wheels "$wheels"
```

安装器在 `versions/$sha/` 建立专属 `.venv`，校验源码指纹、依赖和入口后原子切换 `current`，不启动进程。环境安装失败保留原链接。重复安装同版时复核原目录，文件或依赖清单冲突会拒绝替换。断电等留下未完成目录时请保留原件，换干净临时根重试。版本凭据由宿主注入，安装器只建立私有目录，不读写宿主的 `private/$sha.json`、`sessions/$sha.db` 或 `logs/$sha.log`。

| 保留文件 | 用途 |
|---|---|
| `agents/` | 原 `agents.plan_cli`、桥客户端、授权契约和兼容导入。`plan_bridge.py` 在 Core 创建服务端时才需要 MCP Server。 |
| `agent/` | 清单所列的 Harness、规划、确认、记忆、追踪、受限客户端、模型客户端和两份 Markdown 资源。 |
| `app/`、`lib/`、`models/` | 按清单保留注册表、通用类型、重复键校验和模型兼容入口。不给处理器注入配时或协调实现。 |
| `contracts/` | 共用报文与六项工具的参数契约。新清单无需复制 DataHub。旧版本仍按原收据加载。 |

每个版本按自己的文件清单和安装收据逐项核验。不要从新目录向旧版本追加文件，或按目录整包复制。单口仓库读取和授权适配分别留在 Core 的 `core/queries/` 与 `core/mcp/`。

Core 和整包保留完整 DataHub 初始化及原来的安全校验。旧接口仍从 `agents.observation_queries` 导入。本地注册工具时才加载取证实现。独立试点只允许授权单口的 `query_latest_plan`，缺少 Core 返回不可用，不能改读本机文件。工作日计算不属于独立 Agent。MCP 仍可能间接安装 `pydantic-settings`。

## 隔离启动与检查

使用相同源码同时只启动一种 Core。下面沿用仓库基准配置和独立数据根，关闭外部同步、模型、预测和日更。设置 `AITC_CONFIG_ROOT` 时只允许指向另备的有效测试配置副本。不要复用现场配置或写入共享目录。

```bash
core_env=(
  AITC_RUN_MODE=replay AITC_DATA_ROOT="$lab/data"
  AITC_TCP_HOST=127.0.0.1 AITC_TCP_PORT=65432
  AITC_HTTP_HOST=127.0.0.1 AITC_HTTP_PORT=8088
  AITC_ENABLE_CONFIG_SYNC=0 AITC_ENABLE_PREDICTION_SCHEDULER=0
  AITC_EXPERIENCE_POOL_ENABLED=0 AITC_LLM_ENABLED=0
)
env "${core_env[@]}" "$lab/core/bin/python" -m runtime.plan_core &
core_pid=$!
# 就绪后检查，不代表模型或 MCP 就绪
kill -0 "$core_pid" && curl --noproxy '*' -fsS http://127.0.0.1:8088/health
kill -TERM "$core_pid" && wait "$core_pid"
```

适配器只在显式指定端口时尝试启动。宿主以环境变量分别注入两个独立凭据，`AITC_CORE_READ_KEY` 仅供桥两端，`AITC_AGENT_SESSION_KEY` 仅供 Agent 和受信客户端。试验用一次性值可分别调用 `secrets.token_hex(32)` 生成，不打印、不进参数或文件。命令示例中的 `read_key`、`session_key` 是未导出的临时 Bash 变量，禁用 shell 命令跟踪。

```bash
read_key=$(python3.11 -c 'import secrets;print(secrets.token_hex(32))')
session_key=$(python3.11 -c 'import secrets;print(secrets.token_hex(32))')
AITC_CORE_READ_KEY="$read_key" env "${core_env[@]}" "$lab/core-mcp/bin/python" \
  -m runtime.plan_core --port 18095 --road 1700452 --name 演示路口 &
core_pid=$!
start_readonly_agent() {
  v=$(readlink -e "$root/current") || return
  tag=$(basename "$v")
  (cd "$v" && AITC_CORE_READ_KEY="$read_key" AITC_AGENT_SESSION_KEY="$session_key" \
    exec .venv/bin/python -B -s -E -m agents.plan_cli --core-port 18095 --port 18096 \
    --memory "$root/sessions/$tag.db") >>"$root/logs/$tag.log" 2>&1 &
  agent_pid=$!
}
start_readonly_agent
# 两个进程就绪后
kill -0 "$core_pid" && kill -0 "$agent_pid"
curl --noproxy '*' -fsS http://127.0.0.1:8088/health
curl --noproxy '*' -fsS http://127.0.0.1:18096/health
printf 'Authorization: Bearer %s\n' "$session_key" | curl --noproxy '*' -fsS \
  -H @- -H 'Content-Type: application/json' -d '{"intent":"query_latest_plan","cross_id":"1700452"}' \
  http://127.0.0.1:18096/api/agent/query
```

`/health` 仅说明对应 HTTP 服务可用。授权查询才能确认桥可用。无数据可返回 `no_match`，`published` 仅表示已入仓。默认不请求模型。适配器失败不关闭 Core，Agent 不可用时不能据此推断没有业务记录。模型严格就绪检查单独看 `test.test_application.ApplicationTest.test_required_model_fails_its_own_check_without_blocking_core`。

## 原交付入口可选单口接入

原单 ZIP、部署预检、配置交接、启动和日包命令不变。仅试点维护窗口由宿主给 **原 Core 进程** 提供下列环境。正常版本不设开关。切勿在同一数据根另起运行中的 Core。回环端口不能与 TCP、HTTP、Agent 或推理共用。

```bash
AITC_PLAN_BRIDGE_ENABLED=1 AITC_PLAN_BRIDGE_PORT=18095 AITC_PLAN_BRIDGE_ROAD=1700452 \
  AITC_CORE_READ_KEY="$read_key" bash tools/start.sh
```

可选 `AITC_PLAN_BRIDGE_NAME` 是该口的可信展示名。仅精确的 `1` 启用桥，其他值沿用原启动。授权固定为单口当前结果仓。独立源码入口沿用上文 `--port`、`--road`。桥故障只记不可用，不抢占业务监听。检查 Core 健康后，用本人授权做一次直查。空仓与服务不可用分别处理。确认前后换批以实际读取时刻为准。

独立 Agent 用自己的版本、虚拟环境、配置、SQLite 和日志。仅从干净 Git 导出的独立清单安装，不挂载业务配置、经验或日志。受信后端维护登录。模型密钥只注入 Agent，三类凭据必须分别生成。仅显式 `--qwen` 时读取 `AITC_MODEL_BASE_URL`（默认 `http://127.0.0.1:18093/v1`，仅同格式回环地址）、`AITC_MODEL_NAME`（默认 `Qwen3-8B`）、`AITC_LLM_TIMEOUT_SECONDS`（默认 20 秒，单次仍受 8 秒和整轮余量限制）。禁止代理、重定向、重试和备用，不接受压缩回复，单次上限 64 KiB。未配置推理可直查。

在非特权私有回环、临时数据根、全依赖环境及干净 Git 导出中，`sha`、`old_sha` 为已核对的提交，`base` 为旧代码导出，`wheels` 为隔离离线依赖目录。以下模拟启动预检和两套独立安装，使用临时标记复用 Core 解释器，不编译发布包。Agent 每版单建虚拟环境并检查依赖。仅上版没有清单时按旧版方式复制。对比输出的 `source_files` 和 `source_bytes`，它们不含虚拟环境。

```bash
python -B -m test.fixtures.pilot_install delivery "$sha"
python -B -m test.fixtures.pilot_install agent "$sha" "$base" "$old_sha" "$wheels"
python -B -m test.test_plan_cli_model
python -B -m test.test_plan_bridge LivePlanTests.test_only_the_confirming_login_reads_the_batch_current_at_confirmation
```

## 停用与回退

在受信后端撤销试点登录并停止新请求。宿主持有桥时可用 `PlanBridge.revoke` 撤销指定授权。CLI 不开放网络管理接口，修改环境变量不能即时撤权。只停本次启动的 Agent，并对 Core 另核实下一批收数、入仓、许可与隔离端收帧。

```bash
test "$(readlink -e "/proc/$agent_pid/cwd")" = "$v" && kill -TERM "$agent_pid" && wait "$agent_pid"
curl --noproxy '*' -fsS http://127.0.0.1:8088/health
```

回退只选择已有完整安装记录的版本。使用原来的 shell，在关闭旧进程、重新获得独立授权后执行。复用对应版本的私有会话库，重启前的确认无效，需重新提问。随后重做健康与授权直查。早期手工复制的目录无安装记录，仅在演练夹具中用对应版本干净导出重建，不能仅改目录名切换。

```bash
"${agent_install[@]}" --activate "$old_sha" && start_readonly_agent
```

`tools/release.py` 保留 `agents.plan_cli` 的入口包装及两份运行时 Markdown，动态导入与资源路径见 [交付清单](../deployment/release_layout.py)。独立安装器和清单随 `requirements/` 裁剪，原整包仍使用 `requirements.txt`。`test/test_release_workflow.py` 只核验清单，未验证正式编译包。

以下仅适用于单独批准的隔离 Core 退出试验。

```bash
kill -TERM "$core_pid" && wait "$core_pid"
unset read_key session_key
env "${core_env[@]}" "$lab/full/bin/python" Server_AITC.py &
core_pid=$!
# 就绪后
kill -0 "$core_pid" && curl --noproxy '*' -fsS http://127.0.0.1:8088/health
kill -TERM "$core_pid" && wait "$core_pid"
```

## 自动验证

以下使用合成输入、隔离目录和回环收发。无需连接生产、模型或共享服务。控制探针不会启动只读桥，两端实际交互由跨进程测试覆盖。源码单测在已创建的虚拟环境执行。独立 Agent 安装验收另按上面的 `current/.venv` 和实际版本收据核验，仅在整包环境通过单测不能证明裁剪安装成功。

```bash
"$lab/core/bin/python" -m unittest test.test_core_startup_boundary test.test_replay_day
"$lab/core/bin/python" -m tools.phase5_probe
"$lab/core-mcp/bin/python" -m unittest test.test_mcp_server
"$lab/full/bin/python" -m unittest test.test_plan_service test.test_ops_mcp
"$lab/full/bin/python" -m unittest test.test_plan_bridge test.test_application test.test_release_workflow
```

## 登录隔离和撤权验证

当前独立 CLI 每次启动绑定一个登录及一套 Core 访问凭据。测试宿主可向 PlanService 传入多个登录，各自绑定后端。每个后端只允许当前获授权的一个路口和 query_latest_plan。Core 的 PlanBridge.grant 每次生成新授权版本，即使路口相同，旧确认也会失效。

在测试机私有回环运行 `python -B -m unittest test.test_plan_subjects test.test_plan_service`。使用两套合成登录、两个路口、实际 HTTP/MCP、SQLite 和内存结果仓。测试在读出后、交付前分别撤销登录及 Core 授权，检查不交付旧证据。登录撤销调用宿主 PlanService.revoke，不会自动轮换 Core 凭据。Core 轮换需撤销旧授权、另发独立密钥并重新绑定。修改环境变量不能撤回已在进程内生效的凭据。真实登录来源和跨机传输尚待双方确定。
