# 通州绿波输入样例

打开 [input.json](input.json) 即可离线开发。A、B、C 是按走廊顺序排列的虚构路口。

| 样例 | 可以验证什么 |
| --- | --- |
| `normal` | 三个路口都给出了单口候选方案和本批观察到的灯态。 |
| `missing_b` | B 有候选方案，但没有灯态。A 和 C 的灯态仍可读取。B 的实际放行阶段应保留为未知。 |

从仓库根目录读取样例：

```python
import json
from pathlib import Path

sample = json.loads(Path("examples/tongzhou_coordination/input.json").read_text())
for road, entry in sample["missing_b"]["roads"].items():
    print(road, entry["candidate_status"], entry["feedback"]["status"])
```

## 接入同一进程的 DataHub

在组装服务时订阅一条有序的通州走廊。常规配时仍由已有的定时任务执行。走廊侧在批次完成后按批次编号读取。

```python
inputs = hub.watch_tongzhou_corridor(road_ids, max_feedback_age_seconds=30)
# 已有配时流程完成一批后，batch_id 与决策记录中的编号一致。
snapshot = inputs.read(batch_id)
```

试点默认关闭。一个 DataHub 可采集一条走廊，重新订阅后新批次进入新走廊。内存只保留最近的批次，未完成、已淘汰或未知的编号返回 `None`。示例的 30 秒为调用方选取的灯态新鲜度。

- `candidate.stages` 按单口算法选定的顺序给出各阶段绿时及上下限（秒）。`phase` 是 AITC 放行方向，`stage_no` 是这个路口的控制器阶段号，未对应时为 `null`。阶段号可以跨阶段位置重复。
- `candidate` 取自全局协调前，表示单口建议。判断最终是否下发、信号机如何执行，应另查发送与灯态记录。候选缺失时为 `null`，原因见 `candidate_status`。
- `config_version` 是方案号、阶段顺序和绿时约束的摘要。`valid_until_s` 沿用单口算法的有效截止时间（Unix 秒）。`max_total_green_s` 为空表示未取得这个时段的额外总绿时上限。
- `captured_at_ms` 为批次采集时间。`feedback.history` 按信号机上报时间 `observed_at_ms` 排序，均用 Unix 毫秒。每条灯态的 `program` 为设备上报的方案号，缺少时保留为 `null`。状态反映采集时刻，`observed` 表示近期有记录，`missing` 表示无记录，`stale` 表示过期，`conflicting` 表示最新时刻有冲突，`unknown_stage` 表示最新记录为未知阶段。单次上报不能确定绿灯开始时刻。

## 离线对照单口候选与绿波建议

在仓库根目录运行以下命令。示例走廊仅供离线工具读取，不改变运行配置。

```bash
.venv/bin/python -m tools.compare_green_wave --corridor examples/tongzhou_coordination/corridor.json examples/tongzhou_coordination/input.json
```

- `normal` 的共同周期为 90 秒，A、B、C 起绿偏移为 0、20、50 秒，理论连续出发窗口为 [0, 36) 秒。B 的单口候选是 41/35，绿波建议是 41/37。原起绿时刻未知，无法据此断言通行改善。
- `missing_b` 返回 `skipped`，原因是 B 缺少灯态。样例设置 30 秒有效期，采集时恰好满 30 秒即过期。
- 可用 `inputs.read(batch_id)` 导出的单个 JSON 快照替换样例，也可传入多个文件。重复指定 `--corridor` 可对照多条走廊。同次运行中，每个批次编号和走廊编号的组合只算一次。同编号快照或配置有冲突时分开复核。
- 工具按快照采集时刻计算，仅向标准输出打印只读结果。它不向结果仓写入方案，也不调用发送服务。
