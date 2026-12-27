# 通州路口排查版本运维回传说明

按原流程更新并启动，连续运行至少 20 分钟。取启动至少 10 分钟后的记录。
如需排查最小绿或手动调时，在已知问题路口操作一次，记下路口编号、方案号、修改时间及修改前后数值，再运行至少 10 分钟。

日常先按下方步骤生成一次性取证文件。需要逐条复盘时，再回传相应时段的三个文件。

| 文件 | 内容 |
| --- | --- |
| 版本目录下的 server.log | 包含启动、配置同步、完整配时决策和学习任务日志 |
| 当天的 YYYY-MM-DD_send.txt | 实际发送日志 |
| shadow/flow_time_allocator_YYYY-MM-DD.jsonl | 分配器诊断 |

后台运行的正式日志统一写到 server.log。启动命令生成的 AITC.log 保存直接写入终端的输出，
仅在缺少 server.log 或需要排查解释器、第三方库异常时查看。
诊断默认记录，无需额外开关。若正好覆盖早晚高峰，保留同版本该时段的上述日志。
请将操作时间与日志一起发回，以便核对配置是否生效及最终发送是否变化。

## 信号机分时参考

平台可在原有 `POST /road_info/update` 请求的每个方案内附带 `controller_periods`。对接方从信号机的本地时段表提供数据，按该方案的 `phase` 顺序填**每阶段纯绿灯秒数**。已有整份路口配置每次同步时一起发送。下例仅展示可选字段，供对接联调。

```json
"controller_periods": {
  "workday": [{"start": "07:00", "end": "09:30", "phase_times": [58, 42]}],
  "weekend": [{"start": "08:00", "end": "10:00", "phase_times": [48, 38]}]
}
```

按北京时间和法定工作日（含调休）匹配，`weekend` 包括法定休息日。起始分钟含在内，结束分钟归入下一时段。跨午夜时沿用开始日期的日型，直至该时段结束，结束时间 `00:00` 或 `24:00` 均可表示当天结束。可以只提供已确认的时段。用 `POST /road_info/validate` 可先核对阶段个数、绿时与时段重叠，`GET /road_info/{Cross_id}` 可读回同步值。

平台按本批选中的方案及阶段顺序检查进口覆盖。FLOW 是逐车上报。窗口内，已配置的摄像机在已映射车道有过车，同进口具备受控车道的放行车流可以为零。进口整窗静默、车道未映射或没有该放行方向的可观测车道，均记为缺测。共放阶段会分别检查两个进口。

部分进口缺测时，以该方案当前时段核实过的完整绿时为基准。缺测方向保住基准，有真实排队且下游能接车的放行阶段可以在核准范围内增加绿时。整口缺测时沿用完整参考。在参考方案基准上发生的阶段微调，`flow_dispatch` 同时保留 `baseline_mode: reference` 和 `adjustment_basis: partial_reference`，配合 `baseline_greens`/`checked_greens` 可区分参考原值与实发值。参考可来自现场时段表，也可在核实同路口、同时段、同放行顺序的历史执行效果后，随 `phase_times` 标记 `reference_source: verified_history`。缺参考、仅有下限、时段不匹配或参考与生效边界冲突，该路口本批暂停发送，旧自适应方案也停止重发。其他路口继续处理。在 `logs_data/server.log` 按路口和批次查 `flow_dispatch` 的 `missing_approaches`、`unobservable_movements`、`mode` 和原因。状态 `withheld` 表示服务已暂停该路口的方案，现场是否切回本地配时以信号机记录为准。逐帧发送前复核批次、到期时间与当时的上下限，两套边界取交集。已进入 TCP 发送的帧以现场回执确认。

观测覆盖完整时，缺经验且有稳定反馈的阶段可按受控流量分配参考总绿时，来源为 `controller_period_flow_budget`。同一圈重复放行同一组方向，按已有规则保留各次参考时长。已获得经验的候选沿用原入口。分时参考独立于经验池。实际绿时来源、最终发送和现场执行分别查同批 `flow_control`、`*_send.txt` 及信号机记录。

同一时段可填 `min_phase_times`，按阶段顺序填能满足车辆放行与行人过街的最低纯绿时。`max_total_green` 限制整轮纯绿秒数，黄灯、全红时间另计。服务在最终配时和重复发送时都复核这些边界。要按时段固定采用核准参考，可填 `mode: reference` 和 `phase_times`。其余时段默认自适应。按路口组合工作日和休息日的时段，即可限定 AI 在平峰、白天或全天运行。缺少对应参考时，`reference_unavailable` 记录原因和缺测方向。服务器采用参考方案与信号机转入本地模式分别验收，后者需要设备回读当前控制模式和实际执行方案。

通州已接入的独立路口按时段调整。通州平台清单 99 口，默认全部可使用方向底数，2702794 与回放一致。2702736 的阶段 10/11 按运维核对单归一为东进口左转 `RTL`（东右转 1C 不计容量），方向底数、相位归一及其他 2.0 已实现内容的汇总与复核要点见 [`docs/tongzhou-direction-base-99.md`](tongzhou-direction-base-99.md)。北京时间默认 07:00–09:00、17:00–19:00 为高峰，可在路口时段内用 `traffic_period: peak` 或 `off_peak` 覆盖。高峰连续两轮绿末仍有排队，且平台逐车道明确报告下游畅通时，才允许用核准的余量加时。平峰连续两轮有实际过车、绿末有可省时间，才逐阶段缩短。阶段反馈微调每批每段最多 3 秒，方向经验另按边界校验，绿波走廊继续统一协调。运维当前生效的人工调时优先。运行日志 `timing_source: phase_service` 记录微调，`baseline_greens` 和 `checked_greens` 可对照。微调到期后，逐帧检查同批原方案仍有效才发送。已有阶段下限需覆盖当地行人过街要求。

运维人工调时统一走 `lib/floating_value.json`（可经 Nacos 下发）。浮动值在最终格式化阶段对所有平台路口生效，包括本批按参考方案发送的缺测路口：只要存在匹配当前方案和时段的浮动记录，且秒数落在平台边界内，该批 `flow_dispatch.mode` 记为 `configured`、`configured_reason` 为 `floating_value`，`baseline_greens` 是参考方案原值，`checked_greens` 是实际发送值。浮动记录到期、方案或时段不匹配时不生效，仍按参考方案原值发送。验收用 `flow_control` 日志的 `mode` 与 `checked_greens` 对照 `*_send.txt`。

待现场核实：平台同步的方案集合、阶段序列与上下限，是否与信号机当前执行的本地时段表一致（本地对拍方法见下节）；若信号机处于本地定时控制，实际执行以设备回读为准，还需确认浮动值到期后的回退时序。

## 时段表与平台方案的核对

信号机本地时段表的真实绿时来自 Nacos：`crossScheduleConfig.json` 给出时刻到方案号的映射，
`crossPlanConfig.json` 给出每个方案每阶段的 `stageTime`。二者由 `lib/nacos_config_sync.py`
同步、`lib/platform_timetable.py` 编译为时段快照；参考方案帧的 `phase_times` 取自该快照，
不是自拟值。本仓库 `lib/road_info.json` 里没有 `controller_periods`，核对应以这两份文件为准。

用 `tools/plan_consistency_check.py` 只读对拍：

```
.venv/bin/python tools/plan_consistency_check.py \
    --schedule crossScheduleConfig.json --plans crossPlanConfig.json
```

发布前可按北京时间逐个检查平台调度的切换点。以下示例读取本地导出的两张平台表和仓库默认配置，打印 JSON。省略 `--roads` 可检查所有登记的平台路口，省略 `--json` 只打印汇总。

```sh
.venv/bin/python tools/plan_consistency_check.py \
    --schedule crossScheduleConfig.json --plans crossPlanConfig.json \
    --no-flow-date 2026-12-08 --roads 1700125,1700269 --json
```

手头只有已编译的运行快照时，用同一批配置核对，不能把当前路口配置当成历史配置。以下命令假设 `DAY` 指向解包后的数据根，已包含同期共享配置和运行时段快照。

```sh
AITC_DATA_ROOT="$DAY" AITC_CONFIG_ROOT="$DAY/config" python -m tools.plan_consistency_check \
    --timetable "$DAY/datahub/runtime/controller_timetable.json" \
    --cross-info "$DAY/config/lib/cross_info.json" --road-info "$DAY/config/lib/road_info.json" \
    --no-flow-date 2026-12-24 --roads 1700453,1700345 --json
```

快照模式同时读取成功时段和编译失败的时间点，相邻失败分开计数。快照缺少原表细节时保留未知，两种输入的配置指纹分别比较。`blocked_roads` 按路口去重。`missing_stages` 列出未映射的阶段。若边界内无法满足最小总绿，`raw_total` 是原始纯绿合计，`effective_max_total` 为各阶段有效整数上限之和，`shortfall` 是后者距离检查下限还差的秒数。不得据此自动加时。

`same` 表示整口缺流时可用平台原值，`adjusted` 表示参考绿时有修正，`blocked` 表示该切换点未通过平台参考校验。退出码 0 表示没有阻塞，1 表示有阻塞，2 表示参数或输入文件错误。默认号缺失另列在 `missing_default_roads`，有匹配的分时方案仍可能通过。`config_sha256` 是每个路口的调度、平台方案、阶段与车道映射、本地方案、默认号和独立限制的内容指纹。

预检只检查给定日期平台切换点的分时基准，不应用已审核的底数调整、人工指定、动态车流和协调，不广播。核实历史发送需另查当批生效配置、决策和发送记录。

2026-12-03 的配置对拍结果（135 个同时有平台方案和时段表的路口）：完全对齐 34；
时段表在用、平台却没配的方案 679 对，涉及 100 个 170/270/271 路口；阶段序列与现场不一致
25 个 170/270/271 路口；真实绿时低于 `min_pass_time` 的 8 个 170/270/271 路口，
例如 1700035 方案 3 的 U 阶段 30 秒低于下限 35 秒。

以上是当时按方案比对的历史记录。当前代码可对部分未登记方案按同口同阶段链和核准边界补全，仍须核对实际阶段顺序和绿时限制。

若平台逐路口发送带路口编号的 TCP 心跳，可通过环境项 `AITC_ROAD_HEARTBEAT_TIMEOUTS` 按编号配置双方约定的超时秒数（JSON 对象，正整数）。本机查询 `GET /api/controller-heartbeats` 返回最近心跳接收时间、最近阶段回传时间和心跳状态。服务日志记录超时与恢复。心跳状态指平台按约定路口编号上报，设备身份及实际控制模式须由平台核实。只有网关级心跳时，需由平台补充路口标识或设备侧离线事件。

## 一次性取证

在已运行版本的目录里执行，替换路口和起止时间。时间按北京时间解释。
三批日常验收可先取【19组】1700542、【49组】2703802 和【28组】1700471。

```bash
python tools/check_online_learning.py --cross 1700542 --cross 2703802 --cross 1700471 \
  --start '2026-11-20 16:55' --end '2026-11-20 17:47' \
  --export aitc-evidence.json
```

回传 `aitc-evidence.json`，附三个路口的算法开启状态及同一时段的信号机实际执行记录。
用 `--log-dir 目录` 可读取运维回传的日志与日更清单，支持平铺存放。
如需另指定运行日志，可加 `--log 文件`。文件收到后可删除本次导出的 JSON。

导出的 `sent_program_counts` 和 `sent_release_counts` 按发送记录统计方案号和经验版本，
`latest_send` 列出最近一次的方案号和各阶段绿时。
`sent_batch_evidence` 按决策批次汇总候选、协调配时来源和回退，同一批次多次发送只计一次。
`changed_experience_candidate_batches` 记录已匹配发送的批次中，候选选用更新经验点的次数。
值为 `null` 时需要当前和上一版经验表才能核实，可在该次经验仍生效时从生产版本目录导出。
`source_pair` 反映当前日志目录可读取的原始 FLOW/EXTEND，过去的生产日更结果以日更清单为准。

## 通州路口接入

在 `lib/plan_id_overrides.json` 登记本路口默认方案号，人工指定方案继续由 `road_state` 生效。首批 13 个现有基础表的默认方案号都是 0。阶段顺序、上下限和缺测参考分别取当前选中方案的配置。新增路口沿用同一流程。历史上线批次仅用于核对路口清单和日志。

### 核对已登记平台口的检测器切换

已登记平台口的检测器与车道映射在启动和下一轮决策开始时从 `cross_info.json` 读取。
配置接口返回保存成功只说明文件已写入。查看 `/health` 的 `data_quality.platform_detectors`
或批次日志 `platform_detector_layout`，核对 `active_layout_sha256`、`active_roads` 和 `issues`。
`partial` 表示部分映射无效或冲突，`read_error` 表示无法读取整表。修复后下一批再核对。
读取 `cross_info` 或 `road_info` 遇缺文件、读失败或 JSON 根节点错误返回 HTTP 500，
有效表中查无该编号保留原有空结果语义。

切换会清除受影响路口原有的 FLOW、QUEUE 和溢出活动窗口。先核对切换批的缺测处理，
再核对新设备上报后的方向车流、`traffic_vector` 和发送记录，邻口不应丢数据。
注册范围仍在启动时确定，`registration_requires_restart` 表示新增路口须完成登记并重启生效。
`unregistered_roads` 仅列当前映射表外的配置编号，写入配置不会自动获得发送权限。
