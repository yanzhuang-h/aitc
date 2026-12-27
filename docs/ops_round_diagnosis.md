# 总控只读诊断与回归

当前自然语言查询需要可信会话和人工确认。接口和旧版对照范围以[总控只读调查与人工确认](ops_investigation.md)为准。

在仓库根目录运行。服务沿用现有 HTTP 端口，默认 8088。运维查询进程可用 `AITC_DIAGNOSTIC_LOG_DIR` 指定只读归档目录或单日取证目录。缺省查外置数据根的月日归档或现有运行日志。归档路径由宿主指定。

### 总控入口与工具边界

1. HTTP 层接收 JSON 和宿主绑定的会话。无状态请求由 `AgentHarness.handle_query` 接收，默认使用 `ops_query`。带 `memory` 的请求须明确给出 `intent: ops_query`。旧客户端若通过 `/api/agent/query` 使用通用路由，应改用独立的 `/api/agent/tools`。未知或非诊断意图、参数类型错误返回 HTTP 400。
2. 自然语言请求先由模型提出计划，`agent/ops_plan.py` 与 `agent/ops_routing.py` 校验条件，可信会话确认后才允许取证。条件缺失、冲突或工具不支持给定筛选条件时返回 `data.status=clarify`。换路口或换批次时重新定位，不能直接沿用上一轮证据。
3. 显式查询直接走只读工具。`OpsAgent` 在已确认范围内调查，条件追查由有界模型循环处理。工具失败时返回 `status=error` 并在 Trace 记录异常类型，内部异常原文不进入响应。查证成功后的模型故障保留工具结果。客户端读取 `summary`、`data` 和 `meta.trace`，不依赖旧通用路由的外层字段。

### 查一轮

总控支持明确的北京时间，如 2026年11月25日早上八点和 2026/11/25 8:00:14。只问某分钟的过车数时，缺路口先补问。明确说“所有路口”或“整个归档”才按归档汇总，并在答复中标注范围。指定单口时“全量过车记录”仍指该口。HTTP 显式意图与 MCP 直接调用 `query_flow_passages` 都需指定 `cross_id`，或显式传布尔值 `all_roads: true` 查询完整归档。二者不可同时使用。

查发送时优先按查询窗口和批次共同匹配。若只给到分钟并附批次，该分钟没有发送且同日只查到该批更晚的发送，可按批次列出晚发的真实时刻并标注。指定秒与批次不符时要求核对。查原因时决策和发送允许跨秒，按同批关联。

问原因时，`data.decision` 会带上独立配置的 `safety_status`、`missing_rules` 和本轮实际检查的 `bounds_check`。例如独立配置缺少路口，同时四个阶段都用 `road_info` 比较过上下限，总控会同时说明这两件事。旧日志只标了兜底时会注明逐阶段覆盖未知。只问发送结果仍直接查 send。详见[校验来源与本地审计](v2_safety_gate.md)。

```bash
# 示例中的批次标识已经脱敏，查询现场时请使用同批实际标识。
curl -s http://127.0.0.1:8088/api/agent/query -H 'Content-Type: application/json' \
  -d '{"intent":"ops_query","request_text":"1700035 2026-11-25 08:00 实际发了什么？"}'
curl -s http://127.0.0.1:8088/api/agent/query -H 'Content-Type: application/json' \
  -d '{"intent":"diagnose_round","cross_id":"1700035","date":"2026-11-25","time":"08:00","batch_id":"00000000000000000000000000000001"}'
```

总控优先使用 LangChain 的 `create_agent` 循环，必查项依照已确认的次序执行，条件追查允许模型在授权内选择继续或结束。宿主锁定范围、参数、时限和调用次数，显式工具请求沿用 Python 直调。单轮定位和核对在工具内完成，无需手写状态图。LangGraph 仍是 LangChain 的运行依赖。只有需要持久化暂停、恢复等能力时才考虑显式编图。

显式 `query_round_send` 或明确问发送，只查 send。问原因才查候选和发布，按批次对照发送，满足条件时复算。返回 `data.files_checked` 区分缺文件、读取失败、坏行、读取成功零匹配和命中；有坏行时保留可独立核实的记录。遇到多个批次，按返回的秒或批次继续查。信号机执行需现场回读。

**同批绿波对照。** 在已绑定会话中，先问“1700125 当天某一分钟实际发了什么”，再问“这轮为什么没用绿波”。首问带上具体日期和时间，追问沿用唯一的发送批次。也可以直接提交下面的请求，示例时刻需换成有对照日志的北京时间。

```json
{"intent":"query_round_green_wave","cross_id":"1700125","date":"2026-12-20","time":"08:00"}
```

在对照功能启用且留有记录时，总控用同一路口、同批次的决策 Trace 关联 server.log 中的 aitc.decision 和 aitc.green_wave_shadow。data.green_wave 给出逐口仲裁结果。compare_green_wave 会核对原发布和建议的阶段秒数，同时列出公共周期和相对首口的起绿偏移。retain_original_path 会列出走廊保留原方案的原因和对应成员。建议不会改写配时。实际发送另查 send，信号机执行仍需回读。多轮先选择秒或批次，缺失或矛盾时看 data.files_checked.green_wave 和 data.needed。只查发送时跳过绿波查证，查绿波无需算法复算。

**过车统计范围。** 当前过车查询从指定起点统计连续一分钟，包含起点、不含终点。明显超出该范围的请求会提示重新指定，避免把一分钟的结果当作整个时段的流量。

平台报称的秒数放在 `platform_greens`。如只保留 11 月 27 日平台线索，应给本次运维查询指定隔离的材料目录。11 月 25 日的历史对照不会参与 27 日归因。部分原始行损坏时，当前代码复算会标出各文件的坏行数及实际可用条数。复算候选、历史发布、发送端记录分别保存在 `replay`、`decision`、`sent`。全链对照另查 `batch_replay`：历史版本线索匹配且有 `capture/<批次>/tcp.jsonl`、`http.jsonl` 和观测窗口时，调用项目已有的独立回放进程。它使用隔离运行目录，对照结果附带配置限制。

**核对首段 0 秒。** 例如发送日志的阶段数组为 `[0, 45, 35]`，回答保留三个位置。只有 `AITC_SYS_TS` 时说明发送日志记录时间，有 `AITC_SOCKET_SENT_AT_MS` 时说明本机写入完成时间。两者都不能证明信号机已执行。

追问原因时，`data.decision.platform_schedule` 摘录同批 `flow_dispatch.platform_schedule` 的方案号、阶段号和参考秒数。只有方案号、阶段数量与发布记录相符且首段同为 0 时才说明首段对应哪个阶段号。候选里的方向向量及十槽数组尾部补零不作为阶段证据。缺当批依据时按 `needed` 补查，不读取现配推断旧批次。`sent_timing_matches_published` 仅对同批次的方案号和阶段时长作比较。

选工具先区分查询对象。发到平台的每段秒数由 `query_round_send` 核对。某分钟算了几轮以及当时为何采纳或回退，由 `diagnose_round` 核对。该分钟经过多少辆车由 `query_flow_passages` 按过车时间查询。只问一种事实时，查完即答。多轮无法唯一定位时，交警入口在最终答复附上可选时刻与批次，至多列出 12 项。这些候选标识由宿主补入，无需模型挑选。

FLOW 窗口的计入条数与截止时间分别取证。优先读 `accepted`。旧记录只有在同时具备标识列表和未标识条数时才能据此合计。截止点缺失时明确标为未知，不能由此推断为零流量。隔离回放的 baseline 和 v2 工作进程在校验配置前禁用模型，回放不需要云模型密钥。实际服务启用 DeepSeek 时仍须提供有效配置。

自然语言调查走 `ops_query`。路口、时间、批次或 FLOW 标识有歧义时，先补问。单项自然语言请求也须先确认。模型提议目标和参数，宿主核验范围、绑定工具，从请求和已核验结果中取证据标识。历史轮次和截至某时的最近记录分别查询。总控诊断不开放写操作，旧通用路由保留在 `/api/agent/tools`。

例如询问“先核对这一轮发送，再查依据和该分钟过车，核实是否计入本批”，可依次查发送、查原因、查过车、核实单条 FLOW。取得唯一批次和唯一稳定的 FLOW 接收标识后，才能自动关联。过车记录不唯一、缺少明细、无法关联、工具错误或模型超时都会保留现有证据。工具最多执行四次，每个工具最多一次。循环在 24 秒后不再追加调用，已启动的日志扫描可继续完成。多步响应的 `data` 保留最后一个工具的结果，`meta.evidence` 保存各步摘要，`meta.trace.steps` 记录工具参数、来源及返回时的 `stop_reason`。

配置了 `AITC_OPS_FALLBACK_MODEL` 和 `AITC_OPS_FALLBACK_BASE_URL` 后，选工具失败可尝试备用模型，可选密钥变量为 `AITC_OPS_FALLBACK_API_KEY`。已确认调查直接保留工具证据与摘要，条件续查失败时不重新执行成功项。历史摘要流程的定向回归使用 `.venv/bin/python -m unittest test.test_ops_evidence_loop`。只读工具集也可用 MCP stdio 独立启动。

```bash
.venv/bin/python -m agents.mcp_server --diagnostics-only
```

### 总控模型端点熔断

选工具、读取工具证据并决定是否继续调查、整理摘要，共用进程内的端点状态。显式查询直接执行工具。默认端点连续出现 3 次可用性故障后冷却 20 秒，可分别通过 `AITC_OPS_BREAKER_THRESHOLD` 和 `AITC_OPS_BREAKER_COOLDOWN_SECONDS` 调整，启动进程时设置。每次模型调用沿用 8 秒超时与零次重试。3 次门槛容忍偶发超时，20 秒给服务留出两个以上的单次超时窗口，属于初始运维参数。

连接失败、传输超时、HTTP 408 和 5xx 计入端点故障。参数、鉴权、账号限流、输出格式和工具异常各自记录。冷却到期后只放行一个探测，其余请求仍可走备用或直接返回。选工具的降级结果是尝试另一端点或请用户澄清；工具成功后的降级结果是交付已有证据和工具摘要。Trace 的 `breaker_before`、`breaker_admitted`、`breaker_after` 记录状态变化，`probe` 标识探测，`network_attempted` 标识是否放行了有端点的网关调用，`degradation` 记录对应处理。端点以脱敏标识关联。多个服务进程各自计数，重启后从关闭状态开始。

### 固定回归与追踪

```bash
.venv/bin/python -m tools.eval_ops_agent
```

报告在 `~/.cache/aitc/ops-eval/latest.json`，上一份在 `previous.json`。每例通过需同时满足结论、必要证据和适用的路由约束。正确指出证据不足可以得分。归因指标只统计预先标记为证据不足的题，检查确定性原因字段及最终摘要中的无依据断言。本版模型摘要只能使用工具证据句。报告按场景记录分子、分母；仅比较冻结集指纹相同的两次运行。

`test/fixtures/ops_eval/cases.json` 固定问题、可用材料和故障条件，`rubric.json` 保存期望与评分断言。工具和模型只接触本例请求、指定的记录和产生的证据摘要。3 条现场题源于同一真实调查中的发送、采纳与缺证据问题；其余为带标签的工程边界样例。模型桩用于可重复的选工具、备用模型、摘要超时和继续查证测试。有可用真实模型时另跑 `.venv/bin/python -m tools.eval_ops_agent --live`；只使用标记为真实模型评测的自然语言案例，报告独立保存到 `live/`。未返回的 Token 用量记为未知。

每条响应的 `meta.trace.query_trace_id` 标识此次运维查询。步骤记录路口、使用的模型、工具参数、来源、耗时、失败阶段、可得的 Token 和摘要来源。历史配时批次及其决策 trace ID 是独立字段。配置 `LANGFUSE_PUBLIC_KEY`、`LANGFUSE_SECRET_KEY` 和项目的 `LANGFUSE_BASE_URL` 后，同一查询向 Langfuse 导出。评测可通过案例编号定位；原始 FLOW、整段日志和模型思维内容不进入导出。SDK 的本机接收验证见 `test/test_ops_eval.py`。

`meta.trace.model_usage` 只统计这次总控查询。 `calls` 计已进入模型调用的次数（含测试桩），`network_attempts` 计标记为发起网络请求的步骤，`skipped` 计在调用前被跳过的模型步骤。查明发送结果直接返回时三项及 Token 均为零。

输入、输出、总量按返回的 `usage` 分别合计。任一步缺少该字段，整轮对应值为 `null`。 `known_total_tokens` 只合计明确报告的总量，调用后全部缺失时也为 `null`。 `missing_usage` 是缺少总量的调用数。逐次用量见 `steps[].usage`。Langfuse 仅在模型步骤记用量，整轮放元数据，不能二次相加。SDK 同步导出异常标记为 `export_status=unavailable`，不影响业务结果。远端是否入库需要在接收端核对。

跨查询对账见 [模型调用明细与分时统计](model_usage.md)。按本轮查询 ID 过滤后，可逐步核对实际调用、超时、熔断和已知用量。

### 工程师排查耗时实验（待测）

使用同一冻结集中的两个难度相近且证据结构相同的题组 A/B。两名工程师都拿到相同版本的日志、代码和允许使用的工具。评分人先保存答案且对实验方式盲评。

| 人员 | 第一轮 | 第二轮 |
|---|---|---|
| 工程师甲 | 人工查题组 A | 智能体辅助查题组 B |
| 工程师乙 | 智能体辅助查题组 A | 人工查题组 B |

| 每题记录 | 计量方法 |
|---|---|
| 总用时 | 收到问题时开始，第一次提交可核验且通过评分的结论时结束，含等待、补问、核对和返工 |
| 质量 | 同一评分表核验路口、日期、批次、阶段秒数、来源和缺口；记录首交是否通过及返工次数 |
| 失败或超时 | 记录未完成、截止时已用时间和原因；另列完成数/分配数 |
| 系统耗时 | 从查询 Trace 单列，独立于工程师总用时 |

按题对照两种方式的总用时和通过情况，分别列出误归因与漏证据。人员不足时分批交叉分配新题，避免任何人重做已看过答案的题。达标阈值由业务方决定。

### 上报、跨日过车和单条 FLOW 查证

交警统一向 `/api/agent/query` 发送 JSON。以下请求通过同一个只读工具注册表执行，明确的提问可在模型关闭时使用。

| 请求示例 | 证据及时间含义 |
|---|---|
| `{"request_text":"1700035 最近一次上报是什么时候，上报了什么"}` | 从 DataHub 当前窗口与持久化记录按接收时间选最新一条，可加 `kind` 或北京时间 `date`、`time` 作为截止点。仅有旧原始日志时标明日志记录时间。响应列出实际查询的类型和来源。 |
| `{"intent":"query_latest_plan","cross_id":"1700035"}` | 当前结果仓中该口的方案和批次。结果仓只保留最新批次。 |
| `{"intent":"query_latest_send","cross_id":"1700035"}` | 可读 send 归档里最新的发送记录、时刻、方案及阶段秒数。现场执行另查回读。 |
| `{"intent":"query_flow_passages","all_roads":true,"date":"2026-12-08","time":"08:00"}` | 归档全部路口该分钟的过车数。限定区域或道路的请求须补充具体路口。 |
| `{"request_text":"2705194 2026-12-08 最后一分钟有哪些过车记录"}` | 按过车毫秒时间 `ts` 查这一分钟，包含起点，排除下一分钟起点。默认查当天和次日写入文件，可用 `archive_end` 指定写入日期上界。提供总条数、至多 50 条明细和至多 5 条跨日样例。材料不全时仅返回已核验数量。 |
| `{"intent":"query_flow_membership","cross_id":"2705194","batch_id":"00000000000000000000000000000003","date":"2026-12-09","observation_id":"2026-12-09_flow.txt#L1"}` | 先按路口和批次查决策，再关联接收标识或原始文件行号，回答该条 FLOW 是否计入决策流量输入。候选选择、最终绿时以及发送状态各自查对应记录。 |

`AITC_DIAGNOSTIC_LOG_DIR` 可指向单日目录或包含 `12.8`、`12.9` 的归档根。单日目录查询会明确报告缺失的相邻日。使用历史检测器编号关联路口时，优先读取归档的 `cross_info.json`，其余使用当前检测器映射；历史映射发生变化时应补同期配置。

新接收的 FLOW 在落盘、进入缓存前生成独立接收标识。决策 Trace 的 `flow_evidence` 按主窗口和短窗口记录实际聚合截止、窗长、计入数量和标识。每路口每窗口保留至多 4096 个标识，其余计入未标识数量。只有两个窗口均有完整明细才可证明某条未计入。旧批次只有车道秒级计数或方向汇总时，返回已知事实并列出缺口。原始车牌不进入查证摘要。

定向验收使用 `.venv/bin/python -m pytest -q test/test_ops_observation_queries.py`，原 60 题仍使用 `.venv/bin/python -m tools.eval_ops_agent`。

### FLOW 归档索引

**【本地可完成】** 用于反复查同一批已归档的 FLOW。保持 `/api/agent/query` 的请求参数和结果字段不变。只查一次时可直接读原文。需要索引时，在仓库根目录执行以下示例，归档路径按实际位置设置。

```bash
export AITC_DIAGNOSTIC_LOG_DIR=$HOME/projects/aitc-shared
export AITC_FLOW_INDEX_DIR="$HOME/.cache/aitc/flow-index"
.venv/bin/python -m tools.index_flow_archive --start 2026-12-08 --end 2026-12-09
```

日期按**文件日期**选取，包含首尾两天，省略 `--end` 则只处理首日。索引目录由宿主控制，建议放在仓库、原始归档及共享经验池之外，权限按内部数据管理。命令在独立目录临时建库，成功后按文件原子替换。缺文件、坏行或构建期间源文件变化时报告失败，继续处理其余日期，最终退出码非零。使用同一命令可重建。

查询进程沿用以上两个环境变量。未设置 `AITC_ARCHIVE_INDEX_DIR` 和 `AITC_FLOW_INDEX_DIR` 时保持原先的顺序扫描。每个原始文件对应一个 SQLite 库，保存文件版本、物理行号、字节位置、过车时间和符合格式的接收标识。检测器映射仍在取证时读取，车牌和原始报文不进入索引。服务只读索引，不在查询时创建或更新文件。

| 查询 | 定位方式 | 仍需原始证据 |
| --- | --- | --- |
| `query_flow_passages` | 按 `ts` 的左闭右开区间定位当天和次日文件内的行，按文件及原行号返回 | 回读原文、核对路口及日志记录时间，保留重复报文 |
| `query_flow_membership` | 按接收标识或指定文件行号定位 FLOW | 仍查决策 Trace，只有汇总时无法判断单条是否计入 |

在 `meta.trace.steps` 中查看每个文件的 `flow_lookup`，`date` 标识文件日期，`mode=index` 表示索引定位，`mode=scan` 表示扫描原文。关闭索引、SQLite 不可用、索引缺失或读失败、文件版本变化、单次超过 10,000 行或 16 MiB 时均可扫描原文。以上限制仅控制一次索引读取的内存开销。原文缺失时索引不能替代原文。单日取证目录不向外补查，即使另一日的索引已经存在。

```bash
.venv/bin/python -m unittest test.test_flow_archive_index test.test_ops_observation_queries
```

**【本地实现、生产验收】** 现场启用前对同一归档分别关闭和启用索引，对比响应的 `summary`、`data` 与追踪中的读取方式。另检查磁盘空间和并发耗时。此索引不接管最新上报、决策日志检索、算法回放、在线学习或下发。

## 统一归档目录与查证

**【本地可完成】** 先指定归档根目录或单日取证目录。执行下列命令可分别查看文件状态、为指定证据建立位置索引、再检查索引。按文件日期选择归档，跨日时加 `--end YYYY-MM-DD`。不写 `--kinds` 时，构建范围包含 FLOW、send、shadow 和 trace。

```bash
export AITC_DIAGNOSTIC_LOG_DIR=$HOME/projects/aitc-shared
export AITC_ARCHIVE_INDEX_DIR="$HOME/.cache/aitc/archives"
.venv/bin/python -m tools.index_traffic_archive --start 2026-11-25 --status
.venv/bin/python -m tools.index_traffic_archive --start 2026-11-25 --kinds send shadow trace
.venv/bin/python -m tools.index_traffic_archive --start 2026-11-25 --status
```

- `--status` 只读。EXTEND、QUEUE 和 STAGE 的 `file_only` 仅表示找到了文件。找不到源文件显示 `source_missing`，未建索引显示 `unindexed`，源文件变化显示 `stale`。同一个 server.log 可覆盖多日，位置条数按文件统计，不能按天累加。
- 新目录优先，原 `AITC_FLOW_INDEX_DIR` 仅作为 FLOW 兼容项。查询进程应使用相同的目录。只为已归档的文件建索引，索引目录应由可信宿主管理。各文件独立构建并原子替换。SQLite 索引只读，缺少索引、版本变化或读取失败时扫描原文。索引关闭时仍可正常查证。
- 发送与候选按路口定位，决策还按批次、时间窗口和已关联批次定位。原始顺序、重复行和证据位置均保留。无法确认归属的行计入 `unassigned`，继续交给原解析器，避免隐去坏行。其值不等于有效业务条数或错误条数。FLOW 坏行沿用原建库失败策略。
- `meta.trace.steps` 的 `archive_lookup` 记录材料种类和读取方式。只查发送时应只有一次 `kind=send`，不触发复算。追问原因才关联候选、决策和发送。执行 [本机会话示例](ops_memory_design.md#本机试用) 可验证两轮查证。发送记录不能证明信号机已经执行。

**【本地实现、生产验收】** 先在同一归档开关索引，逐条比对业务结果和材料缺口，再观察并发下的查询耗时和磁盘使用。此工具不在配时进程内建库，也不写入经验池。
