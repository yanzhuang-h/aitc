# AITC 当前架构

当前自然语言查询需要可信会话和人工确认。接口和旧版对照范围以[总控只读调查与人工确认](ops_investigation.md)为准。

> **阅读提示**　本文开头说明当前代码。文末折叠保存 Phase 0–10 的历史验收记录，其中的周期 LangGraph、Planner 和 Reviewer 已退役。历史测试数字仅适用于当时版本。

[服务入口](../Server_AITC.py)通过[应用装配](../runtime/application.py)启动周期配时和 HTTP 服务。**周期配时独立运行，总控只读查证。** 模型参与总控选工具与续查，周期任务直接调用固定控制策略。

**EXP 分钟副本**　应用启动时读取 `AITC_EXP_MINUTE_LOG_ENABLED`，默认开启。每个路口每分钟保留最后一次输出，含空字典，写失败仍沿用原来的降级和追踪。外部消费者核实后，可配置为 `0` 并重启，停止新建 `EXP/<路口>/EXP_*.json`，已有文件不动。删除该设置或改回 `1` 后重启即可恢复，不补写空档。启动上下文 `exp_minute_log_enabled` 记录实际状态。

开关只作用于运行日志目录的 [文件输出](../datahub/output_store.py)。目录预检和迁移仍能识别旧 EXP。经验池、日更、版本、预测、日包与回放沿用各自数据源。开关不改变其余日志路径。现场整日等价性须另验。

控制服务先启动接收、周期任务与广播，再在后台探测模型。即使设置 `AITC_LLM_REQUIRED=true`，探测失败也只记录模型就绪错误，严格检查供模型单独验收。模型配置错误会关闭该连接，交通端口或调度配置错误仍阻止启动。智能体装配失败时，依赖它的接口返回 HTTP 503。MCP 客户端连接不参与周期任务。

`/api/agent/query` 仅接受总控只读意图。旧版模型工具路由不再注册全局协调、生成控制方案等操作，原有单口试算保留专用入口。四个模型查询入口共用调查并发限额，等待模型时不持有交通数据接收使用的业务锁。隔离验证见[模型与控制集成测试](../test/test_model_gateway_integration.py)。

```mermaid
flowchart TB
    subgraph Timing["周期配时"]
        Data["交通输入与 DataHub"] --> Local["单口候选"] --> Coord["原有全局协调"]
        Coord --> Guard["安全校验与格式化"] --> Store["结果仓"]
        Store --> Send["发送前复核与 TCP 发送"]
    end
    Store -. "入仓后读取同批快照" .-> Shadow["可选旁路 · 绿波与区域建议复核"]
    Shadow --> Logs["只读对照记录"]

    subgraph Ops["总控只读查询"]
        Request["HTTP 自然语言请求"] --> Plan["模型提议调查计划"]
        Plan --> Check{"宿主核对范围与条件"}
        Check -->|缺失或冲突| Ask["补问"]
        Check -->|条件齐全| Gate["用户确认，服务端核验并认领"]
        Gate --> Agent["LangChain create_agent"]
        Agent --> Tools["校验参数与只读权限后查证"]
        Explicit["显式工具请求或 MCP"] --> Tools
        Tools -. "同一授权范围内续查" .-> Agent
        Tools --> Answer["查询结果与追踪记录"]
    end
    Data -. "运行数据与归档" .-> Tools
    Logs -. "按批次核对" .-> Tools
```

- **总控编排**　[HTTP 宿主](../runtime/http_server.py)通过 [Harness](../agent/harness.py) 接收请求。自然语言先规划，在可信会话中确认后由 [OpsAgent](../agent/ops_agent.py) 按授权范围查证。显式只读请求和 [MCP 入口](../agents/mcp_server.py)沿用确定性调用。每次调查最多四项目标，模型出错时保留已取证结果。
- **查证范围**　[轮次诊断](../core/queries/round_diagnosis.py)和学习记录共用[方向命中与逐口统计](../core/queries/learning.py)。查询只读取传入的证据，缺项保留未知。运维脚本仅对有采集记录且缺单口明细的旧报告按需补读候选文件。已记录零样本时保留零。缺单口明细且无候选目录时保持未知，有完整候选目录但无该口时才按原统计记零。只问发送就查发送记录，查原因时按批次对照候选、入仓和发送。[学习证据](../datahub/learning_evidence.py)分开核对日任务、经验版本和单批使用情况。[会话追问](../agent/ops_conversation.py)可沿用查证条件，每次重新读取证据。
- **正式配时**　[周期管线](../runtime/decision_pipeline.py)调用[固定策略](../control/policies/baseline.py)生成候选并协调，经[安全门](../safety/service.py)校验、格式化后入仓。[发送器](../datahub/result_sender.py)按发送许可选择报文。入仓、发送端写入和信号机执行需要分别取证。
- **协调旁路**　[绿波旁路](../runtime/green_wave_shadow.py)在入仓后异步调用[策略调度](../control/dispatch/scheduler.py)。区域建议器需单独注入，默认未注册。[逐口复核](../safety/coordination.py)与[整组仲裁](../control/dispatch/coordination_shadow.py)只产出对照记录，不改写结果仓或发送许可。

LangGraph 仍是 LangChain 的运行依赖。总控已移除轮次诊断中手写的状态图，后续如需持久化暂停与恢复，再评估显式编图。

<a id="第-8-阶段目录与入口"></a>

## 第 9 阶段目录与入口

现有整包从 `Server_AITC.py` 启动。下表按维护任务列出实现和调用入口。目录划分不改变部署方式。

| 要查什么 | 实现位置 | 调用与限制 |
| --- | --- | --- |
| 配时、协调、发送 | `runtime/`、`control/`、`lib/`、`datahub/`、`safety/` | 保留原装配和业务目录。周期任务无需等待模型、Agent 或 MCP |
| 整包旧版数据查询 | [六项查询与回包](../core/queries/store.py)、[工具装配](../agents/tools.py) | 宿主注入同一个查询层，按原顺序读取近期运行、历史运行、最新结果、配置、配置池和经验池。读取历史决策时先核实复算材料，缺项时保留历史证据。导入回放解析器不加载运行应用。原应用入口与单口适配器保持一致。整包 MCP 与旧版 Agent 共用 `register_local_reads`，按原顺序绑定 9 项诊断和 6 项查询。`--diagnostics-only` 限 9 项。试算仅在旧版 Agent 的非只读模式另行绑定，MCP 无需加载 `agents.tools`。独立单口入口不安装这六项 |
| 数据与试算 | [毫秒字段校验](../core/datahub/validation.py)、[同型日预测窗口](../core/datahub/prediction_windows.py)、[时基摘要](../core/runtime/input_diagnostics.py)、[单口试算适配](../core/signal_timing.py) | 原 `datahub.validation`、`datahub.prediction_windows`、`runtime.input_diagnostics`、`app.core.tools.signal_timing` 指向同一实现。试算不发布、不给 MCP 增加工具 |
| 单口入仓结果 | [查询与授权](../core/queries/diagnostics.py)、[快照投影](../core/queries/plans.py)、[受限工厂](../core/mcp/plan_server.py)、[回环桥](../core/mcp/bridge.py) | `runtime.plan_core` 在当前 Core 内绑定 `app.http_server.query_service`。整包的 `agents.mcp_server` 仍保留原目录和受限模式 |
| 跨服务契约 | [观测字段](../contracts/observation.py)、[ReadScope](../contracts/read_scope.py)、[工具回包](../contracts/tool_response.py) | 旧导入复用同一类型。来源、修订和授权范围由 Core 生成，契约不提供凭据或授权 |
| 调查计划、确认、查证与追踪 | [独立入口](../agent/plan_cli.py)、[登录与会话](../agent/plan_service.py)、[回环客户端](../agent/plan_backend.py)、[stdio 客户端](../agent/ops_mcp.py)、[模型客户端](../agent/models/) | `agents.plan_cli` 兼容转接。`agents.plan_bridge` 按需导出服务端和客户端。整包由 `runtime.ops_session` 接入本机会话，独立登录由 `PlanService` 绑定 |
| 提示词与证据查证技能 | [提示词](../agent/ops_prompts.md)、[Skill](../agent/skills/aitc-timing-evidence/SKILL.md) | 每份资源只有一份正文。历史指纹沿用 `agents/` 开头的逻辑键，不能据此拼装磁盘路径 |
| 推理侧 | [0.6B 冒烟实现](../model/qwen/main.py)、[8B 服务描述与探针](../model/service.py) | `qwen.main`、`infra.model.qwen.main` 兼容旧入口及权重位置。[Model 安装范围](ops_install_modes.md#独立安装与回切)不含推理引擎或权重 |
| 整包总控的本机会话与在线监控 | [令牌与归档绑定](../agent/local_session.py)、[在线监控](../agent/ops_monitor.py)、[报告读取](../agent/ops_reports.py)、[在线统计](../agent/ops_metrics.py) | [宿主入口](../runtime/ops_session.py) 保留启动检查和原日志名。`agents.ops_monitor`、`agents.ops_reports` 和 `agents.ops_metrics` 与新入口共用模块。在线统计沿用报告索引的授权范围，独立单口安装不包含这些入口 |
| 离线评测与版本对照 | [评测执行器](../evaluation/ops_eval.py)、[冻结题](../evaluation/eval_ops_agent.py)、[规划对照](../evaluation/eval_ops_planning.py)、[专家配对](../evaluation/ops_review_pairs.py)、[发送事实](../evaluation/ops_send_fact.py)、[统计](../evaluation/ops_metrics.py)、[跨版比较](../evaluation/core/compare_release_replays.py) | `python -m tools.ops_eval`、`python tools/compare_release_replays.py` 继续可用。评测内部直接导入同目录实现，旧命令保留。实际日回放沿用 `tools/replay_day.py`，在线监控独立读取脱敏报告 |
| 编译与交付清单 | [deployment/release_layout.py](../deployment/release_layout.py) | `tools/release.py` 保留命令和版本流程。`tools/deploy.sh`、`tools/start.sh` 和 `tools/export_daily.sh` 调用位置不变，保留 `shared/export_daily.sh` |

三服务隔离试点另见[独立进程与调用图](ops_install_modes.md#独立进程如何连接)。新增同类实现优先改表中的归属模块。保留旧入口时，模块别名指向同一实现，避免拆成两份缓存、用量上下文或熔断状态。退出兼容前先核实整包、独立安装、回放、脚本、并行分支和外部调用者全部迁移，确认历史回退不再依赖该入口，再单独评审移除。运行配置、日志及经验继续由各实例分别管理。

### 仍有交叉依赖的位置

- `runtime.application._build_agents` 与 `runtime.http_server` 仍为整包装配原 Agent、查询和会话。只关闭 LLM 时保留显式查询。移除这些连接前须有等价 HTTP、登录及错误响应对照。
- 独立登录通过 [register_observations](../agent/ops_backend.py) 绑定唯一的 `query_latest_plan`。最小 Core 的单口注册不加载历史处理器。整包 Core 按授权绑定[六个观测工具](../core/queries/observations.py)和[三个轮次工具](../core/queries/diagnostics.py)。[轮次诊断](../core/queries/round_diagnosis.py)、[绿波证据](../core/queries/green_wave_evidence.py)和[隔离回放入口](../core/queries/round_replay.py)保留原 `agents.*` 导入兼容。查询不需要启动 Agent 或模型。
- 使用远端授权时，目录来自当前授权，Agent 只检查[日期跨度](../contracts/evidence_time.py)，实际归档所属日期由提供证据的 Core 核实。读取本地归档时仍优先采用日包同期目录。同日存在不同配置时拒绝猜测。单次查询通过[上下文](../infra/evidence_trace.py)关联取证步骤，Core 单独运行时不加载追踪客户端。
- 独立 Agent 只带[注册表](../infra/tool_registry.py)、[校验类型](../infra/schema_types.py)、追踪上下文和只读契约，无需安装 `app/` 或 `lib/`。原 `app.core.tool_registry`、`app.core.models.contract_types` 和 `app.core.models.tool_response` 保留同一模块身份。整包按需导入交通处理器和本地配置，独立登录从 Core 授权中取得路口范围。参见[两个只读入口](ops_install_modes.md#两个只读入口)。

### B5 后续迁移条件

预测窗口只处理同型日和十分钟边界，回归须覆盖周末、跨年和两类预测脚本的实际导入。下面列出仍在原位置的最小审查单元，每项先留旧入口，再单独迁移、撤回。涉及在用装配、写仓、周期、安全、控制或发送的变更，须先取得本版升级与回退记录、同期完整真实日包基线及[逐口对照](CONTRIBUTING.md)。缺证时保持原位。

| 责任面 | 可先审查的最小单元 | 迁移前须证明 |
| --- | --- | --- |
| DataHub | `ResultWarehouse.road_snapshot` 的只读投影 | 快照帧和批次同锁，撤回后无旧帧，锁等待未恶化。仓、许可和锁保留单一所有者 |
| runtime | `result_formatter.build_phase` | 保留首段零秒、顺序与报文类型。启动、停机、日志分段、数据根和交接各自另验 |
| control | `control.schemas.SignalPlan` | 类型身份与序列化一致，候选、协调输入和降级原因逐口核对 |
| safety | `safety.coverage.read_bounds_check` | 缺项保持未知，判定、回退复检和拒发理由逐项一致 |
| time_schedule | `nacos_schedule_config.validate_time_schedule_manifest` | 核对日型、Data ID、文件名、修订和读回，保留同步锁与热更时机 |

海淀静态、通州动态及历史路口分别比候选、入仓、许可和实收。首个差异即暂停该迁移。协调算法、接口、样例和联合验收等同门窗口，详见[现有交接](coordination_handoff.md)。

### 源码撤回顺序

只撤销受影响的依赖链。每步以原 PR 为单位同时还原调用、兼容入口、安装与编译清单，再验证前一版本。现场版本切换另按[安装与交付边界](ops_install_modes.md#版本兼容与回退边界)判定。

| 先撤 | 再撤 | 保留的边界 |
| --- | --- | --- |
| F 的专项与 E3 切换夹具 | E2 联调 → E1 安装器 | 先保留旧收据及可执行的回切入口，禁止删除实例状态或撤销部署安全保护 |
| D3 描述与替身 | D2 冒烟迁移 → D1 目录检查 | `model/` 仍有文件时保留目录检查，避免与客户端 `models/` 混淆 |
| C6 装配与 CLI | C5 客户端 → C4 桥 → C3 工厂 → C2 授权 → C1 契约 | 旧调用仍按原作用域核权，不扩大全量 MCP 权限 |
| B5 预测窗口、B4 试算、B2 时基、B1 校验 | 各自恢复原模块和导入，互不依赖时可单撤 | B3 保持路径规则。保留原行为测试与同一模块身份 |

## 第 8 阶段迁移前的兼容面

读取本表时，旧路径指阶段开始时的调用契约，目标列是实现归属。当前实际范围以上表为准。回退采用反向依赖顺序，逐个撤销迁移 PR 中的实现、导入、资源定位和清单，不回写运行目录。表中测试名省略 `test/test_` 和 `.py`。

| 旧入口与实际调用者 | 归属与资源、安装或编译约束 | 保护测试 | 目标与回退点 |
| --- | --- | --- | --- |
| `Server_AITC.main` → `runtime.application.create_application` → `AITCApplication` 周期调用 `PeriodicDecisionPipeline.run_once`。另由 `runtime.tcp_server` 调用 `datahub.result_sender.ResultSender.send_batch` | Core 使用 `requirements/core.txt`。候选、协调、安全复核、入仓、许可和 `sendall` 保持原顺序与边界。主入口留源码，`Flow_predict/Queue_predict/Lambdas/phase_check` 保留原名并编译 | core_startup_boundary、http_core_boundary、plan_faults | 保持现路径。装配失败回退装配 PR，禁止改默认开关恢复 |
| `app.paths`、`app.config_store`、`runtime.http_server` | Core 以模块位置定位工程根和 `web/`。`AITC_CONFIG_ROOT` 决定配置根，缺省使用版本基准。`AITC_DATA_ROOT` 决定日志、经验、时段和授权快照。纯平台另验实例身份。HTTP 更新和 Nacos 同步共用配置契约 | layout_compatibility、platform_instance | 保留路径、配置锁、快照和热更时机。回退代码，不替换 shared 内容 |
| `agents.tools.DataQueryTools.register_diagnostics` → `register_observations`、`app.core.tool_registry.ToolRegistry`。HTTP 与 MCP 复用 | `agents.observation_contract` 引用 `ToolResponse`、`DataKind`、`FLOW_ID` 和 `read_handler`。独立 Agent 安装按文件清单裁取，完整仓库中导入 `datahub` 还会执行包初始化 | diagnostic_tool_contracts、ops_backend_scope | 纯字段与报文归 `contracts/`，实际读取归 `core/queries/`。撤销提取时同步恢复注册导入及独立安装清单 |
| `runtime.plan_core` 可选启动 `agents.plan_bridge.PlanBridge`。`agents.mcp_server` 另有脚本与模块两种 stdio 入口 | Core 桥用 `requirements/core-mcp.txt`。单口桥只查获授权的 `query_latest_plan`。独立 stdio 自建缓存，`--diagnostics-only` 缩小工具集。两个模块入口均有编译包装 | plan_boot、plan_bridge、mcp_server、diagnostic_tool_contracts | 只读服务侧归 `core/mcp/`，恢复原桥和两套入口时保持权限区分 |
| `agents.plan_cli` → `PlanService`、`PlanBackend`，经 `agents.ops_mcp` 访问受限后端。进程内 `runtime.http_server` 兼容装配 `AgentHarness` | 独立 Agent 使用 `requirements/agent.txt`、`agent-files.txt`。`install_agent.py` 核验 `agents/plan_cli.py`、文件指纹和版本收据。整包另有编译入口 | plan_service、ops_mcp、plan_subjects、独立演练 `test/fixtures/pilot_install.py` | 客户端与编排归 `agent/`，保留旧入口。恢复安装清单，旧版本激活须通过原收据校验 |
| `agents.harness`、`ops_agent`、`ops_specialists`、`ops_plan`、`ops_legacy` 读取时间、提示词与技能。`agents.ops_memory` 和 `runtime.ops_session` 动态加载 sqlite3 | Agent 的 `ops_time`、`ops_trace` 等随独立清单安装。`agents/ops_prompts.md` 与 `agents/skills/aitc-timing-evidence/SKILL.md` 均为运行资源。发布保留 Markdown，评测与报告沿用原哈希键 | ops_time、ops_memory_store、ops_trace_steps、layout_compatibility | 迁入 `agent/`，宿主会话边界留在宿主。回退时同步还原资源读取和清单，禁止保留两份资源 |
| `agents.plan_cli`、`agents.harness` 和可选装配使用 `models/`。另有 `infra/model/qwen/main.py` | 前者是模型客户端，独立安装与整包编译均需收录。后者是相邻权重的 0.6B 冒烟脚本，独立 8B 推理服务另行验收 | model_gateway、core_startup_boundary，脚本仅用桩核对 | 分别归 `agent/models/`、`qwen/`。可独立撤销，各自保持旧导入及脚本定位 |
| `tools.ops_eval` 调用 `eval_ops_agent`、`eval_ops_planning`、`ops_investigations`、`ops_eval_catalog`。`tools.ops_eval_ci` 与 `agents.ops_reports` 消费版本信息 | 开发和 CI 使用整套依赖。目录位置影响 `test/fixtures/ops_eval` 查找。旧评分、ID、资源哈希键和在线报告读取必须可用 | ops_experiments、ops_reports | 离线实现归 `evaluation/`，保留命令和在线读取。撤销实现迁移时恢复旧定位，不回写历史结果 |
| `tools.compare_release_replays` 比较归档。`tools.replay_day._private_code` 按目录复制 py/so，隔离子进程再导入 `tools.replay_day` 和 `runtime.replay.run_worker` | `runtime.replay`、`runtime.capture`、`runtime.safety_audit` 均有编译包装。依赖新增包时须同步审查隔离复制清单。日期回放只读包内快照 | compare_release_replays、replay_day、day_worker、layout_compatibility | 离线对照归 `evaluation/core/`。回退时恢复隔离复制和入口，不能把源码根加回回放进程 |
| `tools/release.py` 生成整包。运维按原顺序调用 `tools/deploy.sh`、`tools/start.sh`，分别进 `experience_review.py preflight/start` | `requirements.txt` 整包。检查 `PROTECT_DIRS`、`PROTECT_ROOT_MODULES`、`ENTRY_WRAPPERS`、`CRITICAL_IMPORTS` 动态导入及 `RUNTIME_MARKDOWN`。六个模块命令由公开 py 入口调用私有编译实现 | release_workflow、release_commands、daily_export | 内部清单归 `deployment/`。把旧清单和工具一起恢复，保留 `update_env.sh`、可选补训、经验导出及 `export_daily.sh` |

**并行开发保护**　同门维护的协调范围沿用[交接记录](coordination_handoff.md)。冻结 `control/synergy/`、`control/dispatch/`、`datahub/coordination_input.py`、`runtime/green_wave_shadow.py`、`safety/coordination.py`、`lib/cha.py`、`lib/cha1.py`、`lib/lvbotest.py`、`lib/green_wave_*`、`lib/Global_intersection_coordinate.py` 及协调配置、示例和夹具。此为保护范围，每次提交前另核实并行分支的实际改动。正式协调与入仓后影子记录分开验证，保留 `tools.compare_green_wave`、`tools.compare_region`。引用旧模块的测试继续通过原入口检验共享状态。

**迁移验证**　新旧模块需要共享状态时，在 `test_module_name_compatibility.MODULE_PAIRS` 加入真实迁移对，按两种加载顺序在独立解释器核对模块、父包属性和可变状态，同步调整 QA04.01 的子测数量。QA04.02 检查五个帮助入口。第六个 `agents.mcp_server` 的 stdio 握手和调用由原有测试覆盖。QA04.03–04 检查异工作目录下的配置与 Agent 资源。完整独立安装、旧版本激活和编译整包仍需专门演练。

## Phase 0–10 历史验收记录

<details>
<summary>展开查看 2026 年 10 月的架构、路径迁移及验收结果</summary>

核对日期：2026-10-14；2026-11-06 补充 2026-10-22 包结构重构后的路径对照。Phase 9 已通过 PR #46 合入 main，
本轮 Phase 10 的实施基线为 `7612ee9`。本文描述 Phase 0–10 的实际接线；
阶段发布状态以 GitHub PR 为准，各阶段文档保留当时的验证记录。

## 现在是什么系统

目标中的数据中心、统一契约、领域专家、LangGraph 编排和原有控制策略已经接线。
统一 Gateway 供 HTTP Agent 与可选周期 Planner/Reviewer 共用，可选择本地 Qwen 或
DeepSeek API。周期认知增强默认关闭。确定性 Safety Gate 和逐决策追踪已接入，仓库内最终验收已完成。

当前基础控制链独立于模型调用。关闭 LLM 时仍按原算法产生配时；Qwen 或 DeepSeek 不可达时默认
在后台告警，启动不等待探测。只有显式配置 `AITC_LLM_REQUIRED=true` 才要求模型就绪。

```mermaid
flowchart TD
    INPUT["TCP / HTTP 交通输入"] --> RECEIVE["接收与分类"]
    RECEIVE --> HUB["Traffic DataHub / 原窗口缓存"]
    HUB --> AGG["原聚合与预测"]
    AGG --> REQUEST["完整控制请求 / 本轮快照"]
    REQUEST --> LOAD["LangGraph: load_context"]
    LOAD --> VIDEO["Video Expert"]
    HUB --> VIDEO
    VIDEO --> ENOUGH{"必要视频观测可用?"}
    ENOUGH -->|是| POLICY["Baseline Controller / 原 selector"]
    ENOUGH -->|否| ENABLED{"周期模型增强启用?"}
    ENABLED -->|是| PLANNER["受约束 Planner / 有限工具查询"]
    ENABLED -->|否| RADAR["Radar Expert"]
    PLANNER --> RADAR
    HUB --> RADAR
    RADAR --> POLICY
    POLICY --> CONTRACT["候选 SignalPlan 契约检查"]
    CONTRACT --> REVIEWABLE{"本轮有认知会话且候选合法?"}
    REVIEWABLE -->|是| REVIEW["受约束 Reviewer / 审查意见"]
    REVIEWABLE -->|否| COORD["原全局协调"]
    REVIEW --> COORD
    AGG -->|互联网 online_map| COORD
    COORD --> CHECK["确定性 Safety Gate / 原 phase_check 边界修正"]
    CHECK --> FORMAT["格式化 / 结果仓库"]
    FORMAT --> TCP["原 TCP 下发"]

    HTTP["HTTP Agent 请求"] --> HARNESS["HTTP AgentHarness / 注册工具"]
    HARNESS --> AGENT["Qwen / ControlProcess Agent"]
    AGENT --> GATEWAY["Model Gateway"]
    PLANNER -. 共用 .-> GATEWAY
    REVIEW -. 共用 .-> GATEWAY
    GATEWAY --> PROVIDER["Qwen / DeepSeek / Mock / Disabled"]
    HARNESS --> QUERY["数据查询 / 确定性工具"]
    HUB --> QUERY
```

周期增强通过共享 Model Gateway 调用模型；正常视频快路径没有模型调用。
Video/Radar 为图的路由提供证据，原策略继续接收完整控制请求，包含预测、
多源观测及上一轮协调状态；专家摘要不能替换这些业务输入。互联网 `online_map`
单独保留在后续全局协调输入中。

## 代码结构（2026-10-22 重构后）

PR #50–#53 完成顶层分包，协议、报文与控制行为不变；`Server_AITC.py` 仍只负责启动，
依赖装配仍在 `runtime/application.py`。

```text
aitc/
├── Server_AITC.py      # 生产入口：日志、信号绑定、application.run()
├── app/                # 运行配置与路径、跨模块模型、控制工具适配
├── datahub/            # 交通数据中心（PR #50）
├── control/            # 控制契约、Baseline 策略、协调/单点/异常（PR #53）
├── agents/             # LangGraph、认知层、领域专家、HTTP Agent（PR #51）
├── models/             # 统一模型网关（PR #52）
├── safety/             # 确定性安全门（PR #53）
├── runtime/            # 装配、TCP/HTTP 服务、决策管线、回放与采集
├── infra/              # 日志 mixin 与模型权重目录
├── lib/                # 原算法与配置资产（selector、经验池、时刻表）
├── tools/              # 离线脚本：配置检查、在线配置生成、接口文档生成
├── legacy/             # 已退役的旧时间表服务与旧路径配置（不在运行链）
└── test/               # 主测试套件
```

| 重构前 | 现在 | PR |
|---|---|---|
| `infra/data/`（`datahub.py`） | `datahub/`（`service.py`） | #50 |
| `agent/` | `agents/` | #51 |
| `app/infrastructure/llm/` | `models/` | #52 |
| `app/core/control/` | `control/` | #53 |
| `app/core/control/safety_engine.py`、`safety_schemas.py`、`interfaces/safety.py` | `safety/service.py`、`schemas.py`、`interfaces.py` | #53 |

Phase 0–10 各阶段文档保留当时的路径与验证记录，引用旧路径时按上表换算；
搬家没有改变配时、安全、追踪和下发行为，回归由主套件与回放覆盖。

## 代码在哪里

| 职责 | 当前实现 | 状态 |
|---|---|---|
| 服务入口与装配 | `Server_AITC.py`、`runtime/application.py` | TCP、HTTP、周期决策与调度共用运行组件 |
| 严格核心契约 | `datahub/traffic_schemas.py`、`traffic_adapters.py`；`control/schemas.py`、`adapters.py` | RawTrafficEvent、TrafficSnapshot、ExpertTrafficState、SignalPlan |
| 交通数据中心 | `datahub/service.py` | 按路口隔离当前事件、来源查询、最近 N 轮严格快照与质量信息 |
| 短期与长期记忆 | `datahub/memory/` | 内存窗口缓存与 JSON/JSONL 仓库；复用原数据底座 |
| 聚合与预测 | `datahub/runtime_processor.py`、`runtime/prediction_service.py` | 保留原计算与副作用顺序 |
| 领域专家 | `agents/experts/` | Video/Radar 已实现；Internet/EV 保留明确 TODO |
| 周期 LangGraph | `agents/graph.py`、`agents/state.py` | 状态、条件路由、只读专家重试、执行上下文 |
| 受约束认知层 | `agents/actions.py`、`control_tools.py`、`cognitive.py`、`prompts.py` | 七类严格动作、本轮工具证据与候选审查、预算及故障降级 |
| 原控制策略 | `control/policies/baseline.py` | 包装既有 selector/coordinator，保留原四元组接口 |
| 最终安全门 | `safety/service.py`、`safety/schemas.py` | 协调后严格结构、已有静态规则、上下界和 fallback 校验 |
| 周期运行 | `runtime/decision_pipeline.py` | 全批次协调后通过 Safety Gate，再格式化并替换结果 |
| 决策追踪 | `runtime/tracing.py` | 每路口每轮一条严格 JSON 记录，关联快照、调用、候选、最终方案、安全与错误 |
| 输出与广播 | `datahub/result_warehouse.py`、`result_sender.py`、`writer.py` | 原 TCP 报文和本地日志 |
| HTTP Agent 执行 | `agents/harness.py`、`agents/qwen_agent.py`、`agents/control_agent.py` | 已有意图与注册工具接口；与周期控制图并列 |
| 统一模型接入 | `models/` | Qwen、DeepSeek、Mock、Disabled；同步与异步调用、严格边界 |
| 配置 | `app/config.py` | 模型、周期认知预算、DataHub、经验发布路径用 pydantic-settings；其余运行字段保留原配置机制 |

`DQN_Select.py` 的名称不能证明当前运行了在线神经网络 RL 推理。当前生产 selector
主要使用经验、时刻表和规则；V2 包装保留它实际执行的逻辑，没有另造学习算法。

生产路径保留兼容行为：非法 snapshot 捕获失败时记录质量问题，原完整请求仍可继续配时；
单路口候选契约不合法时保留原结果供全局协调处理，最终输出由 Safety Gate 处理。
正常冷启动缺预测文件的 None 已被契约准确接纳，不再丢失快照或历史。

## 与目标架构的差距

| 阶段 | 当前完成情况 | 后续需要完成的内容 |
|---|---|---|
| Phase 0–2 | 审计、核心契约、Baseline Controller 已完成 | 持续以回归样例守住原配时行为 |
| Phase 3–4 | DataHub、Video/Radar 专家已完成 | Internet/EV 按真实数据补齐，目前无伪造实现 |
| Phase 5–6 | 最小真实 LangGraph 与统一模型网关已完成 | HTTP Agent 和周期增强共用 Gateway |
| Phase 7 | 最小受约束认知增强已完成 | 显式开关、工具查询、Planner/Reviewer 与模型异常解释；意见不改写配时，真实 Qwen 推理验收待完成 |
| Phase 8 | 已完成 | 独立确定性 Safety Gate；缺规则明确 partial，已有规则强制执行，fallback 重验 |
| Phase 9 | 已完成 | 结构化日志关联输入、专家/工具、模型、候选/最终方案、fallback、耗时与错误 |
| Phase 10 | 仓库内最终验收已完成 | 真实 TCP/HTTP、模型协议、原算法、安全、追踪和广播闭环；真实模型及现场运行仍待验证 |

原 `phase_check.py` 继续承担已知上下界修正；Safety Gate 在它前后检查严格结构、
相位连续性、方案号、保留位和修正结果。静态规则尚未完整覆盖 48 个非空基线方案，
这些路口明确标记 partial，不宣称安全通过。详情见 [Phase 8 文档](v2_safety_gate.md)。
Phase 9 已补齐逐决策 trace，说明和查询方式见 [决策追踪](v2_decision_tracing.md)。
Phase 10 的验收清单、冷启动修复、完整运行命令与待补齐项见 [最终验收](v2_final_acceptance.md)。

`safety/service.py` 的旧骨架已替换并接入真实周期链；早期
`output/dispatcher.py` 仍不是生产发送入口，输出继续由现有结果仓库和 TCP sender 负责。

最终目标是：快速正常场景由原策略执行；复杂场景由受约束模型选择专家/工具、
审查算法候选方案；所有最终方案都通过独立确定性 Safety Gate 再发送。模型不自由
生成最终绿灯时间，模型故障也不阻断基础控制链。

## 经验模块的 2 failures / 1 error

这些是 Phase 0 开始就已复现的独立经验套件问题，不是本轮 V2 新增的控制失败。
2026-10-05 修复前仍为 111 项测试、2 failures、1 error。

| 测试 | 原因 | 本轮修复 |
|---|---|---|
| `test_non_target_road_does_not_create_a_log` | 把已进入默认试点白名单的 `1300086` 当作非目标；实际会尝试分配并记录 fixture 缺配置错误 | 使用明确不在白名单的 `9999999`，隔离环境配置；目标测试覆盖全部 33 个默认道路 |
| `test_non_pilot_selector_always_returns_legacy` | 同样误把 `1300086` 当作非试点，错误期待影子分配不被调用 | 用真实非试点道路验证 legacy/shadow/new 三种模式都保留原方案 |
| `test_send_experience_provenance` | 导入已删除的 `Write_to_file`；当前写入器也没有该测试期待的版本追溯能力 | 迁移到 RuntimeDataWriter，补齐真实本地发送日志的激活版本元数据 |

第三项旧测试是在旧模块删除之后随 lib 同步加入的，不能将其归因于本轮删除了
已有可工作的功能。本轮没有重建旧模块，也没有删除、skip 或放宽失败断言。

`RuntimeDataWriter` 在本地 send 日志副本增加：

```json
{
  "AITC_EXPERIENCE_PROVENANCE": {
    "release_id": "experience_v1",
    "active_sha256": "abc123"
  }
}
```

示例摘要仅演示字段；生产值来自激活清单。经验发布和日志读取共用
`ExperienceReleaseSettings`：默认 `lib/experience_versions/active_manifest.json`，
支持原 `AITC_EXPERIENCE_VERSIONS_DIR` 和 `AITC_EXPERIENCE_MANIFEST` 环境变量。
应用显式配置同时注入 writer 与经验池 scheduler，避免发布和日志读取不同清单。
缓存按文件修改时间、大小和 inode 更新，支持原子替换；文件缺失省略元数据，
读取/解析/字段校验失败告警并清旧缓存，恢复后可重新读取。

这两个字段表示**记录发送日志时清单声明的激活版本**，不能证明单个方案计算时实际
使用了该版本；决策与发送异步，旧算法还有自己的经验缓存。Phase 9 没有把这些字段
伪装成单次算法版本证据；精确版本关联仍需算法读取入口提供消费证据。
TCP 报文和结果对象不增加这些字段，配时算法、试点白名单保持原样。

经验套件修复后 **118 项全部通过**，新增真实日志写入、双客户端协议不变、缓存
更新/原子替换、删除/损坏清单、I/O 错误恢复与输出错误传播验证。GitHub CI 新增
经验模块测试步骤，后续 PR 会同时检查主套件与经验套件。

## 经验回归修复验证（2026-10-05）

| 检查 | 结果 |
|---|---|
| 主套件 `test/` | 349 项全部通过，包括原配时、两轮控制与 TCP 黄金回放 |
| 经验套件 `lib/data_ANS/tests/` | 118 项全部通过，原 2 failures / 1 error 已消除 |
| 控制函数 `lib/control_functions/tests/` | 9 项全部通过 |
| 全局处理器 `lib/control_functions/global_processors/tests/` | 23 项全部通过 |
| compileall、pip check、git diff --check | 通过 |

测试替身验证模型 HTTP 协议与故障行为；这些结果不等同于真实 Qwen 部署或现场交通验收。

Phase 7 的接线、权限、配置与最新验证见 [受约束 Qwen Agent](v2_qwen_agent.md)。

</details>
