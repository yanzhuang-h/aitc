# 通州按日排查

在测试机隔离源码目录使用项目 Python，归档默认在 `/srv/shared/日期/`。命令只在归档以外创建新目录。以下按北京时间取 08:00 至 08:10，不含右端。

```bash
python -m tools.replay_day 2026-12-24 --road 1700452 --start 08:00 --end 08:10 --brief
```

- 查一个历史批号时附加 `--batch 批号`。它会筛掉其他决策时点，前序计算状态可能改变。分析连续批次请移除它。
- `--road` 仅聚焦证据，保留全口预热、输入、协调和有序入仓帧。候选展示原八槽，不能用槽位数量推断有效阶段数。最终帧和 SEND 按实际有序绿秒展示，包括零秒。许可仅是决策时刻的复算判断。日志记录时间不能等同于 socket 完成，二者均不能证明设备执行。
- `complete` 描述日包，文件存在也不证明某路口的设备在线。配置和经验为该段装载版本，不证明每口都采纳了经验。旧目录缺少同期绑定，仅复核输入，时段记录数为全口合计。缺口或不可复算退出 2，不使用本机配置。
- 去掉 `--brief` 保留原终端 JSON。原报告 `report.json` 旁的 `history.jsonl` 按批次、路口列出差异、缺项和 SEND 时间依据。每段 `replay/` 中看 `summary.json` 的预热与输入条件、`batch_evidence.jsonl` 的批次关联和 `results.jsonl` 的整批输出。

## 两版本对照

两个版本各在自己的隔离源码目录运行，使用同一份已验日包。下面两行中间切换源码目录，保留同一 shell 的变量。去掉两侧的 `--road` 即可同步保留全口历史证据。

```bash
root=$(mktemp -d)
args=(2026-12-24 --road 1700452 --start 08:00 --end 08:10)
python -m tools.replay_day "${args[@]}" --output "$root/old"
# 在新版目录
python -m tools.replay_day "${args[@]}" --output "$root/new" --compare "$root/old" --brief
```

保持时间、筛选条件、起点与前序输入完全一致。全仓比较涵盖非目标口和公共路口相对顺序。对照结果不同或不可比返回 1，存在取证缺口、筛选不符或出错返回 2。返回 0 只说明命令完成且所选版本对照未发现差异，历史差异另看 `history.jsonl`，不能自动批准发布。

## 通州逐口取证

去掉 `--road`，加 `--tongzhou`。以北京时间 08:00 至 08:10 为例，在测试机隔离目录执行。

```bash
python -m tools.replay_day 2026-12-30 --tongzhou --start 08:00 --end 08:10
```

在 `report.json` 旁读 `tongzhou_roads.json`。逐口清单来自 `lib.road_groups.TONGZHOU`，清单不授予控制权。每口按批计数，`replayed_batches` 只含成功复算的批次。各字段独立，空统计或 `unknown` 均不可当作现场停发。

| 位置 | 可以核对的证据 |
| --- | --- |
| `replay.registered_batches` | 复算当批经过整仓校验的登记数。以下复算分项只覆盖该口登记的批次。 |
| `replay.fine_turn_enabled` | 该版隔离进程按归档启动参数、实例范围和源码默认值判断的方向底数开关。历史开关缺直接记录，单列为 `null`。 |
| `replay.approved_lookup` | 核准底数表的查表状态，命中也不能证明采用。 |
| 两侧 `coordinator_source` | 同批同口 `flow_control` 明确成功时，直接采用方向底数记 `fine_turn`。先命中底数再由阶段服务调整记 `fine_turn_then_phase_service`。协调选用不保证通过后续安全检查。 |
| 两侧 `warehouse`、`send_allowed` | `published` 为入仓，`withheld` 为暂停。复算许可仅对应决策时刻。历史许可仅采信有效发布或暂停记录中的明确布尔字段。暂停却标为允许时记冲突，失败批次记未知。 |
| `historical.send` | 扫描所选批次中全清单的历史 SEND，包括复算未登记的口。按批去重。`socket_sent` 有 socket 完成时钟，`log_only` 仅日志时间，`incomplete` 为截断后未见 socket 时钟。 |
| `historical.published_matches_send` | 仅在历史状态为 `published`、目标与帧路口无矛盾时比对全部 SEND 摘要。旧记录可以省略目标。失败批次和暂停时的残帧不证明入仓。平台回执、信号机执行缺独立证据，分别保留为 `null`。 |

决策、发送与协调候选的历史 JSON 禁止重复键。决策与候选还须匹配同一启动段。坏行留缺口。逐口冲突按批和路口去重，复算未登记口的冲突也触发退出 2。

原 `history.jsonl` 仍只列有复算行的口，保留只比摘要的旧口径。按口、批号回查对应段的 `batch_evidence.jsonl`，复算未登记的口需回查同批原始日志。切换日或退出 2 时先查 `report.json` 的缺口，仅使用可解释段。完整日验收另核导出成功、退出 0、`complete`、`deliverable=true`、无缺项，以及原件、下载件和测试机副本的日期、字节数和 SHA-256。未验同期材料时保留回归清单的待证项。

按[回归清单](../test/tongzhou_regression.json)中 `needs` 逐项补证，不能仅凭全口统计解除待验。

- 历史材料。对照 REG01.02 的实用方案，CFG02.12 与 CFG04.01 的切换和阶段，TIM03.01 的调度，LRN03.07 的换绑与经验，OPS02.09 的底数启用，OPS03.04 的决策与发送，REG06.01 的同输入候选。
- 现场材料。对照 REG02.08 的新口范围，CFG01.03 的双表生效，CFG03.01 与 CFG05.01 的物理阶段和零秒，CTL02.04 的边界，CTL03.01 的回执。
- CTL04.01 同时需要历史候选、灯态、映射和现场起绿、清空与断面依据。
