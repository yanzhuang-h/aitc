# 两口同源起绿及跨周期回放

这是独立的合成样例，基点为 `3cf9a06`，走廊版本为 `wave-device-wrap-v1`。候选版本、时钟和设备来源分别记录在三份 JSON 中。下游 B 的协调阶段是阶段 3，位于从零开始的第 1 个位置。行程为 12 秒，合计清空间隔为每口 10 秒，建议到达提前量为 16 秒。

```bash
D=examples/tongzhou_coordination/green_wave_device_wrap
python -m tools.compare_green_wave --corridor "$D/corridor.json" \
  --execution-evidence "$D/execution.json" "$D/snapshot.json"
python -m unittest test.test_green_wave_device_wrap
```

| 路口 | 协调前绿时（秒） | 建议绿时（秒） | 原起绿 → 建议起绿（相对首口，秒） | 首口随绿出发后预计到达灯态 |
| --- | --- | --- | --- | --- |
| A | 35 / 35 | 35 / 35 | 0 → 0 | 绿窗内 |
| B | 32 / 38 | 32 / 38 | 30 → 76 | 绿窗外 → 绿窗内 |

共同周期为 80 秒。B 的建议窗口跨周期，拆成 `[76,80)` 和 `[0,34)`。从 A 出发的连续遇绿窗口由 `[18,35)` 变为 `[0,22)`，合成带宽为 17 → 22 秒。移除独立设备证据时，原带宽为空，建议带宽仍为 22 秒。若锁定 A 的周期为 80 秒、B 为 95 秒，返回 `no_common_cycle`。

给专家复核的最少事实为样例批次号、策略与候选版本、原带宽、建议带宽和证据状态。带同源合成证据时，“本合成例的理论带宽增加 5 秒”预期为 `consistent`；原带宽为空时，同一句预期为 `insufficient`。

实况仍需一批带三口协调前候选、实际方案、完整灯态与独立起绿的同源记录。春明西路平峰还需核实胡郎路北向阶段、清空时间和分段行程。
