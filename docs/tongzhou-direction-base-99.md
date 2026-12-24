# 通州方向底数扩到 99 路口：改动说明与审查要点

本文用于交接给 Codex 复核。改动建立在 #231（方向底数试点）之上：沿用其时段身份、方向经验、缺测守底数和 `fine_turn` 日志，不改变配时决策的目标与优先级；按用户要求把范围从 6 个试点路口扩到通州全部平台路口，并修掉扩围时暴露的相位语义问题。

## 1. 起点：Codex 已有的设计

- `lib/fine_turn_reference.py`
  - `uses_fine_turn(road)`：在 `fine_turn_roads()` 内、不是 `REPLAY_ONLY_ROADS`、且 `uses_live_flow_allocator(road)` 为真时才启用。
  - `approved_slot(...)`：只对存在获准方向经验的时段放行方向修正；未获准时给平台基准或参考。
- `lib/control_functions/global_processors/fine_turn.py`：按方案当前时段的阶段基准、方向底数、命中经验、容量/缺测/协调保护计算 `phase_candidate`，回写 `flow_dispatch` 及 `fine_turn` 证据。
- 时段表、平台调度、方案号和阶段顺序由 `lib/platform_timetable.py` 与 `lib/controller_timetable.py` 决定，方向经验只影响当前批次。
- 原先 `fine_turn_roads()` 默认返回 `PILOT_ROADS`（6 个路口），仅当部署设置 `AITC_FINE_TURN_SCOPE=tongzhou` 才返回 `TONGZHOU`。

## 2. 这次做的两件事

### 2.1 默认范围改为通州 99 路口

- 删除 `PILOT_ROADS`，`fine_turn_roads()` 直接返回 `TONGZHOU`。
- `uses_fine_turn` 仍保留三层约束：`REPLAY_ONLY_ROADS`（2702794 回放专用）、`uses_live_flow_allocator`（灰度/白名单仍按路口生效）、所属路口组。旧环境变量 `AITC_FINE_TURN_SCOPE` 不再收窄范围（保留读取处的代码删除，不保留开关）。
- `tools/fine_turn_candidates.py` 使用 `fine_turn_roads()`，所以候选生成范围随之扩到全部通州平台路口；历史路口和非通州路口仍排除。
- `runtime/replay.py` 仍会把回放用的 `REPLAY_ONLY_ROADS` 清空，回放验证可覆盖 2702794，线上仍排除。

### 2.2 逐路口相位语义归一（扩围暴露的根因）

核对单明确：2702736 的阶段 10（平台标签 `RL`）是东左转；阶段 11（`LL`）是东左转 + 东右转；阶段 5（`U`）是北单放 + 东右转，东右转有单独信号灯。当前共享字典 `PHASE_DIRECTION_MAP` 里没有 `LL`，也没有把 `RL` 解释成东左转。用当前 `lib/road_info.json`（`dfc1607`，12-20 同步）可以复现：

- `platform_additions` 在启动注册阶段对 2702736 的每个方案调用 `phase_bounds`，在 `LL` 抛出 `unsupported platform phase: LL`，捕获后记入 `issues`，该路口不进入 `additions`，于是不在 `intersection_list`、检测器映射与平台流程里。这解释“2702736 不生成方案”；不止是 fine_turn 没覆盖。
- 另有多处运行/离线读者直接按 `cross_info["phase"]` 或 `road_info[*]["phase"]` 查 `PHASE_DIRECTION_MAP`，只改注册点会让另外几条路径继续出错。

**取舍**：不做全局标签重映射（`RL` 在 1300054/1300252 是真实右左放行；`U` 被多数路口使用，不能改）。采用“逐路口登记 + 在配置副本上归一”的方式：

- 新模块 `lib/data_ANS/platform_phase_semantics.py`
  - 唯一登记表 `PLATFORM_PHASE_ALIASES = {"2702736": {"RL": "RTL", "LL": "RTL"}}`；依据写在注释里（2026-12-22 运维核对）。
  - `canonical_phase / canonical_program / canonical_programs / canonical_cross_config` 都返回新结构、不改原对象；对应路口没有规则或内容无变化时返回原对象。
  - `RTL` 表示东进口容量方向（东左转）。2702736 的东右转车道是 1C，`lane_policy` 中属不受控、不能计入容量经验的方向，故两阶段容量语义均为 `("RTL",)`；原始平台标签仍保留在同步文件、方案号、阶段号与调度里，日志查询仍用平台标签。
- `offline_tools/offline_trainer/phase_definitions.py`（`lib/data_ANS/phase_definitions.py` 的源）新增 `"RTL": ("RTL",)`。共享映射与测试只做增量，不改任何已有标签。
- 调用点归一（仅列改了的位置）：
  - `lib/platform_registration.py`：`platform_additions` 对 `road_info[road]` 调 `canonical_programs` 后再检查方案与 `phase_bounds`。
  - `lib/platform_timetable.py`：`resolve_timetable` 入口对 `programs` 归一（即使 `timestamp is None` 也归一，确保非调度返回也一致）；读 `cross_info` 后 `canonical_cross_config`。
  - `phase_check.py`：`_load_road_info_config` 加载后对全部路口归一；`_road_info_plan_rules` 对传入单方案 `canonical_program`。
  - `lib/data_ANS/raw_feedback_normalizer.py`：`normalize_raw_feedback` 开头复制并按目标路口归一 `cross_info`（车流/绿灯证据归 `_direction_green_times` 用）。
  - `lib/data_ANS/flow_time_allocator.py`：`allocate_from_runtime_data` 对本题 `cross_config`/`cross_info` 归一；cold-start `observed_cycle_fallback` 的方案表也归一。
  - `lib/data_ANS/flow_allocator_shadow.py`：`full_detail` 记录的 `effective_cross_info` 用归一后的 `cross_config`（仅落盘，不改路由）。
  - `lib/movement_experience_timing.py`：`_cross_config_for_road` 平台分支返回归一后的 `cross_config`。
  - `lib/cycle_experience_timing.py`：`phase_map` 用归一后的 cross 配置。

**未改**：方案号、阶段号、时段边界、最小/最大绿、浮动值、协调走廊逻辑、发送前校验；`controller_timetable.json` 快照和平台同步文件格式。

## 3. 测试改动与新增

- `test/test_platform_phase_semantics.py`（新，6 个用例）
  - `RTL` 是已知容量方向；`RL/LL` 只对 2702736 归为 `RTL`，其他路口原样返回、源配置未被原地修改。
  - 用真实 `lib/cross_info.json`/`lib/road_info.json`：`platform_additions` 对 99 个通州路口全部 `issues == {}`，2702736 检测器映射恢复。
  - 2702736 合成时段表经 `resolve_timetable` 得到 `["UD","U","RTL","UD","RTL"]` 及正确上下限；`process_flow_intersection` 在缺测情况下走 fine_turn 的参考模式并返回基准绿时与方案号 3，不再异常回退。
  - `_road_info_plan_rules` 直接吃原始 road_info 也能给出 5 个阶段规则；`_direction_green_times`、`_phase_active_directions` 读到 `RTL` 容量方向。
- `test/test_fine_turn_pilot.py`
  - 删除 `AITC_FINE_TURN_SCOPE` 的 pilot/tongzhou 分支；默认下除回放专用 2702794 外 98 个通州路口启用；候选工具默认对 1700035 生成候选、历史 1300035 仍不生成。
  - 1700269 的“普通策略分时回退”用例改为 patch `flow_control.uses_fine_turn` 为 False，保留对旧路径的覆盖。
- 旧的非试点/普通路径用例（`test_controller_timetable`、`test_platform_timetable`、`test_skipped_controller_stage` 共 9 个断言）用同一方式显式关闭 fine_turn，保留原有断言，避免用行为更新掩盖旧路径回归。

## 4. 本地验证结果

- 全量测试命令：`.venv/bin/python -m unittest discover -s test -p 'test_*.py'` → **1269 个通过**（改动前 1263；新增 `test_platform_phase_semantics` 6 个）。
- `lib/data_ANS/tests`：242 通过；`lib/control_functions/tests`：9 通过；`lib/control_functions/global_processors/tests`：44 通过；`compileall` 通过。
- 工具文档与运维排查说明同步：`tools/README.md` 的“六口试点”改为“通州 99 个路口”；`docs/tongzhou-production-check.md` 增补默认范围与 2702736 `RTL` 归一说明。
- 真实配置烟测：`platform_additions` 对 2702736 从 `issues["2702736"]="unsupported platform phase: LL"` 变为成功注册；`phase_bounds` 对方案 2–6 全部通过；raw json 未改。

## 5. 生产验证边界（本地不能证明的事）

- 【本地可完成】以上代码、单测、真实配置解析、合成时段表的决策路径。
- 【需生产数据/上线验收】
  1. 12-15 16:29 之后到目前的生产 `server.log` 和启动配置：确认是否有 `暂不接入平台路口 2702736: unsupported platform phase: LL`（或等价的 issues 记录），以及是否在 12-15 16:30 左右收到新配置/重启；当前只能证明“当前配置 + 本版代码”下该原因确实成立。
  2. 上线后的 `logs_data/server.log`：`2702736` 出现 `timing_source: fine_turn` 或带 `flow_dispatch` 的记录；`flow_dispatch.reason` 不再出现 `invalid_fine_turn_basis`/`flow_program_not_verified`；发送日志方案号来自时段表。
  3. `controller_timetable.json` 快照里 2702736 的调度（本机无该路径文件），用来确认全天时段与 scheme 2–6 的匹配。
  4. 现场对 2702736 验收实际下发及交通效果；验收口径沿用飞书《AITC 运维与问题》清单，不在仓库另立清单。
- 已知待核对：`plan_id_overrides.json` 中 2702736 的静态默认 `program_id=0` 不在新方案集合 2–6 内。有生效时段时默认号取调度方案，不受影响；无时段/时段断档时按现有规则 `flow_program_not_verified` withheld（不会误发）。是否需要改默认或补时段由平台同步内容与运维确认，本 PR 不猜。

## 6. 回滚与开关

- 回滚：revert 本 PR 提交即可回到“6 试点 + LL 不注册”的原状（2702736 仍不生成方案）；没有保留会静默收窄范围的环境变量开关。若要暂停某路口的方向底数，当前沿用现有路线：把它加入部署白名单的反选（`uses_live_flow_allocator` 不满足）或回放专用集合，与 Codex 原设计一致。
- 灰度：`AITC_FLOW_ALLOCATOR_PILOT_MODE`/`AITC_FLOW_ALLOCATOR_PILOT_ROADS`、经验表白名单等控制是否产生在线候选；方向底数在这些条件满足的通州路口全部生效。默认仍是 shadow（`AITC_FLOW_ALLOCATOR_SHADOW_ENABLED` 等按原逻辑），是否进入 new 发送按现网灰度流程，不在本 PR 自动开启。
