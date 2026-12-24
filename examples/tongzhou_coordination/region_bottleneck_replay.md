# 单瓶颈断面区域回放验收

基线为 `f8fe333`。春明西路北向 `2706149 → 2706150` 保留为待核查断面。2026 年 12 月 15 日北京时间 10:00–12:00，按 `lib/cross_info.json` 的南进口检测器映射，两点有 54 笔顺序过车匹配，中位观测用时 27.8 秒。

同一时段，服务器中 `2706149` 的 144 条决策记录均使用平峰 3 号方案，阶段 `1 → 6` 的放行方向为 `LR → R`。2 个小时的 5,526 条设备阶段回传只有阶段 1 和 6，方案号和起始时间为空。配置表虽登记阶段 7 为北向直行 `D`，平峰阶段顺序只包含 1 和 6。过车匹配能辅助选线，区域回放还需确认北向直行对应的实际执行阶段。按当前可核实的平峰记录，暂缓采用此断面。请运维提供当日生效的方案、阶段放行图和设备回读，核实后再评估瓶颈。

## 输入来源

从总控导出同批 `CorridorInputs` 快照与登记的 `RegionScope` 配置。断面文件按 `batch_id` 索引。每项包含 `region_id`、`config_version`、`captured_at_ms`、现有接口的 `region_link`，以及 `sources`。每个来源引用应能定位到脱敏记录或已核对的配置版本。

| `sources` 键 | 对应 `region_link` 字段 | 实地证据 |
| --- | --- | --- |
| `topology` | `upstream`、`downstream`、两侧 `*_movement` | 平台或现场核对的上下游连接、受控进口及对应流向。本候选暂按两侧北向直行取证。 |
| `stages` | 两侧 `*_program`、`*_stage_no` | 当批设备实际方案及有序阶段。按放行方向选阶段，逐口核对；两个路口的同号阶段可能服务不同方向。 |
| `queue` | `queue_vehicles`、`observed_at_ms`、`valid_until_ms` | 该断面排队车辆数，单位辆，时间为 Unix 毫秒。使用能够核对计数及有效期的观测来源。 |
| `capacity` | `capacity_vehicles` | 现场核实该方向可用蓄车车辆数，单位辆。注明容量所用路段范围。 |
| `service_rates` | `upstream_vehicles_per_hour`、`downstream_vehicles_per_hour` | 按两侧实际放行流向标定，单位辆/小时，注明生效时段。 |

现有共享归档可核对过车方向和部分阶段诊断，未提供现行区域登记、能追溯至同一断面的排队车辆数、蓄车容量、服务率及可用的同批候选快照。取得数据前这条真实断面保留为待验收。

```bash
${PYTHON:-.venv/bin/python} -B -m tools.compare_region \
  --scope "$REGION_SCOPE_FILE" --snapshots "$BATCH_FILE" --link-evidence "$LINK_EVIDENCE_FILE"
```

本工具使用历史批次时间评估输入时效。可指定 `--elapsed-ms` 模拟调用延迟。缺来源、跨批次、区域版本冲突，或与快照已有断面值矛盾时，断面证据不参与计算。工具分别校验快照内断面和独立断面证据的字段类型。车辆数、服务率和时间戳要求整数，误传布尔值或小数时返回 `link_evidence_invalid`，同时指出来源及字段。

## 合成回归

```bash
${PYTHON:-.venv/bin/python} -B -m tools.compare_region
${PYTHON:-.venv/bin/python} -B -m unittest test.test_tongzhou_offline_replay \
  test.test_corridor_replay_evidence test.test_region_replay_evidence test.test_region_dispatch \
  test.test_strategy_dispatch
```

正常样例中 A 的绿时由 40/35 调到 32/43，B 由 41/35 调到 52/24，C 保持 42/35。合成模型每轮的流入服务量为 20 → 16 辆，排队消化量为 20.5 → 26 辆，超容量为 4 → 0 辆，剩余队列为 25.5 → 16 辆。原方案与建议均沿用阶段次序，保持各口总纯绿，零秒占位由既有校验覆盖。

缺测、过期、服务流向重复或蓄车约束冲突均跳过。联合测试覆盖两类有效建议冲突时保留原方案、区域缺断面证据时绿波仍能比较。该工具只输出离线结果。
