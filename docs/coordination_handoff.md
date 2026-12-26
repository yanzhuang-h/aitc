# 通州绿波与区域协调算法交接

本轮交付两个只读建议器及其离线对照结果。总控负责取数、计时、复核、冲突处理和记录。建议器只读取本批快照副本，只返回建议或跳过原因，不写结果仓、许可、配置或发送接口。

## 绿波任务

- 在 `control/synergy/green_wave.py` 的 `GreenWaveController.recommend` 上继续做单向走廊。保持阶段顺序、方案号、候选版本与原绿时，按登记的协调阶段、累计行程和合计间隔计算建议绿时、公共周期及相对首口的起绿偏移。
- 用 `examples/tongzhou_coordination/` 先跑通正常与缺反馈两个批次。再交一组含起绿时刻的离线回放，逐口列出原值与建议值、到达时是否在绿窗内、连续出发窗口和最长带宽。没有同源起绿时刻时，原带宽保留未知。样例中的行程和间隔只用于演示。
- 补测跨周期绿窗、无可行公共周期、阶段号或方案号不符和反馈到期。任一成员无法计算时，整条走廊返回 `skipped` 和具体原因。

## 区域任务

- 单独实现 `recommend(batch, scope, *, evaluated_at_ms)`。接入时由总控注入 `GreenWaveShadow(..., region=scope, region_controller=provider)`。登记对象为 `control.dispatch.scheduler.RegionScope`，包含区域编号、版本、成员编号元组、灯态有效秒数和启用标记。默认未注册。首轮仅用已采集的通州成员。
- 给出区域内上下游关系、输入变量、约束和优化目标，写清每项数据的来源、方向和时效。现有快照只含单口候选与反馈历史。若算法依赖路段排队、蓄车容量或流向映射，先列出缺少的字段及单位，用明确标注的合成数据测算法，真实输入缺项时返回 `skipped`。不能把路口溢出告警直接当成某条上游车道需要截流的依据。
- 提交原单口与建议结果的逐口对照、区域指标计算脚本、输入和参数版本，至少覆盖正常、缺测、上下游约束冲突和失效四类样例。总控侧已有双策略重叠用例，可复用 `test/test_strategy_dispatch.py` 的 `region_provider` 验证接入。

## 建议接口

两类建议器收到同批独立副本。时间戳 `captured_at_ms`、`evaluated_at_ms`、`observed_at_ms` 和 `valid_until_ms` 均为 Unix 毫秒。候选的 `valid_until_s` 和各阶段时长单位为秒。业务日按北京时间划分。

- `batch["roads"][road]` 含 `candidate_status`、`candidate`、`feedback`。候选的 `stages` 按原次序提供阶段号、放行方向、原绿时及上下限。若有 `max_total_green_s`，需遵守总纯绿上限。
- 两种返回均带 `batch_id`、`config_version` 和 `corridor_id` 或 `region_id`。跳过时传 `status="skipped"` 和 `reason`，可用 `road_id` 指明问题成员。正常返回 `status="recommended"`、`valid_until_ms` 及完整成员的 `roads`。有效期不得晚于任何成员候选或反馈失效的时刻。
- 区域只建议按原阶段次序调整纯绿秒数。以下为样例 B 口的单项结构，实际返回要覆盖全部登记成员。绿波另保留现有走廊结果字段。

```python
{
    "program": "2",
    "config_version": batch["roads"]["B"]["candidate"]["config_version"],
    "before": {"stage_greens_seconds": [41, 35]},
    "stage_greens_seconds": [41, 37],
}
```

## 联调验收

```bash
d=examples/tongzhou_coordination
.venv/bin/python -m tools.compare_green_wave --corridor "$d/corridor.json" \
  --arbitration "$d/arbitration.json" "$d/input.json"
.venv/bin/python -m unittest test.test_strategy_dispatch test.test_coordination_shadow \
  test.test_compare_green_wave test.integration.test_green_wave_shadow
```

正常样例的公共周期为 90 秒，B 口从 `[41, 35]` 对照至 `[41, 37]`。缺 B 口反馈时全组保留原链。另一个策略占用同一路口且两组都合格时，两组均退出。未通过校验、超时或异常的策略不占用路口，旧批结果不能递补。以同日同批同口的 `roads[road].choice` 核对唯一选择。区域接入后查看 `aitc.strategy_shadow`，仅看绿波时查看 `aitc.green_wave_shadow`。

联合验收用 `test_dual_strategy_conflict_or_incomplete_feedback_does_not_change_results_or_permits`。同一输入先关闭旁路留存基线，再接入真实绿波算法和区域测试桩。两组同时有效并覆盖同一批路口时应记录 `strategy_conflict`。缺灯态方案号时两组分别报告反馈缺项。两轮均逐口核对正式结果和发送许可与基线一致。区域测试桩只验证接口和仲裁，区域算法效果待单独验证。

实际旁路在逐口安全复核结束后、判断重叠冲突前统一复查时钟。到达有效期或批次截止点的建议退出对照，不会占用其他仍有效建议的路口。离线回放使用指定的 `as_of_ms`，不读取当前墙钟。正式结果与发送许可保持原链。

灯态同一时刻有矛盾记录、当前阶段无法唯一定位或指向零秒占位，均保留原链。若许可带平台时段，必须与候选方案号及有序阶段号一致。快照复制结束时已到截止点则跳过策略调用。

`safety` 按成员列出已查项目、缺规则原因和违规项。缺权威行人最小绿、冲突矩阵、黄灯和全红规则时，合格对照也只标 `partial`。走廊合计间隔不能拆成黄灯与全红。离线指标和只读建议均不能证明现场执行或通行改善。

## 走廊回放与日包交接

```bash
python -m tools.replay_tongzhou_corridors --data-root /srv/shared --date 2026-12-24 --start 10:00 --end 12:00
```

- 支持日期子目录内唯一的同名日包、直接指定压缩文件、已解包的日期目录、旧 M.D / MM.DD / logs_data 和单日取证目录。日包校验失败或来源冲突就停止。旧目录可传 `--cross-info`，未指定时 `mapping.source=repository_baseline`，仅用于对照。
- 日包按北京时间窗口和下游额外 150 秒取 `timeline.config_id`。只有相关区间内 `lib/cross_info.json` 内容一致才计算行程。外部映射不能覆盖日包。保留候选、策略各自的 `config_version` 和多批 JSON 顶层结构。旧版绿波读写接口启用外置配置后读取共享配置根下的 `lib/green_wave_corridors.json`。只读旁路仍由 `AITC_GREEN_WAVE_SHADOW_PATH` 指定。
- FLOW 导出副本继续清空车牌。满足原行程匹配条件的记录使用日内首次出现顺序生成 `AITC_TRAVEL_ID`，仅用于同包跨口匹配。日志清单标注 `day-ordinal-v1`。标识不能跨包关联，报告不输出标识。缺可用标识时查看 `travel_gap` 和 `files_checked.flow.unlinked_records`。
- SEND 只证明发送证据，不能代替协调前候选或设备起绿。候选、仲裁和独立设备或断面证据仍交给原 `compare_green_wave`、`compare_region` 入口。以 `test.test_coordination_handoff` 核对正常重叠、缺灯态、断面过期、蓄车冲突四批的跳过原因和逐口选择。春明西路平峰北向及对应断面继续待核。
