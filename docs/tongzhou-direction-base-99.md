# AITC 2.0 已实现内容汇总与 Codex 复核说明（最终版）

> **基线**：`main` = `93dc906`（2026-12-24 20:20 +08:00），本地与 `origin/main` 一致、工作区干净。
> **文档定位**：本文原为《通州方向底数扩到 99 路口：改动说明与审查要点》（#235 的交接稿）。按用户要求更新为 AITC 2.0 的整体实现汇总；保留原文件名，避免 `docs/tongzhou-production-check.md` 等既有链接失效。
> **阅读方式**：先看第 0 节结论和管理边界；第 1–2 节是固定配时主线，第 3 节保留并更新了原 #235 的全部复核要点，第 4 节是绿波/区域协调及两位评审提出的 #228/#229 修复，第 5 节是总控只读调查，第 6 节是验证总账，第 7 节列出仍需现场核实的事项，附录是 main 的合并索引。各专文与源码仍是细节依据。

## 0. 一页总览

- **固定配时独立运行，总控只读**。周期任务直接调用固定控制策略，不依赖模型；自然语言入口只能做只读调查和人工确认，不能直接改配时、发送或全局协调。绿波/区域协调目前是入仓后的只读对照旁路，推荐只写对照记录，不改结果仓、发送许可或信号机；是否采纳由主控侧的统一候选快照、调度、冲突仲裁、安全复核流程决定。
- **通州平台路口统一到 99 个、单路口粒度**。灰度、方向底数、候选生成均按路口生效，不再以 19/49 批次作为代码逻辑边界；批次表只用于核对路口与批次归属。
- **方向底数与相位语义（本次 Codex 初稿的核心）**。方向底数默认覆盖 99 个通州平台路口（回放专用 2702794 除外）；2702736 的 `RL/LL` 仅在该路口归一为东进口容量方向 `RTL`，使该路口重新可注册、可生成方案。详见第 3 节。
- **绿波与区域协调**：#186/#194/#204/#212/#223 已落地单向绿波建议、区域断面建议、同批离线对照、策略调度与冲突仲裁。评审后 #228 增加设备起绿时间与实际阶段反馈的一致性校验（证据冲突时不计算实况带宽）；#229 增加区域断面证据的严格类型校验。两者已修复、补测、转 Ready 并合入 main。
- **总控只读调查**：HTTP 与 MCP 两入口共用条件解析；明确请求直调只读工具，需要模型选工具/续查时用 LangChain `create_agent`，每轮调查最多 4 次工具调用；模型调用单独计量、失败保留已查结果；会话记忆只保存查证线索，每次重读证据。另有离线总控 Qwen/DeepSeek 评测与固定回归。
- **本地最终验证**：`test/` **1283 个通过**；`lib/data_ANS/tests` 242；`lib/control_functions/tests` 9；`lib/control_functions/global_processors/tests` 44；`compileall` 通过（2026-12-24 在当前 main 上实测）。**本地与回放结果不等于生产执行或交通效果**，待现场核实见第 7 节。

## 1. 固定配时主线（通州 99 路口）

### 1.1 路口清单、入口与灰度统一

- `lib/road_groups.py` 的 `TONGZHOU` 是唯一的通州平台路口清单（99 个）；`PLATFORM_PHASE_ROAD_IDS` 与之同源。`PLATFORM_PHASE_ROAD_IDS` 内的路口走同一条平台相位/时段链路；历史路口沿用各自原实现，不迁移。
- `lib/DQN_Select.py`：`DQN_select_platform = DQN_select_online`，平台路口统一从 `DQN_select_online` 进入。旧脚本的 `DQN_select_<7位编号>` 改为模块级 `__getattr__` **按需解析**到公共入口，不再在 import 时预生成别名；历史路口的独立实现（如 `DQN_select_1300068`）不变，未知编号抛 `AttributeError`。
- 灰度按单个路口：`tools/control_config_audit.py` 等工具用 `AITC_FLOW_ALLOCATOR_NEW_ROADS` 标记进入 new 的路口，`road_mode` 只看该路口是否在 `tongzhou - default_pilots - approved_new`；`AITC_FLOW_ALLOCATOR_PILOT_MODE`、`AITC_FLOW_ALLOCATOR_SHADOW_ENABLED` 等仍按原逻辑。`fine_turn` 不再有 `AITC_FINE_TURN_SCOPE` 收窄开关。
- `tools/control_config_audit.py`、`tools/backfill_experience.py` 的 `--group` 只保留 `all/historical/tongzhou`；`full_detail` 现在覆盖 99 个路口的 `runtime_input` 与 `flow_10min_lane_vectors`。
- 更早的历史路口、经验逻辑和原有默认号策略按原规则保留；未以“统一”为名重写它们。

### 1.2 平台时段表、方案与边界（以平台同步为准）

- Nacos 的 `crossScheduleConfig.json`（时刻→方案号）与 `crossPlanConfig.json`（方案内阶段→`stageTime`）由 `lib/nacos_config_sync.py` 同步，`lib/platform_timetable.py` 编译为 `controller_timetable.json` 快照：每路口每时段保存 `program`、`stage_numbers`、`phase_times`、`schedule_id`；坏时段留空，前一个方案不会延伸进来。
- `resolve_timetable` 每批按当前时刻取生效时段，用同路口同一阶段链及有序放行方向匹配配置；同一物理阶段链只借其已核准的上下限，不做无约束跨方案借时。方向冲突、阶段映射缺失、零秒位置不合法等返回缺项/有界回退，由安全门处理。
- 通州保留平台首段零秒（`leading_zero`）并在实际放行方向的观测/结果仓复核中跳过零秒占位（#1244d90/#209/#211）；零秒阶段不产生观测要求，也不接受反馈匹配。
- 配置为 `/road_info/validate`、`GET /road_info/{Cross_id}` 等提供读回；`tools/plan_consistency_check.py` 对拍平台方案与本地配置；`lib/plan_id_overrides.json` 登记人工指定方案号（#207 修复旧默认号失效时仍校验通州人工指定方案）。`lib/cross_info.json`、`lib/road_info.json` 以平台同步为准，两者有缺项时核对平台同步内容。

### 1.3 缺测、参考与发送安全边界

- 缺测判断按**已映射摄像机/受控车道**的逐车道 FLOW 证据。整进口静默、车道未映射、没有可观测的放行车道才算缺测；共放阶段分别检查两个进口。
- 整口/阶段缺测时有可核实参考就以参考为基准；部分缺测时基准绿时守住，只有真实排队、受控车道过车且下游可接车的方向才可在核准范围内调整。观测覆盖完整时，缺经验且有稳定反馈的阶段按受控流量分配参考总绿时，来源 `controller_period_flow_budget`。参考来自现场时段表，或经核实的历史执行效果；`flow_dispatch` 同时保留 `baseline_greens`、`checked_greens`、`mode`、`reason` 等字段。
- **缺参考、仅有下限、时段不匹配、参考与生效边界冲突 → 该路口本批 `withheld`，旧自适应方案也停止重发**；其他路口继续。`logs_data/server.log` 中按路口/批次查 `missing_approaches`、`unobservable_movements`、`mode` 与原因。`withheld` 只表示服务已暂停该路口方案，现场是否切回本地模式看信号机记录。
- 每时段可配置 `min_phase_times`、`max_total_green`、`phase_times`、`traffic_period: peak/off_peak`；微调、重复发送时都复核这些边界。发送前逐帧复核批次、到期时间与当时上下限（两套边界取交集）；进入 TCP 的发送还须现场回执，不能用 socket 写入证明执行。
- 人工调时统一走 `lib/floating_value.json`（可经 Nacos 下发）：匹配当前方案和时段、在边界内时该批 `mode: configured`、`configured_reason: floating_value`，`checked_greens` 为实发；不匹配/到期恢复参考原值。
- 缺测保护、参考来源与 `flow_dispatch` 字段的完整说明见 [通州生产配置与排查说明](tongzhou-production-check.md)。

### 1.4 经验、方向底数与观测、回放

- 车道级经验以 `lane_policy.py` 的车道类型/受控/容量资格为前提：1C 右转、3A 等不受控/未核验车道不计入容量经验；缺失或未核验的车道映射不生成/不借容量经验。#188、#231 修正了车道覆盖、阶段保底和跨方案借时等问题。
- 方向底数试点（#189）→ 冷启动保留合格方向经验（#230）→ 按车道覆盖查经验并扩围（#231）→ **默认通州 99 路口 + 相位语义归一（#235，第 3 节）**。高峰加时、平峰减时的 `phase_service` 规则和阈值见 [通州生产配置与排查说明](tongzhou-production-check.md)。
- 原始反馈解析区分“绿时”“控制执行”“饱和/排队语义”，不把 `queue=0` 当成必然空闲。经验池有回滚版本校验（#191）、补录/跨日迟到（#195/#201）、补档与发布保护（#205）、扩展车道 FLOW/QUEUE（#206）、历史经验隔离补训/回传/上线复核（#217）、可选历史补训与在用经验导出分离（#218）。
- 离线回放使用冻结输入（#208），发送器区分同批多客户端与重复发送（#198）；决策日志串起输入、配置、经验、候选选择、最终格式化方案与发送。`tools/replay_tongzhou_corridors.py` 可复放两条走廊；回放验证的是本地链路，不是现场执行。

## 2. 总控只读调查与运维能力

- **边界**：`/api/agent/query` 只接受总控只读意图。旧版模型工具路由不再注册全局协调、生成控制方案等操作；原有单口试算只保留专用入口。HTTP 查询入口 `agents/harness.py` 与 MCP 诊断工具 `agents/mcp_server.py` 共用 `agents/ops_routing.py` 的条件解析；等待模型不持有交通数据接收业务锁，模型装配失败只影响相应接口（HTTP 503），不阻塞周期配时和广播启动。
- **查证**：`agents/round_diagnosis.py` 用确定性 Python 函数处理轮次诊断；只问发送查发送记录，问原因按批次对照候选、入仓、发送。`datahub/learning_evidence.py` 分开核对日任务、经验版本与单批使用；`agents/ops_conversation.py` 的跟进沿用查证条件但每次重读证据。明确请求直调工具；需要模型选工具/续查时用 LangChain `create_agent`，宿主限定可用工具和参数，**每轮调查最多调用 4 次工具**；模型后续出错时保留已有结果，漏查/缺项显式报告（#220–#227、#232–#234）。
- **记忆与续查**：会话记忆、空闲整理、同批逐项续查、中断只补缺项、常驻开发实例与本机观测、跨会话续查、在线学习证据补问均有实现；本地存储与 Dreaming 见专文。会话记忆只保存“查什么/查过什么/还缺什么”，不替代对当前证据的读取。
- **模型与评测**：统一模型网关接 Qwen/DeepSeek/Mock/Disabled；仅模型调用处计量，不把检索/模板计入模型消耗；端点熔断；评测分总控规划、真实模型题组、服务边界评测与固定回归，#234 增加两组独立 Qwen 评测与跨轮限定时间继承；具体命令和判定见 [总控服务边界与评测](ops_services_evaluation.md)、[运维总控只读调查与人工确认](ops_investigation.md)、[总控查证与本地观测](ops_learning_monitor.md)、[总控会话记忆](ops_memory_design.md)、[总控只读诊断与回归](ops_round_diagnosis.md)。
- **人与系统的确认**：模型只输出建议/查证结果；确认接口只落实人工确认过的动作范围，范围外返回拒绝；不以自然语言推断修改配时。审计见 [框架复用审计与验证](framework_reuse_audit.md)、[工具与 MCP 契约复用审计](audit_tools_reuse.md)、[模型调用层复用审计](audit_model_reuse.md) 与 [Python 后端与基础设施复用审计](audit_backend_reuse.md)。

## 3. 方向底数 99 与 2702736 相位语义（原 #235 复核要点）

### 3.1 起点：Codex 已有的设计

- `lib/fine_turn_reference.py`：`uses_fine_turn(road)` 在 `fine_turn_roads()` 内、不是 `REPLAY_ONLY_ROADS`、且 `uses_live_flow_allocator(road)` 为真时启用；`approved_slot(...)` 只对存在获准方向经验的时段放行方向修正，未获准时给平台基准或参考。
- `lib/control_functions/global_processors/fine_turn.py`：按方案当前时段的阶段基准、方向底数、命中经验、容量/缺测/协调保护计算 `phase_candidate`，回写 `flow_dispatch` 及 `fine_turn` 证据。`phase_reference`、`above_minimum`、`matched_targets`、`stage_reasons` 可按顺序追溯；同一放行方向多阶段出现时保留原分段，整口缺测走当前有效底数。
- 时段表、平台调度、方案号、阶段顺序由 `lib/platform_timetable.py` 与 `lib/controller_timetable.py` 决定；方向经验只影响当前批次。

### 3.2 默认范围改为通州 99 路口

- 删除 `PILOT_ROADS`，`fine_turn_roads()` 直接返回 `TONGZHOU`；旧环境变量 `AITC_FINE_TURN_SCOPE` 不再收窄范围（读取处一并删除）。`uses_fine_turn` 仍保留三层约束：`REPLAY_ONLY_ROADS`（2702794 回放专用）、`uses_live_flow_allocator`（灰度/白名单仍按路口生效）、所属路口组。
- `tools/fine_turn_candidates.py` 使用 `fine_turn_roads()`，候选范围随之扩到全部通州平台路口；历史路口和非通州路口仍排除。
- `runtime/replay.py` 回放时清空 `REPLAY_ONLY_ROADS`，回放验证可覆盖 2702794，线上仍排除。

### 3.3 扩围暴露的根因：2702736 的逐路口相位语义归一

核对单明确：2702736 的阶段 10（平台标签 `RL`）是东左转；阶段 11（`LL`）是东左转＋东右转；阶段 5（`U`）是北单放＋东右转，东右转有单独信号灯。用当前 `lib/road_info.json`（`dfc1607`，12-20 同步）复现：

- `platform_additions` 启动注册时对 2702736 的每个方案调用 `phase_bounds`，在 `LL` 抛出 `unsupported platform phase: LL`，捕获后记入 `issues`，该路口不进入 `additions`，因此不在 `intersection_list`、检测器映射与平台流程里。**这是“2702736 不生成方案”的直接原因，不止是 fine_turn 没覆盖。**
- 另有多处运行/离线读者直接按 `cross_info["phase"]` 或 `road_info[*]["phase"]` 查 `PHASE_DIRECTION_MAP`，只改注册点会让其他路径继续出错。

**取舍**：不做全局标签重映射（`RL` 在 1300054/1300252 是真实右转/左右放行；`U` 被多数路口使用，不能改）。采用“逐路口登记 + 在配置副本上归一”：

- 新模块 `lib/data_ANS/platform_phase_semantics.py`
  - 唯一登记表 `PLATFORM_PHASE_ALIASES = {"2702736": {"RL": "RTL", "LL": "RTL"}}`，注释标注依据（2026-12-22 运维核对）。
  - `canonical_phase / canonical_program / canonical_programs / canonical_cross_config` 都返回新结构、不改原对象；对应路口无规则或无变化时返回原对象。
  - `RTL` 表示东进口容量方向（东左转）。2702736 的东右转车道是 1C，在 `lane_policy` 中属不受控、不能计入容量经验的方向，故两阶段容量语义均为 `("RTL",)`；原始平台标签仍保留在同步文件、方案号、阶段号与调度里，日志查询仍用平台标签。
- `offline_tools/offline_trainer/phase_definitions.py`（`lib/data_ANS/phase_definitions.py` 的源）新增 `"RTL": ("RTL",)`，共享映射与测试只做增量，不改已有标签。
- 调用点归一（仅列改了的位置）：
  - `lib/platform_registration.py`：`platform_additions` 对 `road_info[road]` 调 `canonical_programs` 后再检查方案与 `phase_bounds`。
  - `lib/platform_timetable.py`：`resolve_timetable` 入口归一 `programs`（即使 `timestamp is None` 也归一），读 `cross_info` 后 `canonical_cross_config`。
  - `phase_check.py`：`_load_road_info_config` 加载后对全部路口归一；`_road_info_plan_rules` 对传入单方案 `canonical_program`。
  - `lib/data_ANS/raw_feedback_normalizer.py`：`normalize_raw_feedback` 开头复制并按目标路口归一 `cross_info`（车流/绿灯证据归 `_direction_green_times` 用）。
  - `lib/data_ANS/flow_time_allocator.py`：`allocate_from_runtime_data` 对本题 `cross_config`/`cross_info` 归一；cold-start `observed_cycle_fallback` 的方案表也归一。
  - `lib/data_ANS/flow_allocator_shadow.py`：`full_detail` 记录的 `effective_cross_info` 用归一后的 `cross_config`（仅落盘，不改路由）。
  - `lib/movement_experience_timing.py`：`_cross_config_for_road` 平台分支返回归一后的 `cross_config`。
  - `lib/cycle_experience_timing.py`：`phase_map` 用归一后的 cross 配置。

**未改**：方案号、阶段号、时段边界、最小/最大绿、浮动值、协调走廊逻辑、发送前校验；`controller_timetable.json` 快照和平台同步文件格式。归一只针对 2702736，不影响其他路口的 `RL/U` 语义。

### 3.4 测试变化与本地验证

- `test/test_platform_phase_semantics.py`（新，6 个用例）：`RTL` 是已知容量方向；`RL/LL` 只对 2702736 归为 `RTL`，其他路口原样返回、源配置未被原地修改；用真实 `lib/cross_info.json`/`lib/road_info.json` 跑 `platform_additions` 对 99 个通州路口 `issues == {}`，2702736 检测器映射恢复；合成时段表经 `resolve_timetable` 得到 `["UD","U","RTL","UD","RTL"]` 及正确上下限；`process_flow_intersection` 缺测时走 fine_turn 参考模式并返回基准绿时、方案号 3，不再异常回退；`_road_info_plan_rules` 直接吃原始 road_info 也给出 5 个阶段规则；`_direction_green_times`、`_phase_active_directions` 读到 `RTL`。
- `test/test_fine_turn_pilot.py`：删除 `AITC_FINE_TURN_SCOPE` 的 pilot/tongzhou 分支；默认除回放专用 2702794 外 98 个通州路口启用；候选工具默认对 1700035 生成候选，历史 1300035 不生成。1700269 的“普通策略分时回退”用例改为 patch `flow_control.uses_fine_turn=False` 保留旧路径覆盖。
- 旧的非试点/普通路径用例（`test_controller_timetable`、`test_platform_timetable`、`test_skipped_controller_stage` 共 9 个断言）显式关闭 fine_turn 以保留原断言，不用行为更新掩盖旧路径回归。
- #235 当次本地验证：全量 `test/` **1269 个通过**（改动前 1263）；`lib/data_ANS/tests` 242、`lib/control_functions/tests` 9、`lib/control_functions/global_processors/tests` 44、`compileall` 通过。真实配置烟测：2702736 从 `issues["2702736"]="unsupported platform phase: LL"` 变为成功注册，`phase_bounds` 对方案 2–6 全部通过，原始 JSON 未改。
- 文档同步：`tools/README.md` 的“六口试点”改为通州 99 个路口；[通州生产配置与排查说明](tongzhou-production-check.md) 增补默认范围与 2702736 `RTL` 归一说明。
- **当前 main 最终实测**（含后续 #228/#229 后）：`test/` 1283 通过；子套件同上；`compileall` 通过。

### 3.5 生产验证边界（本地不能证明的事）

- 【本地可完成】代码、单测、真实配置解析、合成时段表的决策路径。
- 【需生产数据/上线验收】
  1. 12-15 16:29 之后到目前的 `server.log` 与启动配置：确认是否有 `暂不接入平台路口 2702736: unsupported platform phase: LL`（或等价 issues），以及是否在 12-15 16:30 左右收到新配置/重启。当前只能证明“当前配置 + 本版代码”下该原因成立。
  2. 上线后的 `logs_data/server.log`：`2702736` 出现 `timing_source: fine_turn` 或带 `flow_dispatch` 的记录；`flow_dispatch.reason` 不再出现 `invalid_fine_turn_basis`/`flow_program_not_verified`；发送日志方案号来自时段表。
  3. `controller_timetable.json` 快照里 2702736 的调度（本机无该路径文件），用来确认全天时段与 scheme 2–6 的匹配。
  4. 现场验收实际下发与交通效果；验收口径沿用飞书《AITC 运维与问题》，不在仓库另立清单。
- 已知待核对：`plan_id_overrides.json` 中 2702736 的静态默认 `program_id=0` 不在新方案集合 2–6 内。有生效时段时默认号取调度方案，不受影响；无时段/时段断档时按现有规则 `flow_program_not_verified` withheld（不会误发）。是否改默认或补时段由平台同步内容与运维确认，本 PR 不猜。

### 3.6 回滚与开关

- 回滚 #235：revert 该提交可回到“6 试点 + LL 不注册”的状态（2702736 仍不生成方案）；没有保留会静默收窄范围的开关。暂停某路口方向底数沿用现有路线：加入部署白名单反选（`uses_live_flow_allocator` 不满足）或回放专用集合，与 Codex 原设计一致。
- 灰度：`AITC_FLOW_ALLOCATOR_PILOT_MODE`/`AITC_FLOW_ALLOCATOR_PILOT_ROADS`、经验表白名单等仍控制是否产生在线候选；方向底数在这些条件满足的通州路口全部生效。默认仍是 shadow（`AITC_FLOW_ALLOCATOR_SHADOW_ENABLED` 按原逻辑），是否进入 new 发送按现网灰度流程，未在本 PR 自动开启。

## 4. 绿波与区域协调：只读建议、证据与评审修复

### 4.1 算法与安全接线

- **绿波**：`control/synergy/green_wave.py` 的 `GreenWaveController.recommend` 做单向走廊只读推荐。保持阶段顺序、方案号、候选版本与原绿时，按登记的协调阶段、累计行程与合计间隔计算建议绿时、公共周期及相对首口起绿偏移；任一成员缺反馈、无可行公共周期或阶段/方案不符则整条走廊 `skipped`。后续接入 `runtime/green_wave_shadow.py`，只在入仓后读同批快照异步建议。
- **区域**：`control/synergy/region.py` 的 `recommend(batch, scope, *, evaluated_at_ms)` 对登记区域做单瓶颈断面建议；默认未注册，接入时由主控注入 `GreenWaveShadow(..., region=scope, region_controller=provider)`。输入必须带来源、方向、单位与时效（断面上下游、阶段、排队、蓄车容量、服务率）；缺来源、跨批次、版本冲突或与快照已有断面值矛盾时，该断面不参与计算。
- **调度/仲裁/安全**：`control/dispatch/scheduler.py`、`control/dispatch/coordination_shadow.py`、`safety/coordination.py` 等保证：两策略同时有效且覆盖同一路口时 `strategy_conflict`、两组均退出；超时/未通过校验/异常不占用路口，旧批结果不能递补；灯态同一时刻矛盾、当前阶段无法唯一定位或指向零秒占位时保留原链；建议到期、候选到期或过了批次截止点就退出；缺权威行人最小绿/冲突矩阵/黄红灯规则只标 `partial`。**任何情况下正式结果与发送许可与不开旁路一致**（`test_strategy_dispatch`、`test_coordination_shadow`、`test/integration/test_green_wave_shadow.py`）。
- **离线工具**：`tools/compare_green_wave.py`、`tools/compare_region.py`；样例输入与离线命令见 [通州绿波输入样例](../examples/tongzhou_coordination/README.md)、[绿波/区域算法交接](coordination_handoff.md)。真实历史回放：#223 产出 [春明西路北行回放验收](../examples/tongzhou_coordination/chunming_replay.md) 和 [单瓶颈断面区域回放验收](../examples/tongzhou_coordination/region_bottleneck_replay.md)。所有合成数据只验证计算链。

### 4.2 评审 1：#228 设备起绿与实际阶段反馈一致性

- 修改 `tools/compare_green_wave.py`，新增执行证据校验（`--execution-evidence`，按 `batch_id` 索引），并新增 `test/test_corridor_device_evidence.py`（120 行）与 [chunming_replay.md](../examples/tongzhou_coordination/chunming_replay.md) 的补齐证据说明。
- 每批证据须有与快照一致的 `captured_at_ms`、登记的 `corridor_id`、`config_version` 和 `roads`；每口含 `source`、`program`、`stage_numbers`、`coordination_stage_no`、`stage_greens_seconds`、`cycle_seconds`、`observed_at_ms`、`green_start_ms`（同一设备时间基准 Unix 毫秒）。工具逐批核对执行方案号、有序阶段、时长、周期、观测时效，并在起绿时刻（含）至协调阶段绿时结束（不含）的窗口内核对同批实际阶段反馈。
- 评审反例：**协调阶段为 1、绿时 41 秒，起绿后第 14 秒反馈已是阶段 6，旧工具仍返回 `verified`**。现在窗口内上报其他阶段返回 `device_feedback_stage_conflict`，上报其他方案返回 `device_feedback_program_conflict`；两种冲突都让**实况原带宽留空**，不再给出 verified/带宽。已执行配时与候选不同、记录过期或缺成员也保留 `execution_evidence` 缺项和空原带宽；缺候选或同批实际反馈时策略仍按原规则整段跳过。
- 测试：`test/test_corridor_device_evidence.py` 覆盖该 41 秒阶段 1 / 14 秒阶段 6 的反例、程序冲突及缺证据等。

### 4.3 评审 2：#229 区域断面严格类型校验

- 修改 `tools/compare_region.py`，新增 `test/test_region_replay_evidence.py`（84 行）与 [region_bottleneck_replay.md](../examples/tongzhou_coordination/region_bottleneck_replay.md) 的说明。
- 旧实现直接比较字典，Python 中 `False == 0`、`True == 1`，布尔值可能被当成有效车辆数/速率参与计算。现在**快照内断面和独立断面证据的字段都做严格类型校验**：车辆数、服务率、时间戳要求 `int` 且排除 `bool`，拒绝 bool/float；字段非法返回 `link_evidence_invalid` 并指出来源与字段。无效断面不参与计算（不产生建议、不改变别的有效结论）；缺来源、跨批次、区域版本冲突或与已有断面值矛盾同样跳过该断面。
- 测试：`test/test_region_replay_evidence.py` 覆盖布尔冒充 0/1、浮点、非法时间戳等无效输入。

### 4.4 评审 3：2706149 春明西路配置核查

- 用户指出 2706149 当前平峰 3 号方案阶段仅 `LR、R`，无法匹配北向直行 `D`。本地 `lib/cross_info.json`：`phase = {1: LR, 5: U, 6: R, 7: D}`，`Cycle = [[1, 6]]`；`lib/road_info.json` 只有程序 `1`（阶段 `[LR, R]`，上下限 20–200s）；`time_schedule` 无 2706149 文件。
- 2026-12-15 10:00–12:00 生产决策 144 条均记录 3 号方案，阶段顺序 `1 → 6`、方向 `LR → R`；同期 5,526 条设备回传只出现阶段 1 和 6，且缺运行方案号与阶段起始时间。最新仓库配置虽登记阶段 7 为北向直行 D，但**平峰阶段链只有 1 和 6**；当日全天 1,727 条决策也只记录这条链。详情见上述两份回放验收文档。
- **结论：按可核实的历史记录，暂缓采用春明西路作为平峰北向绿波走廊，区域北向断面一并待核**；工具与算法仍保留，未因单一走廊缺数据而把不真实数据带入计算。需运维提供当前平峰 3 号方案的生效时间、阶段放行图和设备回读；确认有北向直行阶段后按同一批次复跑；若仍为 `LR → R`，改查其他时段或其他走廊。不要在没有真实阶段映射时直接改配置或把 LR/R 猜成 D。

## 5. 运行时与数据底座（背景，详见专文）

- `Server_AITC.py` → `runtime/application.py` 启动周期配时与 HTTP；`runtime/decision_pipeline.py` 负责每批输入→候选→协调→安全→格式化；`datahub/result_sender.py` 按发送许可选择报文；`runtime/replay.py`、`runtime/tracing.py`、`runtime/safety_audit.py` 支持离线回放、追踪与审计。
- 既有 2.0 底座（Phase 0–10 的历史验收见 [AITC 当前架构](v2_current_architecture.md) 折叠记录；勿当作现行周期策略）：统一契约 `control/schemas.py`、DataHub、专家接口、模型网关、确定性 safety、逐决策 tracing 等。**现行周期配时没有模型调用**，不要把历史 LangGraph/Planner/Reviewer 当成现行路径。
- 发布工程：`tools/release.py`、`tools/backfill.sh`、`tools/export_experience.sh` 等仅手工或明确发布流程触发；本轮修复、合并、文档改动**没有运行打包/发布/部署**。所有未提 PR 编号的细节以源码和专文为准。

## 6. 验证总账（2026-12-24，main `93dc906`）

| 检查 | 结果 |
| --- | --- |
| `PYTHONPATH=. .venv/bin/python -m unittest discover -s test -p 'test_*.py'` | **1283 OK** |
| `lib/data_ANS/tests` | 242 OK |
| `lib/control_functions/tests` | 9 OK |
| `lib/control_functions/global_processors/tests` | 44 OK |
| `.venv/bin/python -m compileall -q app datahub control agents models safety runtime infra test tools lib` | 通过 |
| git 状态 | `main`=`origin/main`=`93dc906`，工作区干净 |

- PR/合并：通过 GitHub REST（代理偶发 reset，脚本内有限重试）：#228 → `43a5a4a`；#229 → `93dc906`；#235 → `cfffdde`；#187 → `8765e6a`。合并前本地逐项测试；合并后本地 `git fetch` + `--ff-only` 同步，工作树内容与 squash 前一致。
- 这些是【本地可完成】验证：真实配置解析、固定配时决策路径、离线回放与合成测试。**不代表当前生产状态、发送成功、信号机实际执行或交通效果改善**。
- 没有为文档更新重新打包/部署；仓库未带入任何日志原始数据或生产凭据。测试数更新后的文档类改动无需生产验收。

## 7. 仍需生产/现场核实的事项

1. **2702736 不生成方案**（第 3.5 节）：需生产 `server.log` 与启动配置、调度快照、上线后的 `flow_dispatch`/发送回执和现场验收；本地只能证明当前代码+配置原因。
2. **2706149 春明西路北向**（第 4.4 节）：需平峰 3 号方案生效时间、阶段放行图与设备回读；当前暂停该走廊/断面，区域北向断面待核。同步核对 2706150/2706151 机动车放行阶段、行人最小绿及有效间隔（文档已列）。
3. **协调效果**：绿波/区域只读建议与离线回放不能证明现场执行或通行改善；区域真实断面还缺现行登记、可追溯的排队车辆数、蓄车容量、服务率及同批候选快照，缺项时保持 `skipped`/待验收。现场验收统一挂飞书《AITC 运维与问题》，不在仓库另立清单。
4. **2702736 默认方案**：`plan_id_overrides.json` 的静态 `0` 不在新方案 2–6 内，时段缺失时 withheld 不会误发；是否改默认或补时段交由平台同步内容与运维确认。
5. 旧生产版本/配置是否与本地 `lib/cross_info.json`、`lib/road_info.json` 一致，以当前同步内容和平台回读为准；没有现场证据前不修改默认业务规则。

## 附录 A：固定配时主线合并索引（first-parent，#187 之后至 #229）

```text
93dc906 支持通州区域单断面证据的独立回放 (#229)
43a5a4a 核验春明西路实况回放的设备执行证据 (#228)
6a0ce33 chore: 新文档与测试文件去掉可执行位
cfffdde fix: 通州方向底数覆盖99路口，并按运维核对归一2702736相位语义 (#235)
4a8685f 增强总控跨轮调查和限定时间继承，加入两组独立 Qwen 评测 (#234)
19e5a4f 隔离总控调查与周期控制，收紧只读权限并统一评测记录 (#233)
5eeacc9 总控以模型规划只读调查，确认后按证据执行并隔离数据访问 (#232)
a99ed40 通州配时按车道覆盖查经验，修复跨方案借时并支持底数扩围 (#231)
b6b446f 底数配时在冷启动周期不足时保留合格的同批方向经验 (#230)
f8fe333 总控按原顺序补查同批缺项，并核实回放所用配置 (#227)
8c9dd97 总控按同批续查，展示查证轨迹，限定单口学习归因并复核协调建议时效 (#226)
d5f2779 总控提示词独立维护，配时追问按需加载只读查证技能 (#225)
8b7716a 通州两条走廊离线回放与区域协调建议 (#223)
2a28265 总控按同一批次逐项查证，显式报告漏查并保留会话定位 (#224)
3fe769d 复用 LangChain 总控运行图，统一工具契约并保护诊断日志 (#222)
6f35c33 总控按批次加速经验查证，完善工具契约、会话续查与协调旁路校验 (#221)
a470a53 总控学习证据、记忆续查、本机观测与通州协调旁路安全复核 (#220)
38ae026 修复 Cython 产物的总控工具调用与 SQLite 降级兼容 (#219)
33c1b81 拆开可选历史补训、环境部署、停旧后启动和在用经验导出 (#218)
d5734da 单包交付通州历史经验隔离补训、回传与上线前复核 (#217)
ffcd582 常驻总控接入本机开发会话，复用身份绑定和存储校验 (#216)
017e1ca 总控多轮查证按候选选择批次，防止同分钟发送与决策错配 (#215)
3a3e317 总控按批次查证绿波只读建议，避免过车查询时长被截断 (#214)
dfc1607 同步通州 31 口配置，记录阶段与默认方案核对结果 (#213)
56a0d95 通州单向绿波接入每批只读对照，保留原配时与发送许可 (#212)
2dc1cc6 通州已验首段为 0 秒时，按实际放行方向复查结果仓旧帧 (#211)
5eadca3 整合只读总控、DataHub 查证、模型逐次计量与冻结回归 (#210)
1244d90 通州保留平台零秒首段，车流与灯态按实际放行阶段核验 (#209)
91c8d28 固定历史回放的通州输入，分开验证缺车道和补齐后的行为 (#208)
7e5355c 旧默认号失效时继续校验通州人工指定方案 (#207)
893793d 按配置接收扩展车道 FLOW 和 QUEUE，保留旧预测器输入格式 (#206)
68b7650 保护补档重扫与经验发布，修正 Fine_turn 超容量回落 (#205)
024cba6 校验绿波反馈方案与阶段，补齐单向走廊离线对照 (#204)
db37a20 用可关闭的响应流模拟模型 HTTP 错误，消除测试析构异常 (#203)
7706a47 更新通州已登记检测器绑定并隔离旧观测与发送许可 (#202)
4190e65 日更与补录按事件日补齐跨日迟到的过车和灯态 (#201)
398da20 总控按同批证据离线核对绿波、人工调整和区域冲突 (#200)
60c1c8b 绿波查询明确计算来源，区分演示分数与真实执行证据 (#199)
f0b0365 用匿名连接和广播编号区分同批多客户端与重复发送 (#198)
6d738f0 复用在线阶段匹配，按切换点预检无车流时的参考方案 (#197)
2e729ae 可选模型探测不再阻塞周期配时和广播启动 (#196)
bd47553 手工补录与日更共用日末检查，识别后补的同日样本 (#195)
934af77 为已合并的绿波策略接入同批离线对照和样例 (#194)
da502c4 移除未使用的 AgentScope 依赖与离线安装检查 (#193)
e5370f1 配置读取或解析失败时拒绝覆盖互联网路口映射 (#192)
0f0e92c 按前版范围校验经验回滚并恢复版本标识 (#191)
b1fb0f1 发送日志写盘失败时保留 TCP 订阅和后续帧 (#190)
8cf3c9d 通州六口试点按时段方向底数配时 (#189)
78122f9 修正通州车道映射与缺经验时的阶段保底 (#188)
```

- 此前与本轮相关的入口：`#187`（路口清单统一、灰度按路口、`DQN_select_<编号>` 按需解析），`#186`（绿波走廊离线策略与三路口回放），`#181`（修正通州缺流时段基准并同步 19 个路口配置），`#213`（同步通州 31 口配置）等。
- 细节优先级：代码与测试 > 本汇总 > 历史文档中的历史验收段落。发现不一致时以当前 main 的源码、测试和平台同步配置为准，不要引用历史架构图的旧 LangGraph/Planner 当现行行为。

## 附录 B：本次给 Codex 的复核顺序建议

1. 第 3 节（#235）：检查 `platform_phase_semantics.py` 的逐路口规则是否只覆盖 2702736、是否所有下游读 `PHASE_DIRECTION_MAP` 的路径都拿到归一配置，以及 `RL/LL→RTL` 的容量语义与 1C 不计容量的依据。
2. 第 4.2/4.3 节（#228/#229）：检查设备证据窗口边界（起绿含、结束不含）、冲突时带宽是否保持未知、严格类型校验是否覆盖快照与独立证据两条输入路径。
3. 第 4.4 节（2706149）：确认只暂缓走廊/断面、未改配时配置，待运维回读后按同批重跑。
4. 第 1、2、5 节：按主线抽查与 main 行为一致性；第 7 节是需要现场配合的清单，不在本地补猜。
