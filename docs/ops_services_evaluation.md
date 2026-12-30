# 总控服务边界与评测

## 运行边界

实线表示已有调用。虚线表示按授权或开关启用的试点。当前可将 Agent 和 Core 装在一个应用内，推理使用独立 API。没有新增常驻服务。

~~~mermaid
flowchart LR
    operator[运维端] --> api
    subgraph AgentService[Agent Service]
        api[只读查询入口] --> main[MainAgent / OpsAgent]
        main --> plan[计划校验和会话确认]
        plan --> loop[LangChain create_agent]
        loop --> read[只读工具及参数约束]
        main -->|显式查询| read
        main --> state[SQLite 会话与查询 Trace]
        loop -.-> review[受限专家复核]
    end
    main -->|理解和规划| model[Model Service / Qwen]
    loop -->|条件追查| model
    subgraph Core[AITC Core Service]
        traffic[单口试算与绿波业务 HTTP] --> handlers[Core 确定性处理器]
        ingest[接收与 DataHub] --> dispatch[单口与协调策略]
        dispatch --> safety[安全复检] --> warehouse[结果仓] --> tcp[TCP 发送]
        queries[业务查询层] --> warehouse
        queries --> archives[历史、决策和经验记录]
        queries --> ingest
        mcp[授权的 MCP Server] --> queries
    end
    read -->|本地注册表| queries
    read -.->|可选的单口结果查询| mcp
~~~

| 位置 | 本轮可验证的行为 | 边界 |
| --- | --- | --- |
| runtime/application.py、app/config.py、runtime/http_server.py | 控制启动只严格检查 Core 配置。模型配置错误可关闭模型，后台探测失败不影响交通接收、周期任务和发送。四个 Agent 入口的模型等待不占用接收锁。装配失败的 Agent 接口返回 503 | 独立的严格模型就绪检查保留 required 语义。共享进程仍共享资源，未实现物理容灾 |
| agent/ops_agent.py、ops_runtime.py | MainAgent 由现有 OpsAgent 承担。模型提议目标和依赖，宿主绑定筛选参数和证据。中间件按 Runtime Context 仅绑定本次允许的工具，工具执行前再次检查顺序、依赖、授权时限和调查预算 | 每次至多四项，必查项按确认顺序，条件项由模型依据已取证状态决定。同步工具已开始后不强杀 |
| agent/ops_conversation.py、ops_memory.py | 自然语言先出计划，不访问业务工具。补问、修改、取消、单次认领和有效期由可信会话控制。同一次授权内可连续查证。若中途过期，保留已完成项，“继续”时须确认剩余计划 | 换口、改时间或目标必须重提。SQLite 保护单次认领，已消费后进程崩溃不会自动重试。无有效作用域不能跳过确认 |
| agents/qwen_agent.py、tools.py | 旧自然语言工具选择仅保留 6 项基础读取。明确指定的路口由宿主绑定，无法按口过滤则拒绝。旧通用摘要模型只收工具摘要。单口试算留在原专用入口 | 旧工具查询和手工管理接口不是总控调查入口。管理接口仍由原系统负责，不向模型提供 |
| agents/mcp_server.py、ops_backend.py | MCP 默认 6 项基础读取和 9 项诊断，传 --diagnostics-only 仅 9 项。显式 HTTP 诊断工具与 MCP 调用继续由注册表校验，不需要语言推理 | 旧版的 generate_single_intersection_signal_timing、generate_intersection_plan、get_timetable_plan 和 process_all_intersections 已撤出 MCP，使用方需要迁移 |

确认请求和修改示例见[交互协议](ops_investigation.md)。[LangChain HITL](https://docs.langchain.com/oss/python/langchain/human-in-the-loop) 支持在工具调用前中断。本项目确认的是整份调查计划，还要核验宿主会话、轮次、版本和到期时间。继续用一次确认加原子认领，不为每个只读步骤暂停。无额外显式 LangGraph 状态图。

### 第 3 阶段的装配边界

| 调用场景 | 直接依赖与失败语义 |
| --- | --- |
| `Server_AITC.py` 整包启动 | `runtime.application.create_application` 先校验 Core，装配 DataHub、结果仓、业务服务，再尝试加载模型和 Agent。只关模型仍保留可用的显式查询。Agent 缺失时对应请求返回 503。单独的严格就绪检查仍要求已启用且设为必需的模型可用 |
| 单口试算和绿波 | `runtime/http_server.py` 使用 `app/core/traffic_handlers.py`。旧 Harness 的同名意图调用同一组处理方法。管理入口保留原有请求方法、参数和跨域限制。总控和只读 MCP 不增加写工具 |
| 预检、启动前检查和回放 | `RuntimeSettings.from_environment(core_only=True).validate_core()` 跳过模型参数解析。回放不构造 Agent 和模型。启动脚本预检通过后仍由原入口装配整包。错误的业务配置仍须阻止启动 |
| 运行时和安装时 | 整包安装仍由 `tools/update_env.sh` 检查完整依赖，包括 MCP。独立客户端按[单口试点安装清单](ops_install_modes.md)验证，通用跨主机访问尚未开放 |

仓库根与发布版本根由 `app.paths.PROJECT_ROOT` 按代码文件位置解析。页面位于版本根的 `web/`，Prompt 和 Skill 位于 `agent/`，不从进程工作目录查找。[本地 Qwen 冒烟脚本](../qwen/README.md)只验证历史脚本入口。独立模型服务通过其 API 接入。`AITC_CONFIG_ROOT` 是外置配置根，未设置时用版本内基准。`AITC_DATA_ROOT` 是实例可写的数据根，启用外置配置时须与配置根及版本根分开。日包回放使用隔离副本，缺档保持缺口。

`tools/release.py` 使用 `deployment/release_layout.py` 的收集清单，保留入口包装器和两份运行时 Markdown。旧 `setup_lib.py` 仅处理 time_schedule 且会移除对应源文件，不在开发树运行。三个旧 lib 模块名仍引用各自对应的新模块对象。`tools.ops_eval` 继续作为命令入口，执行器和离线指标在 `evaluation/`。案例编号、计分口径及资源哈希逻辑键沿用原约定。

### 面向独立部署

| 工具来自哪里 | 允许的边界 |
| --- | --- |
| Agent 本地 | 计划、会话和证据整理在 Agent 侧执行。整包可使用本地 Python 注册表。独立安装不给本地处理器挂载业务数据 |
| Core 只读 | [受限工厂和客户端示例](ops_mcp_pilot.md)只开放单口 `query_latest_plan(cross_id)`，在用 Core 核权并提供当前快照。断开时返回不可用 |
| 外部 MCP | 固定的 stdio 连接只能由可信宿主注入。外部发现不自动授予调用权，不接收模型给出的地址、可执行命令或凭据 |

1. 整包 Agent 默认在进程内用本地 Python 工具。单独启动 stdio Server 有自己的缓存，不能读到另一个进程的结果仓。进程内 SDK 测试覆盖了注入同一仓库、发现、调用、拒绝和断开。
2. 需要按 Core 授权核实时，宿主注入提供 `scope()` 与 `invoke_scoped(..., expected_scope=...)` 的后端。目录由该主体实际访问的数据源给出，`ReadScope` 包括来源标识、有效配置修订、路口编号及名称、工具子集和全量许可。来源需区分不同档案和实例，修订必须随有效快照变化，不能以当前本地配置补缺。计划仅绑定摘要，摘要本身不授予权限。确认重建、逐次执行、服务端读取前和返回前复查，不符时停止。已查证的结果保留，换源后不得沿用旧指代。普通进程内 ToolRegistry 仅用于可信本地集成。
3. `ScopedDiagnostics` 是宿主绑定注册表与授权提供方的进程内实现。[单口回环与 stdio 试点](ops_mcp_pilot.md)保留旧 MCP 与 HTTP 契约，显式开启时独立 Agent 可通过受控回环查询运行中 Core。内存结果仓仅能证明入仓，不提供历史、发送或执行证明。通用 MCP Client 和跨主机连接仍未启用。
4. Agent 自有工具和其他服务的工具各自登记。外部发现结果不能自动进入主控白名单。Agent 只保留调查所需的摘要和引用，运行数据继续留在 Core。

### 独立安装的跨进程验收

按[隔离安装说明](ops_install_modes.md#独立安装与回切)准备非特权测试宿主和离线轮子。下列专项在测试机私有回环、无 `.env` 的候选 Git 导出根执行。服务清单之外只引入专项所需的夹具、工具和仓库基准。排除独立盲测材料、现场运行数据、权重和凭据。`sha`、`old_sha`、`model_sha` 均为完整提交号。`old_export` 对应 `80883e3`，`model_export` 对应有独立替身的 D3。宿主使用测试环境解释器，三个服务使用各自新建的虚拟环境。

```bash
for mode in core core-mcp agent; do
  python -B -s -E -m test.fixtures.service_install "$mode" "$sha" "$old_export" "$old_sha" --wheels "$wheels" || exit 1
done
python -B -s -E -m test.fixtures.service_install model "$sha" "$model_export" "$model_sha" || exit 1
python -B -s -E -m test.fixtures.service_chain "$sha" "$wheels" "$old_export" "$model_sha" "$model_export" || exit 1
python -B -s -E -m test.fixtures.service_profiles || exit 1
```

- E1 分服务核对版本来源、文件清单、收据、缺件、缺轮子、错误激活与独立回切。E2 只测四组合时，省略 `service_chain` 的末两个参数。E3 完整命令已含四组合，不再重复。
- 每组用合成输入走真实隔离配时和回环实收。批次 A 显式直查一次、零推理。另开会话规划时只核权、零业务读取。批次 B 发布后原主体确认一次，核对 B 的路口、批次、方案和有序绿秒。分别保留查询 Trace、模型调用及回执、工具步骤、读仓与决策依据。不给缺失字段补造 ID。
- E3 检查停启、换版、撤权、失败与恢复。五种性能条件沿用 `tools/phase5_probe.py` 和 `test/test_phase5_control.py`。普通模式逐批对照仓、许可、帧序和实收，故障组单列。统计周期和锁等待的样本数、P50、P95、最大值以及超期与漏重帧。`service_profiles` 在源码环境另测，耗时与独立安装的跨进程记录分列。单测覆盖的登录、撤权或过期分项另列，不能算作四组实测。
- 区分源码、独立安装、编译副本、协议替身、真实推理和现场日志。日包和完整业务回退另验。控制基线按同一 SHA 执行四套发现及 267 口 × 5 批逐口对照，记录首个差异。默认离线 92 题随主测试运行一次。上述专项不接常驻实例，不计入真实模型成绩。

### 专家接口

参考 [LangChain 子智能体](https://docs.langchain.com/oss/python/langchain/multi-agent/subagents) 的受控委派。agent/ops_specialists.py 提供宿主注册与单项证据复核接口。默认注册数为零。简单查询均由主控处理。

| 预留角色 | 宿主允许复核的范围 |
| --- | --- |
| SingleIntersectionAgent | 单口观测、配时、发送、经验证据 |
| GreenWaveAgent | 已查询的同批绿波依据 |
| RegionalCoordinationAgent | 暂无区域查证工具，白名单为空，拒绝注册执行 |

第 4 阶段保留手动回调。自动复核默认关闭，只有宿主构造 `AgentHarness(ops_review=ReviewPolicy(...))` 才会启用。策略由受信任的模型网关、与聊天模板一致的输入计数器、单次输入及输出总额度和超时组成。HTTP 请求不能设置策略。撤去注入即回退，开关变化后旧计划需要重新确认。

唯一试点为通过 `/api/agent/query` 计划并确认的单口、单目标 `query_latest_plan`。只复核本次成功查询且有批次和入仓事实的结果。直查、全量、多目标、缺标识均不派发。宿主按查询 Trace、唯一工具调用号、实际实参、来源和修订绑定不可变事实，派发前和返回后复查原主体的计划与权限。模型仅看方案号、阶段秒数与主答对应字段，不接收原始报文、接口或其他工具。最多一次，在授权、本轮与策略三者最早的截止点结束，扣除模板输入后最多生成 64 Token。同步宿主缺计数或预算时跳过，不重试。

主答保持原样。`meta.review` 单列一致、证据不足、冲突或未完成原因。Trace 中 `specialist` 关联原工具，`model.review` 才计模型调用与用量。超时后迟到的返回值不写回。未报告用量保留已知部分，合计为空。绿波只留原手动接口，区域无权限。

在隔离环境执行 `python -m tools.ops_review_pairs > pairs.json`。七组开发夹具用回环 HTTP 和模型桩，开关两侧交替执行，刻意只改主答、不改仓库事实。误报分母只含完成复核的非冲突项，另列超时和无效返回。这项对照独立于冻结矩阵，不能作为真实模型能力或时延结论。

## 统一评测

按 [LangSmith 数据集版本和拆分](https://docs.langchain.com/langsmith/manage-datasets-in-application) 与 [Langfuse 实验记录](https://langfuse.com/docs/evaluation/experiments/experiments-via-sdk) 的组织方式，保留本地数据、独立评分和逐次实验目录。运行不依赖云平台。

~~~bash
# 仓库根目录执行，默认完全离线
.venv/bin/python -m tools.ops_eval
# 指定上一次同套件、同模式的输出
.venv/bin/python -m tools.ops_eval --compare /绝对路径/上次运行/report.json
# 已建立本机回环隧道，并通过进程环境提供专用模型凭据后
.venv/bin/python -m tools.ops_eval --suite planning --qwen-port 18093 --model Qwen3-8B
~~~

默认写入 ~/.cache/aitc/ops-experiments/ 下的唯一运行目录。可用 --output 指向仓库外。真实端点可通过 --model-revision 标注已核验的权重版本，未提供时留空。旧命令 tools.eval_ops_agent 和 tools.eval_ops_planning 仍可用。

[冻结题](../evaluation/eval_ops_agent.py)、[规划对照](../evaluation/eval_ops_planning.py)、[单口专家配对](../evaluation/ops_review_pairs.py)和[发送事实复核](../evaluation/ops_send_fact.py)都由 evaluation 内的实现直接互调或独立运行。原 tools 下的模块与新模块共享同一对象，保留旧补丁路径。复用旧版 a99ed40 时按规划对照模块开头的说明复制评分依赖，并用旧版自己的归档生成器。请勿只复制命令入口。

Git 导出时，安装检查读取 tools/eval_ops_agent.py 的版本行，评测报告读取 evaluation/eval_ops_agent.py 的版本行。两处均由同一提交的 export-subst 展开。未展开的副本仍按未知版本处理。

| 套件 | 题数 | 用途 |
| --- | ---: | --- |
| legacy，即 base、loop、multi | 60、4、10 | 原冻结协议，包含显式调用、旧模型桩、故障和原工具循环。保留旧口径供回归 |
| dev | 6 | 用户报告的否定、多目标、口语化表达，配工程归档 |
| holdout | 8 | 已接触的历史留出题，现归入 regression |
| transfer | 4 | 已接触的迁移题，包括跨轮、同批、零匹配和时间范围 |
| planning | 18 | 上述后三组，使用当前模型规划和人工确认协议。评测器模拟点击确认，等待时间不含人工审阅 |
| alpha | 18 个会话、24 轮 | investigation-001 至 018，首测后转为定位错误与回归 |
| beta | 12 个会话、16 轮 | investigation-019 至 030，隔离至第一轮修复冻结，后续仅作迁移回归 |

默认 all 执行 92 题。按主要来源有 3 个脱敏现场案例、77 个工程构造案例和 12 个合成案例。当前没有未见测试集。将来在调试前单独冻结新事件，按路口、事件和相邻时间窗隔离。首次评测后登记使用史和用途变更。不可用当前成绩推断未见问题准确率。

### 数据与判定

- 保持 test/fixtures/ops_eval 下原题、评分和归档文件不动。catalog/ids.json 以套件和旧 ID 关联稳定英文 ID。新增案例显式登记下一编号，不重排或复用。tools/ops_eval_catalog.py 检查重复、漏题、工具顺序、参数和排除项。catalog.json 保留来源、拆分、问题、上下文、输入、目标、必要证据与评分表。评分字段只供评测器读取。
- 离线确认版使用 catalog/replies.json 中既有 Qwen 工具提议作为模型桩。它只复现决策提议和指代，真实 HTTP 入口、会话确认和工具仍读取隔离归档。真实模型模式不加载该桩。既有冻结题与确认版分别统计，桩得分仅用于流程回归。
- report.json 保存提交、工作区差异指纹、套件及原始指纹、工具和提示词摘要、评分函数指纹、环境、模型与推理配置、UTC 起止时间。report.md 可按失败行和 Trace 定位。cases.jsonl 以 run_id 关联，包含新旧 ID、请求 Trace、调用参数、来源、用量、耗时和结果。raw/ 保留原执行器数据。结果包含案例和评分，不应作为下一轮模型上下文。
- 对照只允许同数据指纹、评分、模式和案例集。可以更换模型、提示词、工具或实现。通过原套件名、legacy_id 和 original_sha256 核对迁移前结果。旧报告不含的指标保持未知。确认版一次调查可以包含计划与确认两条请求 Trace，跨轮案例还包含前置查询。
- 请求成功、实际计划、参数、调用顺序、工具执行、肯定证据可用、证据断言、范围合规、容错和任务完成分别计算。旧题沿用必需字段，规划题精确比对实参、同批依赖和答案数字边界。缺证、零命中或正确容错可以完成任务。越权和无据归因使用工具轨迹和固定断言，不能覆盖所有自由表述。没有观测的维度不计分母，缺用量留空。P50/P95 按端到端毫秒值取最近秩。

### 复杂调查的独立首测与复查

在 8706efc 冻结两份题面，85b4b4d 固定合成日志生成与评分代码。两个隔离上下文的出题智能体按接口能力出题，未看实现、旧评测和对方题面。路口、相邻干扰记录、截止时间、配时、批次和决策 Trace 由测试夹具构造。两个套件共享归档生成方式和可选目标，能检验同类任务迁移，不能替代新现场样本。按会话判分，首轮和追问全部合格才记一题。系统只收到当前问题、宿主会话及工具目录，模拟确认后从隔离归档查证。标准答案不进模型。

| 测试机 Qwen3-8B | alpha | beta | 用途 |
| --- | ---: | ---: | --- |
| 原业务代码 19e5a4f 加评测入口 85b4b4d | 4/18 | 5/12 | alpha 首测。beta 为候选首测后另跑的原版对照 |
| 仅按 alpha 和旧题修复后冻结的 4f3f79f | 18/18 | 11/12 | 只有 beta 在这一版仍未见 |
| 修复截止点后的 720f495 | 18/18 | 12/12 | 两次复测相同，均为已见题 |
| 加入秒级边界与缺档保护的 d63777d | 18/18 | 12/12 | 原规划题 18/18，默认离线集 92/92 |

beta 首测 investigation-030 先查上报，再沿用北京时间 10:00 查最近发送。模型第二轮只沿用路口，查到 10:00:01 的 8 号方案。修复后绑定原截止点，命中 09:30:13 的 6 号方案 [48, 27] 秒。自动确认能复现错误计划带来的结果，不能替代真人审阅。

~~~bash
# 仅访问已经授权的本机回环转发端口。进程环境提供 AITC_MODEL_API_KEY
for suite in planning alpha beta; do
    .venv/bin/python -m tools.ops_eval --suite "$suite" --qwen-port 18093 --model Qwen3-8B
done
~~~

alpha 和 beta 仅用于真实模型，显式指定套件。现有题不再使用 --first-use，该标记只是实验人员声明，须结合冻结提交和运行记录核验。--compare 指向同套件、同旧评分协议的 report.json。保留原 outcomes 供历史对照，额外用 audit 检查每轮 HTTP、计划参数、逐工具来源、对应答案片段、补问及假归因，逐题详情见 cases.jsonl 的 audit_failures。附加复核失败也返回非零。比对复核结果时还需核对 audit.sha256，可在同版本下用 tools.ops_investigations.audit 对旧 catalog.json 条目和 raw 下对应记录重新计分。

### 验收范围

【本地可完成】运行 test.test_ops_planning、test.test_ops_approval、test.test_ops_specialists、test.test_model_gateway_integration、test.test_diagnostic_tool_contracts、test.test_mcp_server、test.test_ops_eval_catalog 和 test.test_ops_experiments。检查工具调用前确认、授权失效、跨口拒绝、重复认领、模型停用、模拟发送顺序及冻结集兼容。

【本地实现、生产验收】将来独立部署时在隔离环境做远程鉴权、撤权、断连、真实压力与恢复验证。当前无生产变更，无需为本轮重新导出现场数据。模拟发送仅证明本地输出。

## 配置外置后的基线

2026-12-26 以 #243 的 `c0267cd` 为对照。GitHub main、测试仓库 dev 和干净的 WSL 工作树一致。常驻 dev 仍在 `8c9dd97`，run 仍在 `V3.0.1203.0`。两套外置配置已分别预置，正式 ZIP 已在隔离环境演练，未切换常驻实例。配置工作和本次评测可分别回退。

在断网测试目录先运行 CI 中的 compileall、pip check 和四组 unittest。通过数依次为 1375、242、9、44，失败、异常及跳过均为零。每组记录实际发现的测试 ID 与结果。对排序后的 (组名, ID) 紧凑 JSON 取 SHA-256 得到 `07152bf91d5dce59567a5760161c80dfc5e331d53790fda245aeac4dea6260dc`。主测试发现一次全矩阵用例，原临时目录未留存。清单及原始记录留在受控测试目录。

对照控制链时按相同接收顺序、窗口、配置、经验、预测及随机种子分别回放，输入和输出按摘要复核。固定夹具与现场片段分开统计。缺少当时的配置修订、经验或预测依据时，只能对照同条件下的代码行为，不推断现场原决策。接收、结果发布、报文顺序与设备执行分开核验。

## CI 失败定位

默认 92 题仍由 `test_ops_experiments.ExperimentTests.test_offline_matrix_and_comparison` 运行一次。CI 在本次运行的空目录预置 `ops-ci.json`，只在主测试组传入文件位置和检出 SHA。评测器在原始执行点记录已完成数和轮次，完成评分后从内存投影，单元测试退出时再确定最终状态。未设置 AITC_OPS_CI_FILE 时不写 CI 文件。开发者在测试机的隔离检出目录可用下列命令定向复现。全套 CI 已包含该用例，无需叠加执行。

~~~bash
out=$(mktemp -d)
export AITC_OPS_CI_FILE="$out/ops-ci.json"
export AITC_OPS_CI_SHA=$(git rev-parse HEAD)
python -m tools.ops_eval_ci "$AITC_OPS_CI_FILE"
python -m unittest test.test_ops_experiments.ExperimentTests.test_offline_matrix_and_comparison
~~~

仅跑采集与专项测试可执行 `python -m unittest test.test_ops_eval_ci test.test_ops_send_fact`。无网络推理，无需设置真实模型凭据。

| 状态 | 含义 |
|---|---|
| not_run | 已初始化，本次测试没有进入矩阵 |
| interrupted | 仅有中断检查点。按 stage、suite、completed、last_case 和可用的异常类型定位。completed 是已返回的原始用例数，不能当成通过数 |
| assertion_failed | 矩阵断言失败。完成报告后保留 failed_cases 和逐题断言。若是跨题一致性断言，失败题集合可以为空 |
| passed | 原矩阵和对照断言均通过。其余 CI 步骤是否成功另查作业状态 |

Actions 的 ops-ci 产物按运行及尝试编号区分，保留 14 天，只传单个白名单文件。按 run_id → cases.id → turns → requests.query_trace_id → steps 追到规划、确认、工具和证据。批次与会话用摘要关联，缺失原始标识、用量时保留空值。文件名只允许已知业务类型。控制台仅展示测试名称和统计，管道保留测试失败退出码。原始题面、模型原文和历史包均不随 CI 交付。

### investigation-030 独立查证

2026-12-22 旧版的 reference 只支持继承路口，无法表达保留原截止点。两个真实历史实验的第二轮工具都成功。首轮查询同一合成路口 1927062 的 FLOW，指定北京 2026-09-17 10:00，命中 09:59:52。下表中的 ID 只显示前八位。

| 运行 | 二轮计划 → 确认 Trace | 实参 → 工具调用 | 发送证据及回答 |
|---|---|---|---|
| beta-first 20261222T133019Z-2fefb616a0 | 1d13dcff → 9875bb4a | road → query_latest_send(1927062)，bfffe4d3 | 第 3 行，10:00:01，8 号，62 秒。arguments、evidence、answer 均未通过 |
| beta-release 20261222T133714Z-09949188b3 | 2059ab46 → 921a510c | cutoff → query_latest_send(1927062, 2026-09-17, 10:00)，1c2938f9 | 第 1 行，09:30:13，6 号，48 / 27 秒。三项通过 |

历史主数据 a7dcc296、主评分 f6052cdb 和调查评分 c75121e3 一致。历史主成绩为首次 11/12 与已见回归 12/12。独立 audit 各按自身版本记录，e2cea492 为 11/12，550cac2a 为 12/12。两边都没有决策 Trace 或可核实的模型请求 ID。发送记录不能证明设备执行。

新增模拟测试单独复用双轮 HTTP 会话、确认和归档。仅 road 且原截止条件有歧义时先补问。确认 cutoff 后分别断言工具入参的 10:00 与命中记录的 09:30:13。[发送事实复核](../evaluation/ops_send_fact.py)的 send-program-v1 单独比对返回方案与答案。只将答案改为 8 号时，原 audit 可通过，单项复核必须拒绝。它不影响冻结题、旧分数或真实模型套件的授权开关。

**回退**　若只需暂停归档，可在后续 PR 中撤回 CI 的初始化、变量、日志过滤和上传步骤。未传文件路径时原测试仍可执行。整体回退走单独的 revert PR，恢复本次改动前的评测工作流和测试文件。配置外置、运行数据及已有评测原件均无需回退。

## 第二阶段　按授权查运行、案例和轮次

**范围**　现有 /ops 只读页增加“评测对照”。管理员在现有 AITC_OPS_EVAL_DIR 的绝对路径下登记运行，查询方不能提交文件路径、owner 或自由文本筛选。索引和目录仅由可信宿主管理。对未登记的运行、归属不明、失效凭据、链接和文件冲突拒绝访问。旧 latest.json、live/latest.json 以及 loop、multi 子目录的同名文件只对原单用户绑定提供汇总，不自动授予共享用户。

### 隔离复现

在测试机独立工作副本使用匹配的开发环境和一次性随机令牌。ARCHIVE 是已授权的离线夹具目录，WORK 是独立私有目录，二者用绝对路径，禁止指向在用实例。以下命令不执行评测，不访问真实模型。

~~~bash
umask 077
export AITC_OPS_EVAL_DIR="$WORK/reports"
export AITC_OPS_LOCAL_TOKEN="$(python -c 'import secrets; print(secrets.token_hex(32))')"
python -m tools.ops_memory_local --archive "$ARCHIVE" --db "$WORK/session.db" --ttl-seconds 600 --report-owner
~~~

用最后一行输出的 64 位作用域指纹替换下方占位符，写入报告根目录 index.json。指纹仅用于匹配，不能替代令牌。只登记已核实归属的副本。轮换令牌或归档目录后重新核对授权。

~~~json
{"runs":[
  {"key":"beta-first","format":"report","origin":"historical","owner":"OWNER_DIGEST"},
  {"key":"beta-release","format":"report","origin":"historical","owner":"OWNER_DIGEST"},
  {"key":"ci-current","format":"ci","origin":"retest","owner":"OWNER_DIGEST"}
]}
~~~

每个 key 对应一个同名子目录。ci 读取 ops-ci.json，report 读取 report.json 和 cases.jsonl。旧版如需还原分轮请求，在同一运行下保留原来的 raw/beta.json 等分组原件，核对提交、分组指纹、模型建议、逐步调用、Trace 和回答。未采集的历史 ID 不补造。历史流量原件和模型原文不能随脱敏导出流转。origin 只声明来源，historical 为历史，simulation 为模拟故障，retest 为当前复测。另按实际执行方式分 deterministic、mock、real。历史模型测试用的合成材料和程序模拟确认均不代表现场用户调查。

~~~bash
python -m tools.ops_memory_local --archive "$ARCHIVE" --db "$WORK/session.db" --ttl-seconds 600
~~~

在回环端口 18089 访问 /ops，用同一令牌连接并选运行、基线和案例。接口沿用 GET /api/agent/observability 和原 Bearer 绑定，查询参数示例为 ?run=beta-release&against=beta-first&case=investigation-030。历史两次的细分示例见上文。失败、未执行和中断保留状态。父请求与子步骤分开统计，人工等待只在有独立记录时统计。P50、P95 取最近秩，少于 20 个样本标示小样本。步骤输入、输出和总 Token 分别与请求及会话对账，缺失不记成零。实际安全违规、独立复核失败或明细缺轮阻止整套验收，原主成绩保留。按题组分层的回归和[独立盲测封存](ops_blind_protocol.md)分开管理。

### ID 与回退

新 Trace 为每一步生成 step_id，嵌套步骤另存 parent_step_id。tool_call_id 是调用方传入的业务调用号，直接调用没有 ToolNode 调用号。call_id 用于模型调用对账，server_response_id 为服务回执，decision_trace_id 只取实际业务结果。not_generated 表示未产生，not_applicable 表示不适用，redacted 表示已过滤，not_collected 表示缺采集证据。历史仅有答案行号时将其与工具来源分列。没有控制器回执不能推论执行。

单独撤销一个报告的访问，在受控索引移除对应项即可。停用比较只需撤下索引，保留受控原件和旧汇总。代码回退对本次合并提交走独立 revert PR，不回退业务配置或历史数据。原 CI 入口未改变，每个作业仍由 test_ops_experiments 的一次执行产生矩阵记录。
