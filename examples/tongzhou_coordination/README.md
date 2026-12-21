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
- 最新灯态必须携带与本批候选一致的方案号，缺失时整条走廊跳过并返回 `feedback_program_missing`。阶段号按十进制比较，允许前导零。最新有效阶段号也必须在该路口候选阶段表中。例如候选只有 1、6，最新反馈阶段 99 时，整条走廊返回 `skipped`，原因是 `feedback_stage_mismatch`，并标出路口。
- 可用 `inputs.read(batch_id)` 导出的单个 JSON 快照替换样例，也可传入多个文件。重复指定 `--corridor` 可对照多条走廊。同次运行中，每个批次编号和走廊编号的组合只算一次。同编号快照或配置有冲突时分开复核。
- 工具按快照采集时刻计算，仅向标准输出打印只读结果。它不向结果仓写入方案，也不调用发送服务。

若有可信的协调前起绿时间，可另存为 `starts.json`，各路口时间使用同一个回放原点和整数秒。下面是模拟对照输入。

```json
{"normal": {"A": 10, "B": 60, "C": 70}}
```

```bash
.venv/bin/python -m tools.compare_green_wave --corridor examples/tongzhou_coordination/corridor.json --replay-starts starts.json examples/tongzhou_coordination/input.json
```

各路口的协调前周期见 `before.cycle_seconds`，协调后采用 `common_cycle_seconds`。两侧的 `green_start_seconds` 都是相对各自参考路口起绿的相位差，`arrival_light` 是参考路口起绿时发车的预计到达灯态。`outside_green` 表示在协调绿灯窗口之外。对于上述模拟输入，协调前、后的连续遇绿带宽 `before_bandwidth_seconds`、`bandwidth_seconds` 分别为 15 秒和 36 秒。带宽取可连续遇绿的最长出发窗口。协调前按参考路口本轮绿灯和各自候选周期计算，有路口缺少原起绿时刻时，协调前带宽为 `null`。

## 总控按批核对绿波建议

```bash
.venv/bin/python -m tools.compare_green_wave --corridor examples/tongzhou_coordination/corridor.json --arbitration examples/tongzhou_coordination/arbitration.json examples/tongzhou_coordination/input.json
```

加上 `--arbitration` 后，工具给每个路口一个离线结果。样例 `normal` 的 B 口保留单口 41/35 和建议 41/37 供比较。样例 `missing_b` 的整条走廊保留原链。结果不授予发送许可。未带参数时仍只看策略的原始输出。

核对文件按 `batch_id` 提供以下材料。随附文件由虚构数据组成，时间和截止点只用于模拟。

- `as_of_ms` 是本次核对时刻，`deadline_ms` 是该批截止时刻，`received_at_ms` 按走廊记录建议到达时刻，均为 Unix 毫秒。没有到达记录时，截止前仅在建议仍有效时标为等待。建议先过期标为过期，整批截止后标为超时。恰好在截止时到达也算迟到。建议还须在原有的候选、灯态和启用时段有效期内。
- `decisions` 取同批 `aitc.decision` 的路口、发布状态、`formatted_plan`、`flow_dispatch` 与 `traffic_snapshot.overflow_map`（或 `input_request.overflow_map`）。核对最终入仓的方案号、阶段秒数和许可中的放行方向及秒数与候选一致。告警可以是本路口切片或按路口编号分组的映射。仅有汇总、日志省略标记或缺少本口分组时无法复核。空对象只表示该批未记录告警，不代表下游确认畅通。溢出事件按现有单口策略的时效核对，标明需区域复核的路口。仅凭告警不能推断对应的上下游链路或调整秒数。
- `flow_control_final` 取同批路口号、方案、阶段方向和浮动值调整前后向量。证据缺失、出现人工调整、单口候选已被其他环节修改、原决策未发布或受缺流保护时，保留原链。发布状态只证明入仓，现场执行仍看设备回读。

`roads` 列出参与的走廊，`corridors` 的 `issues` 列出阻塞原因及对应路口。生成的策略建议保留在 `corridors` 下的 `recommendation` 中，包括被阻塞的建议。是否进入对照以逐口 `choice` 为准。若两条有效走廊共用路口且未指定取舍规则，两条都退出比较，独立走廊仍可比较。工具不执行实时协调，不变更配置，不写结果仓。

## 随配时批次做只读对照

默认关闭。测试实例在启动前可以通过环境变量 `AITC_GREEN_WAVE_SHADOW_PATH` 指定一份单向走廊 JSON，格式见本目录 `corridor.json`。文件里的 A/B/C 是离线示例，运行时须填已登记的通州路口，并核对方向、从 0 开始的阶段序号、间隔、累计行程秒数和北京时间启用时段。配置只在启动时读取。未配置、显式停用或配置无效时沿用原配时链，配置出错可查 `green_wave_shadow_config_invalid`。

每批入仓后只对照一次。按 `batch_id` 查日志事件 `aitc.green_wave_shadow`，从 `decision_traces` 关联各口单口决策。对照截止时间为采集时刻加一次决策间隔，更早到期的证据按自身有效期处理。缺实际反馈方案号 `stagePlanNo`、反馈阶段不符、人工调整、安全回退、超时等原因见 `corridors.*.issues`。策略异常查 `corridor_review_failed`。原方案和建议秒数见 `roads`，相位差为相对参考路口起绿的秒数。此开关不写回配时或发送许可，不改变既有绿波接口。验证实际协调还需平台支持起绿时间基准、同步生效和设备回读。

本地复验用 `.venv/bin/python -m unittest test.integration.test_green_wave_shadow`。两口夹具使用合成方案和灯态，比较关闭、开启和异常时的整批输出及两口许可。

## 两条候选走廊的历史回放

```bash
.venv/bin/python -m tools.replay_tongzhou_corridors --data-root ../aitc-shared --date 2026-12-15
```

从仓库根目录执行。默认核对北京时间 10:00 至 12:00，含起点、排除终点。可用 `--start`、`--end` 指定同日时段，`--data-root` 支持共享目录及单日取证目录，`--cross-info` 指定与归档同期的检测器映射。过车按当日文件中的事件时间和相邻目标进口匹配。上游须在时段内，置信度至少 0.8，间隔 8 至 150 秒。只输出区间统计量。临近午夜可能缺少次日写入的样本。

- 先看 `historical.files_checked`。缺文件、读取失败或目标记录解析失败均会标注。已匹配的正数只代表可核实部分。缺少要查的检测器映射时，该走廊的 `matched_travel` 为 `null`。零次匹配仅说明未匹配到符合要求的记录。
- `send_clocks` 按记录统计。优先使用 `AITC_SOCKET_SENT_AT_MS`，旧日志退回 `AITC_SYS_TS` 日志记录时间。三口同批才计入 `matched_send_batches`，同批同口方案冲突时不计入时长合计。第一条同批发送时间仅供对照历史灯态，不能据此推定原算法输入截止点或信号机执行。
- `cycle_diagnostics` 按时段逐口统计影子诊断记录。只有同一口、同批次的影子记录才计入 `matched_cycle_batches`，同批去重。影子诊断和发送结果均不能补作协调前候选。拿到真实候选快照后，用上节 `compare_green_wave` 回放。

| 2026-12-15 10:00–12:00 | 顺序 | 两段样本量与中位用时 | 同批下发和灯态诊断 |
| --- | --- | --- | --- |
| 春明西路南向北 | 2706149 → 2706150 → 2706151 | 54 笔 27.8 秒，77 笔 61.0 秒 | 141 批，报文阶段时长都为 80/80/80 秒。时段内三口各有 144 条完整周期诊断。 |
| 宏安街西向东 | 1700545 → 1700450 → 1700449 | 75 笔 25.4 秒，114 笔 16.0 秒 | 141 批，报文阶段时长都为 76/76/76 秒。时段内首口有 144 条完整周期诊断，后两口各有 144 条未识别到稳定周期。 |

本次复核的四类文件均可读取。六口共 1,683 条发送记录仅有日志记录时间。两组各有 141 个三口同批发送批次，每口有 140 个批次匹配到影子诊断，不能把时段内的 144 条诊断都算作同批证据。

两组均缺设备上报方案号和总控同批候选快照，真实回放记录为跳过，协调前后带宽留空。补数时对齐实际方案号、阶段起始或切换时间、候选版本和阶段边界，并核实春明西路北京小学东门过街点的约束。合成对照使用 90 秒公共周期，两组都复现协调前 15 秒、建议 36 秒的理论带宽。两个合成对照共用 A/B/C 的演示参数。

## 区域建议的离线样例

```bash
.venv/bin/python -m tools.compare_region
.venv/bin/python -m unittest test.test_tongzhou_offline_replay test.unit.test_green_wave_strategy test.test_coordination_shadow
```

首版处理一个有明确上下游登记的瓶颈路段。输入 `region_link` 属于本批快照，需要上下游路口、有效方案号、有序方案中的阶段号、所服务的流向，以及现有排队和蓄车容量（辆）、上下游服务率（辆/小时）、采集时间和失效时间（Unix 毫秒）。在合成案例中，输入和版本由脚本显式提供。现场来源应为同一批次可核实的检测及配置记录。溢出告警不能替代路段容量或流向。

上游只使用采集时已有的存储余量。下游在阶段约束允许时追加用于消化已有队列的绿时。各口阶段顺序、方案和总纯绿秒数保持原样，逐阶段上下限继续生效。输出给出每轮预计流入服务量、排队消化量、超容量量和剩余队列。样例覆盖正常、缺测、储车约束冲突和路段观测失效。

这一版本独立运行。交接文档提到的双策略注入入口和联合测试需要在总控对应版本核验。
