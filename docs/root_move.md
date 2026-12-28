# 单实例首次迁根与日常升级的权限验收

适用于原先由 root 启动、上级目录仍可由普通账号替换的单实例。旧版 1221.0 固定 38ae0265，新版 1228.1 固定 88449a97。跨根工具单独交付，不要求现场先升级到本开发分支。其他同账户非特权实例维持原方式。本页是发布前核验依据，不能据此批准现场切换。

## 交付侧一次性准备

- 选择独立、可执行、空间足够、无子挂载的受信目录。父链和工具、Python 3.11 均归 root，无组写、其他写及额外授权。旧树中的 .venv、脚本和上传区文件不得直接执行。不要递归改属主或模式。确保 root 登录环境可以直接定位同一受信解释器。
- 将本仓 deployment/root_move 作为单独审核的 helper/root_move 交付。helper 与两个安装根隔离。helper/instance.json 只接受 source、target、material、python 四个绝对路径及实际 http、tcp 数字端口。该实例计划从 /home/user/Server_AITC/TLSserver 迁至 /srv/aitc/TLSserver。helper、material 与 TLSserver 平级。初次导入前 material 和目标安装根应不存在。
- 交付方经独立可信渠道给出 helper/approval.json，以 AITC-V3.0.1221.0 和 AITC-V3.0.1228.1 为键，各含上传 ZIP 绝对路径 path 与核准的小写 sha256。不得取上传方随附摘要充当核准。导入先私有复制并核验两份，才解析并生成材料清单。版本、环境、依赖或历史来源无法核实时停在此处。
- 旧进程、计划任务、服务管理器、有效环境、Nacos 和实际数据根须现场核实。不接受未知自动拉起或第二个写入者。迁根工具在操作期间检查两个根和端口；两个原版启动锁只约束各自的根，不能阻止外部另行启动旧树。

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

~~~bash
for mode in clean blocked retry recovery full; do
  bash test/verify_root_move.sh "$mode" "$LAB_USER" "$PYTHON_DIR" "$WHEEL_DIR" || exit 1
done
~~~

| 模式 | 必须观察到的证据 |
|---|---|
| clean | 在线准备、最终增删改、同版启动、HTTP 回读、重启、同批回环。仅此项计正常停写窗口 |
| blocked | 1228.1 成功预检后注入默认 ACL，旧进程持续收发，候选许可撤销 |
| retry | 开发版预检后把合成 shared 置为 0777，拒绝、旧许可失效、旧进程继续收发 |
| recovery | 首次启动窗口端口冲突，在同根同版备用副本恢复 |
| full | 并发和旧端仍在线时拒绝、同步中断重试、同版迁根、两次连续升级、日志跨日、回滚后的最新写入和再升级、完整与缺项日包 |

保留 SHA、映射、耗时、进程、批号、摘要、权限分布和 complete。私有 PID、网络和临时根不可用或任一断言未通过均不能计成功。进程 UID 0 映射到宿主非特权账户，SUDO_UID 为 1000。历史版本按固定源码构造合成输入，第三个版本使用本次提交和虚拟编号，不得分发。跨日只推进日志时钟，完整日包使用另备的合成日数据。此专项不能替代原始 ZIP 签收、宿主真实 root、生产 Nacos、无人值守跨夜及现场接收验收。
