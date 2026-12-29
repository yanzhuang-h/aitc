# 单实例首次迁根与日常升级的权限验收

适用于原先由 root 启动、上级目录仍可由普通账号替换的单实例。同版迁根的旧版 1221.0 固定为 `38ae026599f8bd91b5d458287850893705fc4ee3`。跨根工具单独交付，不要求现场先升级到本开发分支。其他同账户非特权实例维持原方式。本页是发布前核验依据，不能据此批准现场切换。

## 先核对验证对象

| 用途 | instance.json 的 upgrade | 业务提交与材料 | 验证入口 |
|---|---|---|---|
| 历史对照 | 省略或明确填 `AITC-V3.0.1228.1` | `88449a9746c1bd576bece1da62aa377cc2571fe4` 的源码，未包含本次权限修复 | 四参数 |
| 隔离编译候选 | 必须明确填 `AITC-V3.0.9999.71` | `95a80f2437fff12f38555bb973714644193ff20d` 的独立编译材料，父提交为上行历史对照 | 六参数 |
| 正式双原件 | 必须明确填 `AITC-V3.0.1229.0` | `95a80f2437fff12f38555bb973714644193ff20d` 的独立正式构建和 1221.0 原件，两份 ZIP 的固定摘要见 `deployment/root_move/materials.py` | 五参数 |

独立工具与业务使用不同提交。原工具基点为 `a06921d`，本次实测工具以记录中的完整 `helper_commit` 为准。任何演练标识、模拟 ZIP、编译摘要和合成输入都不得用于生产核准。无需把 1228.1 作为正式升级的中间步骤。

## 交付侧一次性准备

- 选择独立、可执行、空间足够、无子挂载的受信目录。父链和工具、Python 3.11 均归 root，无组写、其他写及额外授权。旧树中的 .venv、脚本和上传区文件不得直接执行。不要递归改属主或模式。确保 root 登录环境可以直接定位同一受信解释器。
- 将本仓 deployment/root_move 作为单独审核的 helper/root_move 交付。helper 与两个安装根隔离。helper/instance.json 包含 source、target、material、python 四个绝对路径、实际 http、tcp 数字端口及上表的 upgrade。旧实例省略 upgrade 时仅选历史对照。该实例计划从 /home/user/Server_AITC/TLSserver 迁至 /srv/aitc/TLSserver。helper、material 与 TLSserver 平级。初次导入前 material 和目标安装根应不存在。
- 交付方经独立可信渠道给出 helper/approval.json，严格以 AITC-V3.0.1221.0 和唯一核准的 upgrade 全名为键，各含上传 ZIP 绝对路径 path 与核准的小写 sha256。不得取上传方随附摘要充当核准。导入先私有复制并核验两份，才解析并生成材料清单。版本、环境、依赖或历史来源无法核实时停在此处。
- 旧进程、计划任务、服务管理器、有效环境、Nacos 和实际数据根须现场核实。不接受未知自动拉起或第二个写入者。迁根工具在操作期间检查两个根和端口；两个原版启动锁只约束各自的根，不能阻止外部另行启动旧树。

### 部署方正式复验前需补齐

1. 独立核准的旧版干净原件与新版本正式原件。分别保留完整版本、业务提交、原始 ZIP 摘要、文件清单、编译来源和配套离线依赖。不得改名套用演练编号。
2. 明确登记支持该双版本的工具提交与材料约束，核对实际安装路径、实例端口、解释器、写入者及回退入口。由交付侧预置实例和核准文件。
3. 用核准原件隔离复验同版迁根、升级拒绝及恢复、正式候选直接回退与再升级、配置和经验继承、跨日轮转及日包交付。保留 `80883e3` 反向切换因旧导出入口保护被拒的记录，不能覆盖入口绕过保护。68 号现场说明仍为草稿。

## 首次迁根只带运行所需的历史数据

仅在已核准的 1221.0 与 1229.0 双原件交接中，交付方可在受信的 `instance.json` 中显式选择 `"history": "essential-v1"`。省略该字段继续全量核验和迁入。不能在准备后更改范围或使用另一份工具继续交接。未启用前若已导入原件，应由交付方并列预置核准的新工具并复核现有材料，勿重复导入、覆盖现场工具或直接在上传目录执行程序。

- 完整保留原有受管配置、调度、信号机快照、数据中枢运行数据、经验表、样本、掩码、版本与回退及复核依据。配时、绿波和区域协调代码沿用各自的正式安装包。
- 流量和排队预测最远需要前 10 个工作日，经验补跑还需要次日输入。准备时按北京时间取当天往前 14 天的日期为下界，含下界、当天及后续新增。按业务文件名筛选 `logs_data` 下的 flow、extend、queue、flow_pre、queue_pre、flow_predictions、queue_predictions 和 experience_pool/daily。两次在线操作均显示 history 和 history_since，交接按准备凭据中固定的日期复核，跨午夜不会缩短范围。
- 原目录保留更早的日志、服务器日志及其他纯输出。EXP 分钟文件与控制快照只核对顶层目录入口，不进入目录。手工导出仅原位保留已确认的单链接普通文件 `logs_data/data-20261112.tar.gz`（180027342 字节），不读取、不迁入。其余受管路径的未知文件、异常链接和挂起事务仍阻止交接。
- 首次准备副本只覆盖选定范围，需要保留旧树和原有备份。该模式不删除或剪切旧数据。启用后新根恢复沿用全量规则，不丢弃新写入的日志。首个完整日包以切换后首个完整北京时间自然日为准，不用精简后的目录补称切换日完整。
- 撤回精简模式应在 prepare 创建新根前完成。准备后保留对应工具和交接记录，按已有阶段处理。检查成功仍不允许停旧，停写后仍会完整复制并核验入选文件。

## 一次性操作顺序

以下使用受信目录示例。交付人员预置实际路径，现场不手填摘要、不改权限。先保持旧实例在线。

~~~bash
sudo -i
cd /srv/aitc/helper
python3.11 -I -B -S root_move/import_kit.py
python3.11 -I -B -S root_move/cli.py check
python3.11 -I -B -S root_move/cli.py prepare
~~~

逐步确认上一条成功再继续。check 只读。prepare 独立安装两个同版副本、核验备份及恢复数据，期间不创建正式 shared、不拉起服务。仅本次 prepared 且 may_stop 为 true、实际写入者匹配、值守人员确认无自动拉起时，才可人工停原实例。停写后执行以下命令。

~~~bash
python3.11 -I -B -S root_move/cli.py switch
python3.11 -I -B -S root_move/cli.py status
~~~

switch 复核停写、重扫最后增删改、保留原件、新副本重定位经验指针并以同版启动。核实唯一进程、端口、接口、最新值和经验后，再准备下一版本。

- preparing 中断可重做 prepare。syncing 或 staged 中断后保持停写再做 switch。
- starting、recovering、reserve-starting 或同版运行故障先查 status，确认旧端未恢复写入后用同一入口 recover。核实存活者或同版恢复副本。已可能发生新写入时不再同步旧树。不能通过删除锁、交接记录或直接启动旧目录恢复。
- 同版稳定后执行 python3.11 -I -B -S root_move/cli.py upgrade-ready。该动作仅安装候选，不能停旧。upgrading 中断可重做该动作。转入日常流程。已提交后降级到旧布局，只能停写后用当前版本 tools/config_upgrade.py prepare-rollback --legacy 指定同根核准的 1221.0，使用生成的兼容副本。缺失同步依据、平台控制语义或经验无法无损回退时停止。

## 日常权限约束

root 登录，在可信版本目录执行 bash tools/deploy.sh。仅当本次成功、服务身份与完整许可均一致后，人工停旧，再执行 bash tools/start.sh。失败时保留旧实例和证据。交接未提交时先核对交接日志和实际写入者，按原版本的恢复规则重试，不能复用失败前的候选许可。日包执行 bash /srv/aitc/TLSserver/shared/export_daily.sh，按结果中的 deliverable 判定。新包私有，取件使用授权渠道。不得为了普通 SFTP 下载放宽整个数据树的权限。

## 发布前专项

四组自动回归包含部署反例、首写中断、交接、轮转、日更路径和私有导出。另在受托开发机使用同 SHA 非特权账号执行映射 root 专项，不能在现场运行。先完成短分支标准隔离验证。参数指向测试机独立的 Python 安装及核准离线 wheel 目录。

以下命令由开发侧执行。第一组只做历史对照。

~~~bash
for mode in clean blocked retry recovery full; do
  bash test/verify_root_move.sh "$mode" "$LAB_USER" "$PYTHON_DIR" "$WHEEL_DIR" || exit 1
done
~~~

第二组使用核准的隔离编译材料。BUILD_TAR 为测试机独立编译目录下的 build.tar，同目录保留此次编译解析的 wheels.sha256。BUILD_SHA256 来自该次编译记录。不得省略这两项后沿用四参数结果。

~~~bash
for mode in clean blocked retry recovery full direct; do
  bash test/verify_root_move.sh "$mode" "$LAB_USER" "$PYTHON_DIR" "$WHEEL_DIR" "$BUILD_TAR" "$BUILD_SHA256" || exit 1
done
~~~

第三组只验正式配对。其中 direct 使用 essential-v1，须同时观察 essential 事件以及直接回退和再升级结果。其余模式继续验证全量迁根。交付侧在测试机新建 `/srv/aitc-test/dev/release-pair.XXXXXXXX`，root 专有 0700，预置 0600 的两份核准原件，保留各自的完整版本文件名。PAIR_DIR 是本次专用目录。受保护 helper 校验独立摘要、提交、脚本、离线依赖和编译结构。原件环境仅做一致性比较。演练副本仅换用回环的合成 `.env` 及相应清单项，运行时逐一核对业务扩展。仅 full 另行模拟后续开发版升级。ZIP、现场环境、数据、运行日志不进 Git。

~~~bash
for mode in direct blocked retry recovery clean full; do
  bash test/verify_root_move.sh "$mode" "$LAB_USER" "$PYTHON_DIR" "$WHEEL_DIR" "$PAIR_DIR" || exit 1
done
~~~

五参数应为 `release_pair` / `zip`，核对 `zip_sha256` 两项及 `import` 的原件清单摘要、合成环境替换边界。正式构建及演练不代表现场授权、签发或切换。

导入并校验通过后，以 `version_verified` 事件核对场景 mode、工具 helper_commit、旧版 legacy_commit、目标 target、业务 business_commit、来源 source 和编译摘要 build_sha256。四参数应为 `historical_control` / `git_archive`，编译摘要为空。六参数应为 `compiled_candidate` / `build.tar`，摘要与本次记录一致。该事件仅证明本组输入，须再检查实际运行版本、场景断言、complete 及脚本退出码。

| 模式 | 必须观察到的证据 |
|---|---|
| clean | 在线准备、最终增删改、同版启动、HTTP 回读、重启、同批回环。仅此项计正常停写窗口 |
| blocked | 本组目标成功预检后注入默认 ACL，旧进程持续收发，候选许可撤销 |
| retry | 四参数用开发版，六参数用编译候选。预检后把合成 shared 置为 0777，拒绝、旧许可失效、旧进程继续收发 |
| recovery | 首次启动窗口端口冲突，在同根同版备用副本恢复 |
| direct | 五或六参数。同版迁根后由相应目标版本亲自准备回退，回切同根 1221.0 兼容副本，再升同一编译候选并重启。验证启动锁互斥、预检后增删改、经验快照与启动归档、拒绝有损降级后保留掩码并重启，以及日志和日包。禁止引入开发版和 1228.1 |
| full | 并发和旧端仍在线时拒绝、同步中断重试、同版迁根、升级至本组目标再升级至开发版、日志跨日、开发版回退至兼容副本并再升开发版、完整与缺项日包。该场景不证明本组目标能直接回退 |

保留 SHA、映射、耗时、进程、批号、摘要、权限分布和 complete。私有 PID、网络和临时根不可用或任一断言未通过均不能计成功。进程 UID 0 映射到宿主非特权账户，SUDO_UID 为 1000。历史版本按固定源码构造合成输入。仅 full 和四参数 retry 使用本次提交的开发版本，使用虚拟编号，不得分发。direct 在停写窗口通过对应版本发布器切换合成经验，不代表自动日更或配时采用的效果。跨日只推进日志时钟，完整日包使用另备的合成日数据。此专项不能替代原始 ZIP 签收、宿主真实 root、生产 Nacos、无人值守跨夜及现场接收验收。
