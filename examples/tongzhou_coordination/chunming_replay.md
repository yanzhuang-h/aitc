# 春明西路北行回放验收

路口顺序为 2706149 胡郎路、2706150 潞阳大街、2706151 北京小学东门过街。基线为 `f8fe333`。先在隔离环境里复核 2026 年 12 月 15 日北京时间 10:00–12:00 的归档。

```bash
${PYTHON:-.venv/bin/python} -B -m tools.replay_tongzhou_corridors \
  --data-root "$REPLAY_ROOT" --date 2026-12-15 --start 10:00 --end 12:00
```

| 走廊 | 两区间样本量及中位通行时间 | 同批取证 | 结果 |
| --- | --- | --- | --- |
| 春明西路 | 54 笔 / 27.8 秒，77 笔 / 61.0 秒 | 141 批三口都有下发，每口 140 批匹配诊断 | 三口的 141 个批次均缺同批候选快照和设备实际方案号。实况前后带宽留空。 |
| 宏安街 | 75 笔 / 25.4 秒，114 笔 / 16.0 秒 | 141 批三口都有下发，每口 140 批匹配诊断 | 缺同批候选与设备方案号，后两口在该时段各有 144 条未识别到稳定完整周期的诊断。 |

四类归档读取正常。六口共 1,683 条发送记录使用日志记录时间，现有发送和过车材料不能确认设备起绿。春明西路东门过街点的机动车放行阶段、行人最小通行时间及有效间隔待运维核对。

### 胡郎路口北向适用性复核

12 月 15 日 10:00–12:00，胡郎路口 `2706149` 的 144 条服务器决策均记录 3 号方案，阶段顺序 `1 → 6`，放行方向 `LR → R`。同期 5,526 条设备回传只出现阶段 1 和 6，均缺运行方案号和阶段起始时间。最新仓库配置虽登记阶段 7 为北向直行 `D`，现有阶段链仅包含 1 和 6。该日全天的 1,727 条决策同样只记录这条阶段链。

按已核实的历史记录，暂缓采用春明西路作为平峰北向绿波走廊，区域北向断面一并待核。请运维提供当前平峰 3 号方案的生效时间、阶段放行图和设备回读。确认有北向直行阶段后，按同一批次复跑。若该时段的方案仍为 `LR → R`，另行核对有北向直行阶段的时段或其他走廊。

## 补齐设备证据后回放

从主控导出协调前的同批 DataHub 快照。由运维复核设备执行，单独制作按 `batch_id` 索引的 JSON 文件。每批有与快照一致的 `captured_at_ms`、登记的 `corridor_id`、`config_version` 和 `roads`。每个路口包含以下信息。

| 字段 | 要求 |
| --- | --- |
| `source` | 经核对的设备记录编号或导出引用 |
| `program`、`stage_numbers`、`coordination_stage_no` | 设备实际程序、按顺序执行的阶段号及该方向的协调阶段号 |
| `stage_greens_seconds`、`cycle_seconds` | 实际各阶段纯绿及完整周期，单位均为秒 |
| `observed_at_ms`、`green_start_ms` | 同一设备时间基准的观测时间和协调阶段最近一次起绿时间，Unix 毫秒 |

```bash
${PYTHON:-.venv/bin/python} -B -m tools.compare_green_wave \
  --corridor "$CORRIDOR_FILE" --execution-evidence "$DEVICE_EVIDENCE_FILE" "$BATCH_FILE"
```

工具逐批核对执行方案号、有序阶段、时长、周期及观测时效，并在起绿时刻（含）至协调阶段绿时结束（不含）之间核对同批实际阶段反馈。窗口内上报其他阶段或方案时，分别返回 `device_feedback_stage_conflict` 或 `device_feedback_program_conflict`，实况原带宽留空。已执行配时与候选不同、记录过期或缺少成员时，也会保留 `execution_evidence` 缺项和空的原带宽。缺候选或同批实际反馈时，策略仍按现有规则整段跳过。

现有 A/B/C 合成样例在两条走廊标签下复现 90 秒公共周期、协调前 15 秒与建议 36 秒的带宽。合成绿时、间隔和行程时间只用于验证计算链。跨周期、无公用可行周期及反馈过期可用策略单测复验。

```bash
${PYTHON:-.venv/bin/python} -B -m unittest test.test_tongzhou_offline_replay \
  test.test_corridor_replay_evidence test.test_corridor_device_evidence test.unit.test_green_wave_strategy \
  test.test_region_dispatch test.test_strategy_dispatch
```
