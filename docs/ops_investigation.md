# 运维总控只读调查与人工确认

【本地可完成】新客户端接入指南，2026-12-22。只涉及运维查证。周期计算、协调、安全校验、入仓、实际发送均沿用原入口。发出记录只能证明对应日志记录的动作。

## 两条入口

| 请求 | 分派与边界 |
| --- | --- |
| 自然语言 | POST /api/agent/query → AgentHarness.handle_query → ops_query → OpsAgent → _Investigation.propose → ops_plan.prepare/build → 补问或落库后立即返回。确认后重验、LangChain create_agent 逐项执行、按证据停查。 |
| 显式调用 | 常驻实例的白名单工具意图和 MCP tools/call 直接执行注册处理器。工具契约照常校验。明确工具不经规划，不依赖模型。独立本机页面服务只开放 ops_query。 |

此前 a99ed40 会先按规则匹配目标，首问和后续工具还有一次语义拆解。含“别解释原因”的提问可能误查原因，问两件事可能只执行第一项。默认路径已移除这两处选择规则。ops_legacy.py 延迟加载，保留旧版冻结题和对照用例所需的构造参数 ops_planning=False，HTTP 无权切换。旧用例迁移到确认协议后可移除这份对照实现。

## 分工与约束

- agent/ops_prompts.md 的 plan 提示和 agent/ops_plan.py 的 Proposal 表达有序目标、排除项、条件续查、路口、时间、报文类型、指代、歧义。模型只提候选。支持 JSON Schema 的端点用 AITC_OPS_PLAN_FORMAT=json_schema，其他端点返回 JSON 后同样经过严格 Pydantic 校验。模型故障且无可用备用时要求澄清。
- ops_time 与 ops_routing 保留北京时间、字面标识和工具参数检查。目录优先读归档下的 cross_info.json，再读项目 lib。名称来自 cross_name、crossName 或宿主注入的 ops_roads。没有名称时显示编号和缺项。同名先选唯一编号。批次、观测等标识由用户给定并按范围核验，或取自唯一的同批证据。模型不能填入任意工具参数。
- 一次最多四个不同的目标，共享一组查询条件。指定分钟、最近、截至某时、按批次各按工具契约计算。过车支持一分钟，允许查次日迟到日志。合并会丢筛选条件、多个路口或多批不唯一时要求补充。全归档须明确提出且工具允许。
- agent/ops_agent.py 的 _Investigation 执行已确认顺序。只有最后一项可以是条件追查。此时模型只能依据已查状态选择已授权的下一项或结束。必查项不再让模型重排。答案来自工具摘要。没有批次关联证据时不拼接，部分失败保留成功结果，“继续”只提议余项，重新确认。规划和执行各自有 24 秒调查预算，模型单次至多 8 秒，不强制中断已运行的同步工具。
- 每次 HTTP 请求有独立查询 Trace。确认和原计划以 planned_from 关联。模型、工具、用量和降级可在 /ops 核对。查询编号与信控决策 trace_id 分开保存。

## 交互协议

常驻实例需先配置[可信会话](ops_memory_design.md)和模型。使用同一宿主身份，向 /api/agent/query 发送 JSON。以下编号仅用于合成归档。

~~~json
{"intent":"ops_query","request_text":"1900001 2026-11-25 08:00 实际发了什么，顺便查一下这分钟有多少车经过","memory":{"new":true}}
~~~

若 data.status 为 clarify，按提示在原会话补充条件。若为 confirmation_required，展示 data.plan 的路口、北京时间、steps 的 label、time_label、scope、arguments、depends_on、排除项与 notices。前端只把 meta.memory 的 conversation_id、turn 和 data.approval 的 plan_id、version 作为定位信息回传。expires_at 为 Unix 秒。

~~~json
{"intent":"ops_query","memory":{"conversation_id":"替换为返回值","after_turn":1},"approval":{"action":"confirm","plan_id":"替换为返回值","version":1}}
~~~

- confirm 只能认领原计划。cancel 结束。modify 同时给出顶层 request_text 完整替代问题，旧计划先失效，新计划重新确认。勿把计划正文回传为授权。补参、续查与待确认记录分开。
- SQLite 保存作用域、会话、轮次、计划和有效期。计划 ID 绑定内容和轮次，最长五分钟且受会话 TTL 限制。确认在 BEGIN IMMEDIATE 中核对并消费，提交后重建范围、比对路口与工具契约后执行。重复、并发第二次认领、过期、其他会话或存储不可用均不能执行旧计划。等待不占用调查并发或执行预算。
- 选择方案 A。跨请求的暂停点只有查询前一次确认，复用既有会话库即可。进程重启后同一持久库、可信身份和有效会话可认领尚未消费的计划。已消费后进程中断不会自动重新执行，需重新提问。若将来需要跨节点恢复执行中的长任务，再考虑方案 B 的持久化工作流与逐步检查点。

## 本机连接测试机 Qwen3-8B

在同一网络命名空间建立仅回环可见的转发。保持隧道窗口打开。服务器已有授权且模型服务已运行时可用。

~~~bash
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18093:127.0.0.1:18093 aitc-test-50009
~~~

WSL 仓库根目录另开窗口。archive 换成真实存在的隔离归档根目录。模型令牌与页面临时令牌分开，均不写进仓库。启动器只显式连接转发端口，保留本地 .env。

~~~bash
archive="$HOME/projects/aitc-shared"
export AITC_OPS_LOCAL_TOKEN="$(.venv/bin/python -c 'import secrets; print(secrets.token_hex(32))')"
printf '%s' "$AITC_OPS_LOCAL_TOKEN" | clip.exe
read -rs -p 'Qwen 令牌 ' AITC_OPS_QWEN_TOKEN
export AITC_OPS_QWEN_TOKEN
.venv/bin/python -m tools.ops_memory_local --archive "$archive" \
  --db "$HOME/.cache/aitc/ops-local.sqlite3" --ttl-seconds 3600 --port 18089 --qwen-port 18093
~~~

在 http://127.0.0.1:18089/ops 粘贴页面令牌。无 clip.exe 时自行安全传递。用完关闭本机服务与隧道，清理临时令牌。工具读取本机归档，模型服务只处理规划和受限续查。

## 工具边界与独立部署

1. 进程内 Agent 通过 ToolRegistry 的九项诊断工具调用 DataQueryTools、观测和诊断查询。运行缓存、DataHub 与 ResultWarehouse 只在持有对象的进程有效。历史证据依赖本机可见归档。
2. MCP Server 向外暴露已注册的工具。单独启动 MCP 进程无法据此读到主进程的实时结果仓。
3. agents/ops_backend.py 保留进程内 ToolRegistry。外部适配器须使用同一主体的 scope() 和 invoke_scoped(name, arguments, expected_scope=...)。缺目录或修订时拒绝调查，权限变化需重新确认。只接收 ToolResponse 业务数据与摘要，不信任后端会话元数据。详见[装配与授权边界](ops_services_evaluation.md#面向独立部署)。
4. 独立部署优先由 Core 的授权 MCP Server 在本进程查实时仓与缓存。见[三服务边界、专家接口与统一评测](ops_services_evaluation.md)。历史日志可由 Core 读，或使用版本一致的只读快照。还需同步授权、路口目录与契约版本，验证超时、重试、撤权和远端故障。已有[单口回环试点](ops_mcp_pilot.md)，范围限于 `query_latest_plan`。通用跨主机传输、多用户账号授权和多实例恢复尚未开放。

## 验证

~~~bash
.venv/bin/python -m unittest test.test_ops_approval test.test_ops_planning test.test_ops_backend test.test_ops_membership_scope test.test_ops_session
# 真实模型题组，用上述隧道与令牌。旧版复现见 evaluation/eval_ops_planning.py 开头。
out=$(mktemp -d)
for split in dev holdout transfer; do
  AITC_MODEL_API_KEY="$AITC_OPS_QWEN_TOKEN" .venv/bin/python -m tools.eval_ops_planning \
    --port 18093 --split "$split" --out "$out/$split.json"
done
~~~

对照使用相同合成归档，经 HTTP 查询并模拟确认。旧版为 a99ed40。六道开发题中，旧版第 2、3 题误查原因，第 4 题漏查过车。新版六题最终均正确。最初留出的八题首次通过六题，补充四题首次通过三题。调整提示后所有题均用作回归。下表不能外推未见问题或现场准确率。

| 指标 | 旧版 | 新版回归 |
| --- | ---: | ---: |
| 端到端及有序工具选择 | 12/18 | 18/18 |
| 实参 | 14/17 | 17/17 |
| 多目标 | 1/3 | 3/3 |
| 否定误查 | 2/5 | 0/5 |
| 无依据归因 | 0/3 | 0/3 |
| 确认 / 补问 | 0 / 2 | 18 / 1 |
| 工具调用 / 模型调用 | 18 / 14 | 21 / 19 |
| Token | 4165 | 20127 |
| P50 / P95 毫秒 | 14.97 / 1063.77 | 1325.50 / 2233.54 |

18 题共 19 次用户输入，含跨轮追问。耗时不计人工等待。另用 Chromium 验证页面确认前零业务工具，确认后按序读取发送和过车两项。合成路口数据仅用于验证协议与证据边界。

## 连续调查的时间语义

每次新追问仍展示计划并要求人工确认。宿主从会话中提供可用指代，模型选择目标，程序重新核验路口、时间和批次。计划的每个步骤按自身语义展示北京时间。

| 用户要求 | 可继承的内容 | 拒绝或补问条件 |
| --- | --- | --- |
| 补充路口或日期 | pending 只延续待补项，完整登记名可由目录核验 | 名称重名、编号冲突、否定原目标 |
| 仍查这个路口，换个时间 | road 只取路口，另给新时间 | 前次有限定截止点，追查最新记录却未明确时间范围 |
| 截至刚才的时间，查最近发送或上报 | cutoff 只带路口和原查询截止点 | 不用命中记录的时间替代截止点，不能转成配时批次 |
| 刚才过车那一分钟发了什么 | window 取同口同分钟，整分零秒转换成分钟范围 | 跨两个自然分钟须补问，过车本身不能证明计入了某批 |
| 那一轮为什么这样配 | round 只沿用已核实的批次，发送后另查过车仍可保留同窗的唯一定位 | 多批次、换口、日期或所选轮次矛盾 |
| 继续上次没有完成的项 | continue 重新确认剩余目标，在同批范围内补查 | 不重做已成功部分，不扩大范围 |

截止点和轮次锚点仅用于当前会话续查。缺档可保留用户请求条件，不凭缺档记录推断执行。参见[复杂调查评测](ops_services_evaluation.md)。

### 4A 证据边界

截至某时的查询可以命中前一天。查同批原因使用命中日期和批次，追问原截止点使用原始查询条件，即使中途只重试了查因步骤。只继承路口却未说明是否沿用截止点时先补问。外部来源或修订变化时丢弃旧指代与续查条件。按分钟查发送只接受窗口内的记录，明确批次且归档核实同批晚发时沿用原例外。

结果仓直查只说明入仓。查因区分未查发送、日志缺失和查过但没有同批发送。发送摘要提示核对平台回执及设备回读。独立配置缺项与按 road_info 已检查的阶段分别列出。监控按已知用量累加，缺用量的请求总数仍为未知。离线新增夹具在 test_ops_anchor、test_ops_evidence_gaps、test_ops_planning 和 test_ops_monitor，与原 92 题分开。
