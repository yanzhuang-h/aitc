# 北京存量路口登记核对

## 入口和边界

基线 `d6881b6` 的通州 99 口由原静态模板内 67 口和原启动追加 32 口组成。其余 168 口按海淀工程分组核对，保留原始身份及算法。模板中的输入包括不同视频、雷达、互联网分类。分组、设备类型、收到数据、配置写入成功均不能授权接管。

`Lambdas.road_registry` 从原始模板和明确登记的编号派生。每个编号只有一条记录，来源为 `static` 或 `platform`。原始模板提供兼容的收数类别、映射及别名，存量平台口不再产生第二条静态记录。旧 `platform_added_roads` 只投影需要补充输入适配的编号，供旧选择器及全局处理器装配。原 `intersection_list` 等仍为兼容容器。该视图不改变协调分组。

- `platform_ids` 标识平台校验范围，`active_ids` 表示已装配计算入口。`active` 与 `detector_issue` 独立。换绑失败会丢弃问题映射，仍按原缺测规则检查参考方案。
- `TrafficDataHub` 随路由换绑替换实例快照，保留原接收锁与活动窗口清理。修订号是实例内快照代次，不能据此识别平台发布版本。
- 本步只迁移存量。旧启动适配器仍以对象登记限制静态模板之外的编号，保留旧配置缺失时不追加的行为。仅有 `cross_info` 和 `road_info` 的路口不能自动登记。发送时原有许可与逐帧复核仍独立。查询权限未改变。

## 旧默认号核验【本地可完成】

在测试机隔离目录运行。逐口 JSON 只用于审计。

```bash
python -B -m unittest test.test_road_registry test.test_platform_entry test.test_detector_rebinding test.test_platform_timetable test.test_platform_phase_semantics
python -B -m test.test_road_registry > "$OUT/default-mismatches.json"
```

仓库 34 个旧默认号在本口 `road_info` 无同名键，静态模板 24 个、追加组 10 个。脚本按编号列旧默认号和真实仓库键。后半段另用显式给定的**合成**时段 4、阶段 101/102、绿时 61/42，运行 `compile_timetable`、`resolve_timetable`、`get_forced_state`（仓库规则）、`process_flow_intersection` 及 `verify_flow_frame`。检查旧号不会覆盖合法的时段输出。没有联网或发送，不能推断 34 口现场存在故障或实发方案 4。

原默认号暂保留的依据如下。

| 调用点 | 保留原因 |
|---|---|
| `platform_registration.platform_additions` | 旧对象登记项有合法 0 号。默认号重编时检查已有方案的边界，不能直接把编号替换为最小键。 |
| `platform_timetable._complete_active_program`、`schedule_for_program` | 同口同链的边界来源和可自适应编号须分别确认。旧登记号可能提供已有自适应资格，匹配阶段不能自行扩权。 |
| `flow_control._process_platform_intersection`、`Get_time_map` | 有有效时段时先用时段，仍需经过人工规则和最终许可。无有效时段要保留旧合法依据和原有拒发，不能凭默认号填空。 |
| `TONGZHOU`、`road_group` | 保留既有底数、缺流处理、车道覆盖和容量点过滤、首段零秒的时段校验与格式化、撤帧复核。2702736 的 LL/RL 独立归一，1700269 保留调度 2。 |
| `PLATFORM_PHASE_ROAD_IDS` | 既有策略、默认经验采集与分配器范围、平台安全分支。明确限制仍优先。 |

## 仍需现场核验【需生产数据】

用对应运行版本及同时生效的两张 Nacos 表、路口映射、阶段边界、人工规则、决策及发送记录核实每个实际时段。可先用 `tools/plan_consistency_check.py` 做缺流基准核对。网络发送与信号机执行须分开取证。

独立回退登记改动即可恢复启动追加逻辑。本次未新增业务配置、修改原件或持久化快照。

## 调度和方案分离【本地实现、生产验收】

`datahub/config_sync.py` 读取现有 `controller_timetable` 任务选择和 `NACOS_CONTROLLER_NAMESPACE`。显式任务列表优先，运行时还需打开配置同步。只在同步任务请求双表，保持读方案、读时段、复读方案的一致性检查。这能拦截两次方案内容不同，不能证明两份独立 Data ID 有共同发布号。失败保留已完整发布的快照，按当前调度、时段、许可重验，不续用过期帧。变更实例范围、调度或首段零秒资格触发重编。旧表缺调度数量时，不给新口推断多调度中的有效项。

* `selected_schedule_id` 是当天有效的调度选择入口。通州每天沿用各口工作日调度，保留已登记例外 1700269 的 2 号，星期、法定假日不切换，海淀原逻辑不变。无明确选择的新口只兼容能够证明唯一调度 1 的快照。多个调度或只有未知调度时等待权威选择，不猜表顺序。以后可在此接入经核实的日历或平台指令。
* `crossScheduleConfig` 在北京时间左闭右开的时段中选取基准方案，`crossPlanConfig` 按有序阶段提供参考。人工规则使用同一个业务时刻，结束分钟包含在内，允许跨零点。时段号、边界来源号、获准自适应号和最终实际号分别处理。旧登记号仍可参与旧兼容路径，不删除或回写。无本地默认号的新增口在无额外自适应资格时只用合法参考，缺参考则该口拒发。
* 保留已授权时段内的原经验、观测和阶段调整。相同号可有不同绿秒，相同输入也可稳定。合法参考要复核总绿、阶段、零秒、方向和时效。当前方案无效时，不用新口上一时段、最低编号或旧小时表凑数。新口不需执行登记脚本，`tools/onboard_intersection.py` 对未指定默认号且未登记的新口仅预检。
* 查 `flow_control` 中的 `timetable`、决策的 `flow_dispatch`、同批结果仓及带连接和广播 ID 的发送记录。有实收证据才计为测试端收到。平台实际采纳、设备执行和交通效果需另取反馈。上线前需确认实际双表来源及同步情况、工作日调度映射、是否有共同版本和有效期限。未增设任意 TTL。
