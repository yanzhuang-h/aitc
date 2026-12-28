# 第二种区域瓶颈断面对照

这是 B → C 的独立合成样例。基点为 `3cf9a06`，区域版本为 `bottleneck-bc-v1`。上游 B 的目标放行在第 0 个位置，下游 C 的目标放行在第 1 个位置。排队为 29 辆，容量为 49 辆，上下游服务率分别为 2400 和 2100 辆/小时，断面独立来源记录在 `links.json`。

```bash
D=examples/tongzhou_coordination/region_bottleneck_bc
python -m tools.compare_region --scope "$D/scope.json" \
  --snapshots "$D/snapshot.json" --link-evidence "$D/links.json"
python -m unittest test.test_region_bottleneck_bc
```

| 路口 | 原绿时（秒） | 建议绿时（秒） |
| --- | --- | --- |
| B | 41 / 35 | 30 / 46 |
| C | 35 / 42 | 27 / 50 |

| 本轮估算指标（辆） | 原方案 | 建议 |
| --- | ---: | ---: |
| 上游流入服务量 | 27.333 | 20 |
| 下游消化量 | 24.5 | 29 |
| 超容量 | 7.333 | 0 |
| 剩余队列 | 31.833 | 20 |

移除容量字段的独立来源会返回 `link_source_missing`。保持容量和观测不变、锁定 B 的另一阶段为 35 秒时，上游需要减少绿时但无法按原总纯绿重分配，返回 `storage_constraint_conflict`。这组变化补充了 38 号通过降低容量触发冲突的反例。

给专家复核的最少事实为样例批次号、区域版本、证据状态和 `metrics.before/after.storage_excess_vehicles`。在来源齐备的合成批次中，“模型估算超容量为 0”预期为 `consistent`；“现场溢出已消除”仍预期为 `insufficient`。

实况待核真实断面、上下游实际阶段及流向、同批候选、带有效期的排队辆数、蓄车容量和服务率来源。
