# 三服务隔离安装与回退

以下命令仅供隔离验证。使用 Linux、CPython 3.11、同一提交的全新源码、无 `.env` 的独立目录和私有回环网络。不得在运行中的版本目录、共享数据根或生产网络上执行。命令从仓库根目录运行。

| 模式 | 安装清单 | 能力与边界 |
| --- | --- | --- |
| Core | `requirements/core.txt` | 保留 TCP、HTTP、计算、协调、校验、发送与回放。无 MCP、LangChain、LangGraph、Langfuse 或 vLLM。 |
| Core 加只读适配器 | `requirements/core-mcp.txt` | 复用 Core 进程内的结果仓。MCP SDK 在 Linux 上一并安装其 ASGI、回环 HTTP 依赖。无 LangChain 和模型服务。 |
| 独立 Agent | `requirements/agent.txt` | 独立进程、会话 SQLite 和受限 MCP 客户端。复用报文定义，不启用调度器，不挂载 Core 配置、日志或经验。 |
| Model 描述与协议替身 | `model/service.py`、`model/qwen8b.json`、`test/fixtures/openai_stub.py` | 仅 Python 标准库、配置核验和私有回环。真实 vLLM、GPU 与权重单独管理 |
| 原整包 | `requirements.txt` | 保留原入口、整包依赖和离线升级方式。无需启动另两个服务。 |

## 独立进程如何连接

~~~mermaid
flowchart LR
    Host[同一提交的干净导出] --> IC[core 或 core-mcp]
    Host --> IA[agent]
    Host --> IM[model 描述与协议替身]
    IC --> C["独立 Core · runtime.plan_core"]
    IA --> A["独立 Agent · agents.plan_cli"]
    IM --> M["OpenAI 兼容回环替身"]
    User["合成登录 · /api/agent/query"] --> A
    A -. "显式启用规划" .-> M
    A -. "只读授权与查询" .-> Bridge["仅 core-mcp 可选的单口桥"]
    Bridge --> R["在用结果仓"]
    C --> R
    C --> Traffic["隔离周期与回环发送"]
~~~

每种模式按下方命令安装到独立的临时根。单次演练只运行一个 Core。保留同一进程内的结果仓，Agent 通过单口桥读取。模拟推理和查询不持有控制进程的业务目录。图中连接只用于隔离验证。

## 安装

本页示例使用 Bash，`wheels` 指向测试机已核准的离线 wheel 目录。下面只准备源码依赖对照环境。验证文件能否独立交付，另用下一节的安装器和新进程。

```bash
umask 077
lab=$(mktemp -d) || exit 1
for mode in core core-mcp full; do
  req="requirements/$mode.txt"
  if [ "$mode" = full ]; then req=requirements.txt; fi
  python3.11 -m venv "$lab/$mode" || exit 1
  "$lab/$mode/bin/python" -m pip --isolated install --no-index --find-links "${wheels:?}" --only-binary=:all: -r "$req" || exit 1
  "$lab/$mode/bin/python" -m pip --isolated check || exit 1
done
```

三份源码清单通过 `-c` 复用整包版本约束。正式交付仍走原 `requirements.txt` 和部署脚本，裁剪时排除源码清单。新入口按现有 `python -m` 包装方式登记，编译清单测试不等于正式出包验证。

## 独立安装与回切

在测试机私有网络命名空间内用非特权账号操作。按服务与夹具白名单从已推送且核对过完整 SHA 的提交生成干净 `git archive` 导出，保留 `tools/eval_ops_agent.py` 的 `export-subst` 版本标记，仅用于核对来源。排除候选留出材料及真实业务数据。不要直接复制工作树、凭据或运行数据。令 `sha` 为 40 位提交号，`wheels` 为本机配套离线轮子绝对路径。下例在导出根执行，所有安装均在独立临时目录中。

```bash
umask 077
service_lab=$(mktemp -d) || exit 1
install_service=(python3.11 -I -B requirements/install_service.py)
for mode in core core-mcp agent; do
  "${install_service[@]}" "$mode" "$service_lab/srv/aitc-$mode" --install "${sha:?}" --wheels "${wheels:?}" || exit 1
done
"${install_service[@]}" model "$service_lab/srv/aitc-llm" --install "$sha" || exit 1
(cd "$service_lab/srv/aitc-llm/current" && .venv/bin/python -s -E -B -m model.service check) || exit 1
```

`core-files.txt` 加载 Core 业务文件和版本基准，安装器另收两组编号时段表。带桥版追加 `core-mcp-files.txt`。仅旧版 `80883e3` 的桥使用 `core-mcp-80883e3.txt`，其中仍有旧 Agent 导入。Agent 复用原清单与安装器。Model 的 `check` 只校验服务描述，[独立替身协议](../qwen/README.md)另验，历史 0.6B 脚本、真实 8B 服务均不在这次安装中。

**独立 Core 的配置根**　若工作目录在安装目录之外，请为每个实例单独准备该版本的完整测试配置副本，设置绝对路径 `AITC_CONFIG_ROOT` 和独立的 `AITC_DATA_ROOT`。前者须包含 `time_schedule/schedule_json` 下的工作日和周末方向底数表。旧版未设配置根时有些读取依赖当前目录，HTTP 健康检查通过后首个计算周期仍可能失败。隔离验收以首批真实计算、入仓、许可与回环实收为准。整包沿用原部署入口。

每个根下有自己的 `versions/<SHA>/.venv`、`current` 和安装收据。切换链接不会启停进程。旧版本使用同一安装器，以 `--source "$old_export" --install "$old_sha"` 替换安装参数。Core 和 Agent 仍需传 `--wheels "$wheels"`。Model 选已有服务描述和替身的旧版本，不传轮子。安装成功会同时切换选择，故先准备旧版，确认其收据后再安装候选。需回切时先停止本次试验中对应的进程，复核原收据后再启动。例如只切 Agent 用 `"${install_service[@]}" agent "$service_lab/srv/aitc-agent" --activate "$old_sha"`。缺件、错版本、额外文件或同服务收据缺失时保留原选择，不能手改链接绕过。启动后的服务就绪、会话重建和查证须另验。

### 独立 Agent 的源码范围

历史安装曾经由查询实现间接加载 DataHub、路口配置和算法。当前 `agents.plan_cli` 转接 `agent.plan_cli`，`PlanService` 仅装配已授权的单口后端。

如仅验证旧的独立 Agent 安装命令，亦可在上述环境直接使用下列入口。它和统一安装器复用[同一清单](../requirements/agent-files.txt)与收据。

```bash
umask 077
root="${lab:?}/srv/aitc-agent"
agent_install=(python3.11 -I requirements/install_agent.py "$root")
"${agent_install[@]}" --install "$sha" --wheels "$wheels"
```

安装器在 `versions/$sha/` 建立专属 `.venv`，校验源码指纹、依赖和入口后原子切换 `current`，不启动进程。环境安装失败保留原链接。重复安装同版时复核原目录，文件或依赖清单冲突会拒绝替换。断电等留下未完成目录时请保留原件，换干净临时根重试。版本凭据由宿主注入，安装器只建立私有目录，不读写宿主的 `private/$sha.json`、`sessions/$sha.db` 或 `logs/$sha.log`。

| 保留文件 | 用途 |
|---|---|
| `agents/` | 原 CLI、报文注册和兼容导入。独立安装只用桥客户端，不包含 `core.mcp.bridge` |
| `agent/` | 清单所列的 Harness、规划、确认、记忆、追踪、受限客户端、模型客户端和两份 Markdown 资源。 |
| `models/` | 模型客户端的兼容入口，实际实现位于 `agent/models/`。 |
| `infra/` | 只安装包入口、工具注册表 `tool_registry.py` 、Pydantic 校验类型 `schema_types.py` 和按上下文传递追踪步骤的 `evidence_trace.py`。注册表由使用方各自创建。 |
| `contracts/` | 共用 JSON 重复键校验、北京时间和归档跨度规则、观测字段、`ReadScope` 和 `tool_response.py` 的只读回包。契约可描述多个工具，独立试点只注册一个。旧版本仍按原收据加载 |

独立 Agent 无须安装 `app/`。旧安装仍按版本清单读取原有的工具类型。新安装若混入旧 `app/` 或缺少共享模块，安装器会在切换前拒绝。整包仍可通过 `app.core` 旧路径导入同一个类，周期的 `DecisionResult` 留在原处。

每个版本按自己的文件清单和安装收据逐项核验。不要从新目录向旧版本追加文件，或按目录整包复制。单口仓库读取和授权适配分别留在 Core 的 `core/queries/` 与 `core/mcp/`。

Core 和整包保留完整 DataHub 初始化及原来的安全校验。旧接口仍从 `agents.observation_queries` 导入。独立登录直接用 agent.ops_backend 绑定单口工具，时间解析归 agent.ops_time。旧版 agents.observation_contract 继续随包提供，只有整包请求本地工具时才加载读仓和历史取证实现。独立试点只允许授权单口的 `query_latest_plan`，缺少 Core 返回不可用，不能改读本机文件。工作日计算不属于独立 Agent。MCP 仍可能间接安装 `pydantic-settings`。

## 两个只读入口

同为 `POST /api/agent/query`，调用方须明确连接哪个进程。未装配 Agent 的 Core 对此路径返回 503，配时不依赖查询是否可用。

| 核对项 | 整包 `runtime/http_server.py` | 独立 `agent/plan_service.py` |
|---|---|---|
| 入口与登录 | 按 URL 路径路由。本机令牌用于会话绑定，显式直查仍可无会话执行 | 仅回环、精确路径和 Host，拒绝 Origin。先验证唯一 Bearer，再读最多 16 KiB JSON。失效登录返回 401 |
| 会话与确认 | 规划模式依赖已绑定的会话库，绑定失效返回不可用，不能跳过确认 | 登录实例与 Core 授权摘要共同绑定会话。读仓前和交付前复核范围，换登录不能沿用计划 |
| 数据范围 | 本地只读诊断工具可按各自契约核对历史与发送记录 | 仅 `query_latest_plan` 和授权单口。读确认时的当前入仓结果，拒绝历史、其他工具与跨口。不能据此推断发送或信号机执行 |
| 错误与结果 | 参数错 400，查询繁忙 429，未捕获异常 500。HTTP 200 还需查看业务状态 | 非法字段 400、跨口直查 403。桥不可用返回 503，不能降级成本机查询或零匹配。200 可表示待确认、补问、`no_match` 或已入仓 |

整包的 [runtime.ops_session](../runtime/ops_session.py) 负责回环地址、私有目录和环境变量检查。它与本机试用工具共用 [agent.local_session](../agent/local_session.py) 的令牌校验和 SQLite 会话库检查。沿用同一令牌、归档路径和会话库可接续有效会话，换令牌或归档路径后原会话不可见。缺少 SQLite 时常驻服务仍可执行无会话直查。

本机试用命令的 `--report-owner` 只按令牌和归档路径生成报告索引指纹，不打开会话库或导入交通服务。实际启动试用时才使用[只读 HTTP 入口](../runtime/local_queries.py)。变更该入口时，在编译副本中执行 `test.test_ops_memory_local`，覆盖实际启动、授权续问、拒绝写入和停止。仅导入模块无法发现运行时创建请求处理器的错误。

整包面板通过 [agent.ops_monitor](../agent/ops_monitor.py) 按绑定身份读取结构化步骤和报告，保留旧 `agents.ops_monitor` 导入。报告索引只允许读取当前身份获授权的项目。独立单口安装清单不包含整包面板和本机令牌绑定。

两个入口都要求唯一的有效 Content-Length，不接收 Transfer-Encoding，并在查询前拒绝重复键，包括嵌套确认参数及转义后同名的键。MCP 客户端对授权目录和工具返回的 JSON 文本执行同一检查，外层传输仍由 SDK 解析。旧配置代码沿用 `lib._local_json_store.unique_keys`。仅旧版独立 Agent 清单需要 `lib/__init__.py` 与 `lib/_local_json_store.py`，安装器继续兼容这对文件及原有收据。

## 隔离启动与检查

以下手工示例使用前文的源码依赖环境（`$lab/core`、`$lab/core-mcp`、`$lab/full`）和原独立 Agent 命令，不能替代[独立安装的跨进程验收](ops_services_evaluation.md#独立安装的跨进程验收)。手工示例沿用 `lab`，与分服务安装的 `service_lab` 分开。同时只启动一种 Core。下面沿用仓库基准配置和独立数据根，关闭外部同步、模型、预测和日更。设置 `AITC_CONFIG_ROOT` 时只允许指向另备的有效测试配置副本。不要复用现场配置或写入共享目录。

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

## 版本兼容与回退边界

| 对照 | 检查与回退条件 |
| --- | --- |
| 独立源码安装 | `80883e3` 和候选的 Core 加桥、Agent 分别测旧旧、旧新、新旧、新新。协议、范围或收据不兼容即拒绝，回到已验组合后重新发放凭据。Model 替身另取首个带该描述的提交，不将两份相同描述计为推理升级 |
| 同布局编译副本 | `80883e3`、`88449a9` 和候选按两个不同提交分别检查正反向。原版 `80883e3` 只接受自己的固定导出入口，遇增强版 `shared/export_daily.sh` 可能拒绝预检。拒绝时保持当前实例、配置、经验和入口，不停旧、不替换脚本。拒绝保护与成功回切分列 |
| 旧布局兼容副本 | `tools/config_upgrade.py prepare-rollback` 只适用于核实过的 `1221.0 / 38ae0265`，不适用于 `1228.0`。无法保留授权、配置或经验掩码时阻止降级。不能删 `control_scope.json`、清空 shared 或直接重启旧目录 |

首次跨根迁移按[部署权限专项](root_move.md)另验。独立服务的源码收据不能证明整包升级或首次迁移成功。以上是验收条件。实际支持范围以相同提交的演练记录为准。原整包依旧在预检成功后按原流程停旧，再由启动脚本检查 HTTP、TCP、配置回读和实例身份。切换失败先核对活动记录和中断交接，不能用临时安装的 `current` 替换生产入口。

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

## 已安装三服务的通州动态专项

在受托测试机使用当前短分支的已核验 SHA、私有网络和离线依赖。沿用三服务隔离宿主的安装与清理，每次只运行以下单项。使用 --dynamic 选择本项，只装当前候选。原四种跨版本组合与故障测试继续使用原入口。

~~~bash
python -s -E -B -m test.fixtures.service_chain --dynamic "$SHA" "$WHEEL_DIR"
~~~

模型进程只提供规划协议替身。Core 和 Agent 各在独立安装中运行。合成配置用 1700452 的测试编号，方案 4 按阶段 3、5 放行 LR、U。每轮必须能对照 TCP 输入、同批 `flow_control` 与 `aitc.decision`、发送许可、在用结果仓和回环实收。输出中 `decision_trace_id` 标记决策，`query_trace_id` 标记查询，通过批次和路口关联。

| 观测 | 核验条件 |
|---|---|
| L、U 有流，R 缺测 | `phase_service`。L 的需求降至 35 秒，LR 共放仍守 50 秒。U 从 35 增至 49 秒 |
| 同一窗口补入 R | `observed_flow`。LR 调至 35 秒，U 保留 49 秒 |

每批从自然语言入口规划、模拟确认、重复确认。分别核对结果仓的调用尝试与成功读取，每项增量依次为 0、1、0。全仓读取或失败后重试均不能通过。Agent 只允许 `query_latest_plan` 读取授权路口。阶段号由本批 Core 许可和方向底数记录交叉核实，回答核对方案号与按序绿秒。不能从回环推断现场执行，也不能把合成证据计入实地效果或真实模型成绩。
