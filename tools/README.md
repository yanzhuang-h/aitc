# tools：手动维护脚本

维护脚本按需手动运行。配置检查、在线映射生成和接口文档生成在**源码仓库根目录**用项目环境执行。

```bash
.venv/bin/python tools/config_check.py
.venv/bin/python tools/gen_online_config.py
.venv/bin/python tools/gen_api_docs.py
```

| 脚本 | 作用 | 产物 |
|---|---|---|
| `config_check.py` | 检查 `Lambdas.py` 中路口/设备映射配置的完整性（方向缺失、重复、未映射等） | 当前目录下 `lambda_config_check_report_<时间戳>.json` 与 `lambda_config_summary_<时间戳>.txt` |
| `gen_online_config.py` | 由 `lib/Global_intersection_coordinate` 的 `road_map`/`online_map_info` 计算互联网数据映射 | 当前目录下 `intersection_to_rid_lambda.py`、`new_online_data_map_lambda.py`；核对后手工合并进 `Lambdas.py`，不要提交（已在 `.gitignore` 中） |
| `gen_api_docs.py` | 生成《AITC 对外 HTTP 接口说明》Word 文档，依赖 `python-docx` | 仓库 `docs/对外HTTP接口说明.docx`，路径按脚本位置定位，与当前目录无关 |

## 单个 ZIP 交付、提前补训与回传

开发机在已验证的干净主分支运行 `.venv/bin/python tools/release.py`。只转交 `../releases/AITC-V*.zip` 中本次生成的 ZIP。校验值和报告留在开发机。默认包内含离线依赖、.env、release-info.json 和维护命令，按受限生产材料传递。

**运维先做准备，保留旧服务运行。** 使用原服务账户在生产机的 shared 同级目录操作。把 ZIP 文件名换成收到的版本。需要 Linux、Python 3.11（含 venv）、unzip、flock、nice，预留样本池副本、按日中间文件和回传包所需磁盘。若 python3.11 不在 PATH，先设置 `export AITC_PYTHON=/实际路径/python3.11`。

~~~bash
zip=AITC-V3.0.1221.0.zip
unzip -q "$zip" && cd "${zip%.zip}" && { nohup bash tools/deploy.sh prepare >prepare.log 2>&1 </dev/null & }
~~~

在版本目录用 `tail -f prepare.log` 查看进度，退出查看不影响任务。首次运行会用包内离线依赖准备版本自己的 .venv，并用较低 CPU 优先级顺序处理历史。请错开业务高峰与中午日更。这个命令不启动交通服务，不改当前运行表、样本池和服务环境。首次来源默认同级 shared。若上一版已绑定独立经验池，新版准备时必须在 prepare 后加 `--from-review 旧任务编号`，防止误用切换前的 shared。若已回滚原池，明确传入 `--from-review shared`。

- 默认从 shared/logs_data 下实际保存的 FLOW、EXTEND 日志自动发现北京日期，按先后检查到昨天，不限制 7 天或 30 天。沿用原通州清单、日更首尾检查、次日迟到记录核验、去重和发布门槛。只在隔离副本签发候选，30 条按经验点计。完成扫描不代表有新增经验。
- 等日志出现“请回传”，只回传这一个 .tar.gz。包含补训前及候选的运行表、样本池、可用滚动表、日记录、活动与回滚快照、时段表、本次进度和 review.json（版本、配置指纹、文件 SHA-256 及结果）。不打包原始过车文件、逐车观测、.env 或密钥。仅需取当前池时，在活动版本目录执行 `bash tools/deploy.sh collect`，不补训。
- 若日更持锁、环境未就绪、池或清单缺失，按错误处理后重试。出现“暂不切换”仍回传生成的包。处理断档、旧采样配置无法核实或顺序重建提示后再复查，不用 --force 强行写入。

**我方在测试机复核。** 核对 review.json 的 result、Git 提交、配置指纹和每个文件的 SHA-256。用同一配置、历史报文、接收窗口分别指定 before 和 candidate 的运行表和清单做隔离回放，核对有效样本、实际命中、配时变化及安全检查。原始日志沿用测试机已有材料。不同日期回放只能作对照。确认可上线后回复对应任务编号。

**切换单独执行。** 在新版本目录先执行 `bash tools/deploy.sh check 任务编号`。通过后，按现场原流程停旧服务，再执行 `bash tools/deploy.sh select 任务编号`。select 复核后只把新版本 .env 绑定到该候选副本，不启停服务。成功后沿用现场启动方式，使用本版本的 `.venv/bin/python Server_AITC.py`。禁止双实例下发。跨日、旧池日更、日志补档或配置变化时需重新 prepare 并复核。若 select 未通过，继续原版。回滚时先停新版，再按原方式恢复旧版。

选中后 `shared/experience_reviews/任务编号/candidate` 是新版本持续使用的经验目录，**不得清理**。日更与配时读取同一张表，后续取证使用 collect。未变更服务原有的启动补跑和每日任务。

## 手动日期和只读诊断

服务自动补跑缺失日期。手动补训通过同一在线经验池处理生产保存的同日 FLOW 和 EXTEND。独立离线制表见 [offline_tools](../offline_tools/README.md)。

~~~bash
# 预览过去7个完整日，不含当天；默认19组＋已登记的平台路口
.venv/bin/python tools/backfill_experience.py

# 只预览通州所有留存日，直接加 --apply 会改当前池，提前补训请使用上面的 prepare
.venv/bin/python tools/backfill_experience.py --auto --roads tongzhou

# 只读核查任务记录、发布文件、当前配置的读取表和最近候选日志
.venv/bin/python tools/check_online_learning.py --cross 1700125 --cross 1700240
~~~

- 读取版本目录的.env，环境变量优先；打印实际发布表、版本清单及逐日输入/任务报告路径。--root可指定版本目录，相对路径以该目录为准。
- 手动日期默认昨天结束，向前七天，也可用 `--days` 或 `--start/--end`。生产默认在启动 5 分钟后及每天中午 12:00 按日期从旧到新重查截至昨天的最近 10 天。11 月 19 日启动时覆盖 11 月 9–18 日。显式设置 `AITC_EXPERIENCE_POOL_INITIAL_DELAY_SECONDS=0` 时仅运行中午任务。
- 补训启动后，终端按已检查的来源日显示进度条。`[###-------] 已检查 3/10` 表示已检查三天，各行同时显示发布、复用或待收齐状态。后台可在 `server.log` 查看。
- 自动处理要求同日 `FLOW` 和 `EXTEND` 都存在，其尾部落盘记录在日末最后一个学习窗口内。待收齐的日期记录在 `experience_pool_catchup` 日志中。复用历史报告时，日更及补跑日志标为 `reused_existing_report`，`table_updated` 表示本次执行是否发布。
- `--roads online` 使用已登记的平台路口。通州使用 `--roads tongzhou`，个别路口可用逗号分隔的编号列表。旧 `all` 按 `plan_id_overrides.json` 的全部路口键处理。
- 预览显示所选路口总数和各范围计数，并按自动补跑的日末检查逐日提示缺文件、未收齐或无法读取。
- 正式门槛默认30样本。缺文件、缺配置等跳过会在报告说明，执行结束返回非零；零候选及未达到发布门槛不伪装为已发布。
- `--force` 在锁内复查日记录，已入池样本继续去重。若某路口已有更晚入池记录，该路口在对应旧日进入 `rebuild_required_roads`，其余路口继续。待重建路口用保留基表按日期重建。
- `run_experience_pool_now.py` 复用同一实现并立即执行，默认 T-1、30 样本和 19 组＋平台路口。独立提前补训使用 prepare。
- 诊断逐行扫描日志，分别显示阶段反馈达标情况与窗口内 FLOW 时间点数，并核对最近七个完整日的运行记录与范围、发布表与清单指纹、分配器配置读取路径和最新日志经验指纹。路径不同可能是有意对照，指纹不同也可能是日志早于文件更新；需结合时段判断，不能单凭诊断证明另一进程已加载或信号机已执行。
- 提前补训只回传脚本生成的一个压缩包，正常部署排查仍沿用[运维与问题](https://dkrg-heu.feishu.cn/wiki/MYYgwcG52iK4rjk0gTkcTaddnCc)的回传流程。

## 20—30分钟短时试运行

沿用原部署方式正常运行20—30分钟，本次不手动补训。打包回传运行当天：

- 版本目录下的 server.log。
- logs_data/send/日期_send.txt。
- logs_data/shadow/flow_time_allocator_日期.jsonl。
- logs_data/flow/日期_flow.txt。
- logs_data/extend/日期_extend.txt。
- logs_data/queue/日期_queue.txt，如当天没有生成则注明。

备注起止时间，以及【19组】1700125、【49组】1700240/2704746的实际下发开关状态；若期间改过配置，附路口、方案、操作时间和前后值。无需为取日志额外切换开关或重复修改最小绿。

运行日志中的aitc.decision_batch.input_timebase每批对照FLOW.ts、EXTEND.time与缓存入库时间；它是聚合前快照摘要，入库时间发生在原落盘之后，不是精确socket接收时间。时间倒退/重复按每路口到达顺序统计，多检测器汇合也可能出现，需结合原始文件判断。此摘要与现有候选、配置、预算、格式化和发送指纹共同定位问题，不证明报文字段的业务语义或信号机执行。

正常打包流程的编译产物回归通过后，可交运维短时试运行；本次用于获取诊断证据，正式补训仍待生产完整数据，全天高峰效果另行验收。

## 新路口本地登记

双方配置同步后，我方先预览检测器、阶段、方案和时长。预检通过后写入本地登记。

~~~bash
.venv/bin/python tools/onboard_intersection.py --cross 999999
.venv/bin/python tools/onboard_intersection.py --cross 999999 --apply
~~~

- 新路口只写入 `lib/plan_id_overrides.json` 的本地登记，服务启动时从 `cross_info` 和 `road_info` 推导数据源、设备映射和配时入口。
- 新路口自动进入默认在线候选和经验积累范围；如部署显式限定了 AITC_FLOW_ALLOCATOR_PILOT_ROADS、AITC_EXPERIENCE_POOL_ROADS、AITC_EXPERIENCE_TABLE_UPDATE_ROADS，仍按现场白名单执行，需同步追加。
- 不要求预先制作离线经验。上线起运行并积累经验；两周左右是业务预期，不是定时启用条件，经验发布仍遵守现有质量与样本门槛。
- 检测器归属冲突、默认方案无效、阶段未定义或时长边界冲突会在写入前报错。周期与方案顺序待核对时，预览会明确提示。
- --program-id 可指定 road_info 中已有的方案。省略时保留已登记的默认方案，首次登记取第一个状态键。--template 保留旧命令默认值。
- 脚本写入后完成回归、走 PR；打包与部署另行决定。

## 调用链与配置只读审计

```bash
.venv/bin/python tools/control_config_audit.py --group 49
.venv/bin/python tools/control_config_audit.py --group 19 --roads 1700125
.venv/bin/python tools/control_config_audit.py --format json --output /tmp/aitc-audit-new.json
```

- 区分【历史组】、【19组】、【49组】的业务清单与实际分派入口，检查车道映射、方案相位、上下界、周期顺序和强制状态引用；不导入或执行生产模块，不修改配置。
- 默认只输出终端。`--output` 仅创建新的 JSON 报告，拒绝覆盖已有文件；JSON 包含配置来源摘要、路口入口清单及文件指纹，便于生产环境复核。
- 在线候选“具备选用条件”只表示代码接线、目标名单和开关满足要求，不证明经验表可用、实际下发或优化效果。读取白名单内的本地 `.env` 和环境开关，环境变量优先；配置审计固定读取 `--root` 仓库的 `lib` 文件，不读取外部数据路径或经验表。
- `warning` 是待核对疑点；重复相位、循环起点差异和历史专用相位不直接视为错误；逐方案覆盖提示须核对分时/专用方案含义。退出码：0 为没有结构错误（仍可能有警告），1 为发现结构错误，2 为输入不完整或报告写入失败。默认扫描包含尚未注册的上线清单项，不能把全部结果等同于在用方案故障。
- 三类调用链、保留规则及现场待核对事项统一沉淀到飞书 AITC 页面。生产补训仍使用对应日期的 `flow.txt` 与 `extend.txt`，本工具不替代补训或配时效果验证。

## 生产基线回放结果对比

两个版本分别使用相同输入、决策时间、随机种子和配置回放后，比较其单模式输出目录：

```bash
.venv/bin/python tools/compare_release_replays.py \
  --baseline /tmp/old-replay/baseline \
  --candidate /tmp/new-replay/baseline \
  --output /tmp/release-comparison-new.json
```

- 每个目录须包含现有回放工具生成的 results.jsonl 和 summary.json。比较只读取这两个文件，不运行服务或修改配置；输出报告仅创建新文件。
- 首先核对已记录的输入指纹、读取范围、配置指纹、随机种子、时间线和记录计数；不匹配时标记 incomparable。外部预测目录没有内容指纹，不能据路径相同认定条件一致。summary.json 未记录的输入通道、时刻表、环境与配置仍需独立核对，不能据本工具自动批准发布。
- 逐路口区分【历史组】、【19组】、【49组】，列出新增、缺失、控制方案、其他报文字段和公共路口顺序变化；数值类型变化（20 与 20.0）也记录。
- 【历史组】差异需要核查是否回归；【19组】【49组】差异仅表示待验收。两组即使输出相同，也不表示已有问题已解决；未覆盖的组返回 null，不记为通过。
- 退出码：0 仅表示已记录条件匹配且样本输出一致，1 表示有差异或条件不匹配，2 表示输入无效或报告无法写入。样本一致不等于现场效果或完整发布验收通过。

## 六口试点的方向底数与半小时候选

试点沿用当前调度的实际起止时间、方案号和有序阶段。每批在现有 `flow_control` 记录内写一份 `fine_turn`，用 `cross_id` 和 `batch_id` 关联 `flow_control_final`、格式化及发送记录。可按顺序查看 `phase_reference`（阶段基准）、`above_minimum`（方向高于最小绿的秒数）、`matched_targets`（经验目标）、`stage_reasons` 和 `phase_candidate`。同一放行方向出现在多个阶段时保留原来的分段；整口缺测走当前有效底数。

按半小时比较不同日期的有效经验，生成待复算候选。以下示例要求同一配置至少在三个独立日期有同向变化，天数由分析者指定。

```bash
python tools/fine_turn_candidates.py --min-days 3 /path/to/day1/server.log /path/to/day2/server.log /path/to/day3/server.log
```

工具只读日志，将 JSON 输出到标准输出。候选默认标记为 `candidate`。用留出的其他日期复算，核查阶段边界、缺测、排队和空放，获准后复制成单独的审核文件，保留内容版本，将其标为 `approved`，以 `AITC_APPROVED_FINE_TURN_PATH` 显式指定。撤销此路径可恢复平台基准。若方案、阶段、车道映射、边界或时段已变化，旧条目不会匹配。每次上线与路口启用仍沿用现有流程。

## 约定

- 脚本内部已把仓库根目录加入 `sys.path`，因此可以导入 `Lambdas` 与 `lib`；
  `config_check.py` 与 `gen_online_config.py` 读取的 `lib/*.json` 仍按进程工作目录解析，
  所以推荐在仓库根目录执行。
- 维护脚本不在服务启动路径中；改动后验证脚本入口和必要测试，正式补训仅在生产数据具备时执行。
- 新增离线脚本一律放这里，根目录只保留运行入口与算法资产。
