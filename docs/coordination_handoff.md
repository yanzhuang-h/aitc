# AITC 通州绿波与区域协调开发对接

同门继续在原目录维护建议器、指标和算法案例。提交前按下面命令核对单策略和联合仲裁。不需要为这轮改接口、部署模型、修改 Nacos 或接入现场设备。

**版本**　接口参考 `c27cf22`。样例为 38 号原包的六份合成 JSON，策略版本 `demo-v1`，固定在 `test/fixtures/coordination_38/`。旧包和原有 `examples/tongzhou_coordination/` 都保留。仓库只维护本文，外发副本另附合入 SHA。用 `git rev-parse HEAD` 确认复测版本。

## 1. 先跑一遍

本地推 GitHub 后按 `docs/CONTRIBUTING.md` 同步同一个 SHA。在测试机独立源码目录、项目 Python 3.11 环境、隔离数据根及私有回环下执行。两条 CLI 只读合成输入，分别输出一个策略的结果。第三条才包含联合仲裁和应用级对照。

```bash
D=test/fixtures/coordination_38
python -m tools.compare_green_wave --corridor "$D/corridor.json" "$D/snapshots.json"
python -m tools.compare_region --scope "$D/scope.json" --snapshots "$D/snapshots.json" --link-evidence "$D/links.json"
python -m unittest test.test_coordination_38 test.test_coordination_handoff \
  test.test_region_dispatch test.test_region_replay_evidence test.test_strategy_dispatch \
  test.test_coordination_shadow test.test_compare_green_wave \
  test.integration.test_green_wave_shadow test.integration.test_coordination_38
```

| 合成批次 | 绿波 reason | 区域 reason | 两策略一起时 A、B、C 各口的 choice |
|---|---|---|---|
| normal | green_band_found | storage_aware_adjustment | retain_original_path |
| missing_b | feedback_missing | feedback_missing | retain_original_path |
| expired | green_band_found | link_inputs_expired | compare_green_wave |
| conflict | green_band_found | storage_constraint_conflict | compare_green_wave |

最容易混淆的是两个冲突。normal 的两套建议都合格，成员重叠，仲裁给两组逐口记录 `strategy_conflict`。conflict 的断面容量降至 30 辆，区域算法先退出，绿波仍可对照。missing_b 缺 B 口灯态，expired 的断面恰好在采集时刻到期。四种情况都不替换正式配时。

**对照基线**　`f82df31` 在隔离测试机通过上述 9 个模块的 69 项测试。这个数量包含下列各层重叠验证，不含第 5 节的专家复核。追溯历史时保留 38 号原稿的测试口径。

| 入口 | 用到什么 | 核对什么 |
|---|---|---|
| `tools.compare_green_wave` / `tools.compare_region` | 各自的真实建议器 | 前者 `results` 为列表，后者按批次索引。无参区域 CLI 的 missing 是缺断面 |
| `test/test_coordination_handoff.py` | 两个真实建议器，原有 examples 与合成断面 | 原离线及调度入口一致 |
| `test/coordination_38.py` 和 `test/test_coordination_38.py` | 双方真实建议器，38 号快照、独立断面来源、原 examples 的合成发布和许可 | `pilot_batch(name)` 组装联合输入。对每批比较关闭两种建议器、仅绿波、仅区域和两者同时启用。锁定逐口选择、有效期、来源、版本和输入不变 |
| `test/integration/test_green_wave_shadow.py` | 应用实际聚合、配时、校验和入仓，真实绿波与区域测试桩 | 验证旁路故障、许可和记录，不用该桩评价区域算法 |
| `test/integration/test_coordination_38.py` | 同一双口应用夹具，在测试注入点用独立合成断面和真实区域算法替换桩 | 正常两组冲突、缺灯态方案号两组退出，关旁路和开双策略的正式入仓帧及许可相同 |

在四批离线对照中，关闭两策略时均保留原路径。只开绿波时，除 missing_b 外都选择 `compare_green_wave`。只开区域时，仅 normal 选择 `compare_region`。这两种选择均指影子记录。比较 JSON 时将窗口元组按数组对齐，保留字段类型、时序和成员顺序。

## 2. 分工与兼容接口

| 维护方 | 职责及稳定入口 |
|---|---|
| 绿波算法 | `control/synergy/green_wave.py` 的 `GreenWaveController().recommend(batch, corridor, *, evaluated_at_ms=None, replay_start_seconds=None)`。负责单向走廊行程、公共周期、起绿偏移和带宽 |
| 区域算法 | `control/synergy/region.py` 的 `RegionController().recommend(batch, scope, *, evaluated_at_ms)`。当前实现单瓶颈断面，负责上下游调节、约束与估算指标 |
| 平台取数与调度 | `datahub/coordination_input.py` 保存同批快照。周期入仓后，`runtime/green_wave_shadow.py` 读取副本。`control/dispatch/scheduler.py` 的 `SynergyScheduler.review_batch(batch, corridor, *, deadline_ms, decisions, finals, region=None, logger=None)` 分别调建议器 |
| 平台复核 | `safety/coordination.py` 的 `check_advice` 核对逐口候选、灯态、边界及许可。`control/dispatch/coordination_shadow.py` 的 `arbitrate_shadow` 处理有效期和重叠。平台负责授权、回放和证据裁剪 |
| 合作方 | 确认路口和物理方向、断面及设备反馈的来源、时效和单位。未核实的部分保留缺项 |

区域范围在 `control.dispatch.scheduler.RegionScope(region_id, config_version, members, max_feedback_age_seconds, enabled=False)` 登记，成员在 Python 里为元组，在 JSON 中为数组。走廊编号和区域编号不能相同。区域成员只能来自已采集范围。

当前运行旁路使用一条走廊，按 `AITC_GREEN_WAVE_SHADOW_PATH` 读取。可由平台在 `GreenWaveShadow(corridor, stream, interval_seconds, region=scope, region_controller=provider)` 注入区域，默认装配没有注入，DataHub 也不会自动生成 `region_link`。本轮只在隔离测试中注入，未增加现场采集或运行开关。

**读记录**　按北京时间业务日、同批同口的 `roads[road].choice` 看最终对照选择。只有 `aitc.strategy_shadow` 包含两组联合结果。旧的 `aitc.green_wave_shadow` 只保留走廊信息，区域被选时也会将相应路口显示为保留原路径。不能从旧记录推断区域没有建议。正式发布、逐帧许可、发送和设备执行各需独立证据。

## 3. 数据和时效

每次调用一个批次。离线入口可接收单快照或 `{"样例名": 快照, ...}`，按内部 `batch_id` 关联。不得复用上一批建议。

| 层级 | 约定 |
|---|---|
| 时间 | `captured_at_ms`、`evaluated_at_ms`、`observed_at_ms`、`received_at_ms`、`valid_until_ms`、`deadline_ms` 均为 Unix 毫秒。`candidate.valid_until_s` 为 Unix 秒。策略时段按北京时间，起点含、终点不含 |
| 逐口快照 | `roads[id]` 提供 `candidate_status`、`candidate`、`feedback`。缺项保留真实状态。候选含 `program`、`config_version`、`mode`、`valid_until_s`、`max_total_green_s`、`stages` |
| 阶段 | 每段有 `stage_no`、`phase`、`green_s`、`min_green_s`、`max_green_s`。绿时单位秒。`stage_index` 为从零开始的位置。阶段号按实际编号唯一匹配。保留原顺序和首段已锁定的零秒占位，不把它当当前放行阶段 |
| 灯态 | `feedback.status`、`feedback.history[]`。每条有 `observed_at_ms`、`stage_no`、`program`。缺测、到期、同刻矛盾或无法唯一定位时按现有原因跳过或由平台拒绝 |
| 版本 | 日包 `config_id`、走廊或区域策略 `config_version`、逐口候选 `config_version` 各自保留。建议的顶层匹配策略版本，每口匹配该口候选版本 |
| 建议 | 两类返回均带 `batch_id`、`corridor_id` 或 `region_id`、策略版本、`status`、`reason` 和 `valid_until_ms`。跳过用 `skipped`，可带 `road_id`。成功用 `recommended`，`roads` 须含全部成员，每口保留 `program`、候选版本、`before.stage_greens_seconds` 和 `stage_greens_seconds` |

取候选、灯态、适用时段或断面中最早的失效时间。到期即退出。复制完成时已到截止点则不调用策略，逐口复核后再读时钟剔除已失效建议。离线使用 `as_of_ms`。缺权威行人最小绿、冲突矩阵、黄灯和全红规则时，`safety` 仍为 `partial`，不能据此认定已完全校验。

## 4. 调算法时核对哪些数

**绿波**　`corridor.json` 含协调阶段、方向、累计行程秒数、合计间隔秒数和启用时段。首口行程为零，后续递增。不能将合计间隔拆成没有来源的黄灯和全红。

normal 的 A、B、C 累计行程分别为 0、25、55 秒。建议公共周期 90 秒，建议带宽 36 秒，原带宽未知。

| 口 | 原绿时（秒） | 绿波建议（秒） | 相对首口起绿（秒） | 区域建议（秒） |
|---|---|---|---|---|
| A | 40 / 35 | 40 / 35 | 0 | 32 / 43 |
| B | 41 / 35 | 41 / 37 | 20 | 52 / 24 |
| C | 42 / 35 | 42 / 33 | 50 | 42 / 35 |

保留 `common_cycle_seconds`、`departure_windows_seconds`、`bandwidth_seconds`、`before_bandwidth_seconds` 和逐口 `green_start_seconds`、`green_windows_seconds`、`arrival_light`。单走廊可用 `--execution-evidence` 提供同批设备方案、阶段序列、绿秒、周期、起绿时刻、采集时刻和来源，与模拟 `--replay-starts` 互斥。后者采用同一原点的相对秒数。

**区域**　按 `scope.json` 登记范围。`links.json` 按 `batch_id` 索引，含 `region_id`、策略 `config_version`、`captured_at_ms`、`region_link` 和 `sources`。用 `tools.compare_region.replay_region` 核对独立来源，保留 `link_evidence` 与 `metrics.before/after`。快照内嵌断面不能替代独立来源。单口告警不能推出上游该截流的车道。

- `sources` 逐项提供 `topology`、`stages`、`queue`、`capacity`、`service_rates`。样例的 synthetic 标记仅用于合成数据。来源缺项时查 `link_source_missing`，断面与快照冲突时查 `link_evidence_conflicting`。
- `upstream/downstream` 是成员编号。两端各有 `*_program`、`*_stage_no`、`*_movement`。方向无法唯一确定时查 `link_movement_mismatch`。排队和容量为辆，两端 `*_vehicles_per_hour` 为辆/小时。禁止用布尔或截断小数冒充整数，不用零填补缺失。
- normal 的 A→B 排队 26 辆，容量 42 辆，上下游服务率都是每小时 1800 辆。剩余 16 辆，对应入口上限 32 秒。区域建议前后每口总纯绿保持不变，估算超出蓄车容量的车数由 4 降至 0。

## 5. 专家复核只看授权事实

同门提供最小事实、待核对说法及预期判定。平台用真实建议器生成合成影子记录，再核对 `review-cases.json` 的六条人工标注。复核样例仅用于离线评分，不能作为 HTTP 或 MCP 请求。配套复核模块合入后运行以下专项。

```bash
python -m unittest test.test_ops_coordination_review
```

| ID | 待核对的说法 | 判定 | 理由 |
|---|---|---|---|
| gw1 | 建议公共周期 90 秒 | consistent | 绿波建议可核实 |
| gw2 | 带宽提高 36 秒 | insufficient | 原带宽未知 |
| gw3 | 仲裁选择绿波对照 | conflict | 两组重叠，保留原路径 |
| rg1 | 估算超容量车数从 4 降至 0 | consistent | 估算指标可核实 |
| rg2 | 现场实测溢出消除 | insufficient | 缺设备观测 |
| rg3 | 仲裁选择区域对照 | conflict | 两组重叠，保留原路径 |

`agents/ops_coordination_review.py` 只离线使用 `ShadowGrant`、`shadow_task(grant, *, subject, event, claim)` 和 `shadow_verdict(task)`。宿主核对主体、来源、整组授权、批次、版本、证据引用和截止，再裁剪出不可变的 `ReviewTask`。错误关联或越权直接拒绝。专家不再取数，不调模型或工具，不修改主答和业务结果。

运行时不启用协调专家。已有单口复核仍受原开关和确认权限约束。区域工具白名单为空，不能借用绿波工具。独立 MCP 仍仅提供已授权单口的 `query_latest_plan` 业务查询。

## 6. 后续提交与回退

1. **同门**　两种建议器分开提交，带算法 SHA、输入和参数版本、预期变化、逐口实测、失败和跳过项。绿波补充跨周期绿窗、不可行公共周期和同源起绿对照。区域补充不同瓶颈、来源缺项与上下游限制冲突样例。新增样例另存，保持 38 号可重放。
2. **共同接口**　保留旧导入、两个 `recommend`、字段、单位、理由码、开关及多批格式。`region.py` 引用 `green_wave.py` 的 `_nonnegative_integer`、`_read_timing`、`stage_number`，`safety/coordination.py` 引用 `_windows` 和 `stage_number`。变更前双方先核对旧新样例、影响、兼容期与回退方案，共用函数提取单独提 PR。
3. **回退**　保留原算法、原旁路和单口发布链。若结果不符，先留存同批输入与两份输出，按相同算法 SHA 复验。撤销对应测试或复核 PR 即可，不需要停交通服务、改配置或放宽校验。
4. **待现场核对**　春明西路平峰北向阶段与清空、分段行程、同批协调前候选、完整灯态与独立设备起绿。区域另需断面方向、容量、排队、服务率及来源时效。先交一批可对齐记录，保留缺证项。影子建议不能证明设备执行或交通改善。

## 7. 走廊回放与日包交接

```bash
python -m tools.replay_tongzhou_corridors --data-root /srv/shared --date 2026-12-24 --start 10:00 --end 12:00
```

- 支持日期子目录内唯一的同名日包、直接指定压缩文件、已解包的日期目录、旧 M.D / MM.DD / logs_data 和单日取证目录。日包校验失败或来源冲突就停止。旧目录可传 `--cross-info`，未指定时 `mapping.source=repository_baseline`，仅用于对照。
- 日包按北京时间窗口和下游额外 150 秒取 `timeline.config_id`。只有相关区间内 `lib/cross_info.json` 内容一致才计算行程。外部映射不能覆盖日包。保留候选、策略各自的 `config_version` 和多批 JSON 顶层结构。旧版绿波读写接口启用外置配置后读取共享配置根下的 `lib/green_wave_corridors.json`。只读旁路仍由 `AITC_GREEN_WAVE_SHADOW_PATH` 指定。
- FLOW 导出副本继续清空车牌。满足原行程匹配条件的记录使用日内首次出现顺序生成 `AITC_TRAVEL_ID`，仅用于同包跨口匹配。日志清单标注 `day-ordinal-v1`。标识不能跨包关联，报告不输出标识。缺可用标识时查看 `travel_gap` 和 `files_checked.flow.unlinked_records`。
- SEND 只证明发送证据，不能代替协调前候选或设备起绿。候选、仲裁和独立设备或断面证据仍交给原 `compare_green_wave`、`compare_region` 入口。以 `test.test_coordination_handoff` 核对正常重叠、缺灯态、断面过期、蓄车冲突四批的跳过原因和逐口选择。春明西路平峰北向及对应断面继续待核。
