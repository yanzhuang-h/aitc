# 总控会话记忆与空闲整理

当前自然语言查询需要可信会话和人工确认。接口和旧版对照范围以[总控只读调查与人工确认](ops_investigation.md)为准。

**【本地可完成】已实现，默认关闭。** 交警问“08:00 实际发了什么”，再问“为什么这么发”，总控能沿用同一批次重新查证。已保存的历史回答不能代替原始证据。本次实现默认不为生产进程启用会话持久化。

当入口补问路口、日期或时刻时，已启用的会话保留白名单内的待补条件。只回复路口号时优先补齐未完成的问题，独立输入路口号仍查最近上报。候选记录保留批次和时刻，单独回复秒数必须能唯一选定。待补条件不进入长期摘要。缺少可信会话时，不能通过无状态的自然语言请求绕过确认。可另用授权的显式工具及完整条件。

**多轮发送的查证示例。** 在已绑定的会话中问“某路口 08:00 实际发了什么”，若有多批，答复按展示顺序列出至多 12 个时刻及可用的批次 ID。可以回复“第一轮”“第2轮为什么这么发”或“53 秒那轮为什么没用绿波”。选择对应上次列出的记录，每次按原路口、日期、时刻和可用的批次 ID 重新读日志。序号只用于紧接着的选择或纠正，不表示当天第几轮。前端按 `data.rounds` 的原顺序展示，勿自行重排后再用显示序号续问。未绑定会话时请直接回传完整查询条件。

同秒多批时仅凭秒数不能选定。序号与批次冲突时先补问，保留候选。时长相同不代表同批，决策时刻也可能早于发送时刻。Trace 的 `route.choice_index` 从 1 开始，`tool.arguments` 保留实际查询条件。多轮未决时，不能用截断后显示的几条发送明细标记唯一批次。

每个请求使用独立的 `QueryTurn`，会话从中读取最终执行的工具、已校验参数和追踪标识。删减 Trace 展示字段不影响续问。发送文件有坏行、批次不唯一或缺批次 ID 时，不自动把唯一可见行当成完整批次。

### 同一批次的连续查证

在同一会话依次问“1700035 2026-12-15 00:00:35 实际发了什么”“同批经验是否改变绿时”“那这轮为什么这么发”。只有发送记录、决策或用户在上轮候选中选出的唯一批次可以提供定位。中间的学习查询即使缺日记录，也不会抹掉原批次。第三问仍需重新读取决策和发送记录。自然语言每次先提计划、再确认。使用显式工具名和齐全参数时不要求启用模型。

首问定位后，也可一次追问“这轮先查为什么这么发，再查同批经验是否影响绿时”。模型提出有序计划，宿主核验同批条件，确认后由 LangChain 逐项查证。未选定轮次、日期冲突、切换路口或无可用模型时会补问。学习来源日和未经查实的请求参数不能建立配时关联。定位信息不会随长期摘要传递。

### 中断后只补查缺项

首问可以是「1700035 2026-12-15 00:00:35 先查发送，再查同批经验是否影响绿时，然后查绿波建议」。如果发送已唯一定位，后两项因模型超时未查完，响应会给出 `meta.pending_tools` 和 `meta.memory.can_resume=true`。在同一会话用最新轮次发「继续」，或点击观测页的「继续补查」。自然语言续查只为剩余项提议计划，重新确认后执行，不重查已完成的发送。确认请求有自己的查询 Trace，`planned_from` 指向待确认计划的查询。

只保留同批的路口、日期、时刻、批次和待查工具名称。待查项只包括本轮发送、配时依据、同批经验和绿波建议。聚合窗口、独立日期、未确认批次、额外平台秒数等不自动继承。新问题替代上轮待查项，长期主题不保存任务。读取失败仍待查；已读取且确认缺档时返回缺口。只有收到用户继续请求才会重试，继续失败时停在失败项，不自动循环。

## 常驻开发实例

**【本地可完成】** `create_application` 为现有 HTTP 服务装配单用户会话。默认关闭。只适用于一位开发者独占的回环入口，令牌不能共享给多个用户或写进前端代码、浏览器存储和 URL。本机调试页只在当前页面内手动输入。常驻实例保留原有模型、追踪和交通接口，令牌只绑定会话及本机观测，不授予额外业务权限。

启动前配置以下环境变量。服务账户需拥有独立的绝对路径目录，权限为 `0700`，目录置于代码和诊断归档之外。服务会在该目录内使用 `sessions.sqlite3`。以开发实例为例，若 `AITC_DIAGNOSTIC_LOG_DIR` 未指定，整个 `AITC_DATA_ROOT` 都视为归档根，此时会话目录也应放到这个根的外部。

| 变量 | 开发实例约定 |
| --- | --- |
| `AITC_HTTP_HOST` | 仅允许 `127.0.0.1` 启用此绑定 |
| `AITC_OPS_MEMORY_DIR` | 独立私有目录，取消此项并重启可关闭会话 |
| `AITC_OPS_MEMORY_TTL_SECONDS` | 正整数。联调取 `3600`，每次成功保存新一轮后重新计时，读取摘要不续期 |
| `AITC_OPS_MEMORY_TOKEN` | 独立生成一次的 `secrets.token_hex(32)`，由宿主安全注入，禁止复用模型密钥或提交到仓库 |

客户端向原来的 `POST /api/agent/query` 发送下表请求，同时提供唯一的 `Authorization: Bearer <令牌>`。本机试用示例可改用常驻地址和上述令牌。没有 `memory` 的查询仍无状态。无效或重复的凭据无法读取、续写、删除会话，有完整条件仍可查询当轮事实，返回 `unavailable`。未过期时，同目录、同令牌、同归档路径重启后可续问。更换令牌或归档路径后无法接续旧作用域。失去绑定不等于删除旧记录，过期清理由后台任务执行。

生产账号绑定仍由宿主提供。不得把这个开发令牌当成平台用户身份。

## 本机试用

在仓库根目录的 WSL Bash 中运行。下面的 [本地试用入口](../tools/ops_memory_local.py) 只用于单用户本机查证。示例把会话库放在独立临时目录，保留时间设为 3600 秒。运行命令会生成临时随机令牌，不要转发令牌或把它写入代码和日志。

```bash
export AITC_OPS_LOCAL_TOKEN="$(.venv/bin/python -c 'import secrets; print(secrets.token_hex(32))')"
ops_dir=$(mktemp -d)
.venv/bin/python -m tools.ops_memory_local \
  --archive $HOME/projects/aitc-shared \
  --db "$ops_dir/ops.sqlite3" --ttl-seconds 3600 --port 18089 &
ops_pid=$!
```

服务就绪后，在**同一个终端**执行。示例使用本地 11 月 25 日历史材料。没有这批归档时仍会按缺证作答。

```bash
.venv/bin/python - <<'PY'
import json
import os
from urllib.request import Request, urlopen


def ask(memory, **params):
    request = Request(
        "http://127.0.0.1:18089/api/agent/query",
        data=json.dumps(dict(intent="ops_query", memory=memory, **params)).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + os.environ["AITC_OPS_LOCAL_TOKEN"]},
    )
    with urlopen(request, timeout=120) as response:
        answer = json.load(response)
    print(answer["summary"])
    meta = answer["meta"]["memory"]
    print(meta["state"])
    return meta


def resume(meta):
    if meta["state"] != "saved":
        raise RuntimeError("没有可续接的轮次")
    return dict(conversation_id=meta["conversation_id"], after_turn=meta["turn"])


first = ask({"new": True}, cross_id="1700035", date="2026-11-25",
            time="08:00", request_text="实际发了什么？")
second = ask(resume(first), request_text="为什么这么发？")
ask(dict(resume(second), digest=True))
PY
```

试用完毕后执行 `kill "$ops_pid"` 和 `unset AITC_OPS_LOCAL_TOKEN`。停止服务不会删除会话数据库。需要立即清除时，在停止前用下面的删除请求操作。过期会话的物理清理依赖后台任务运行。

## 前端请求约定

**【本地实现、生产验收】** 保持 `POST /api/agent/query`。仅 `intent=ops_query` 显式带 `memory` 时启用。以下为构造示例，`<id>` 替换为首问返回的 `meta.memory.conversation_id`，后续 `after_turn` 必须使用最近一次成功保存的 `meta.memory.turn`。

| 操作 | JSON 请求体 |
| --- | --- |
| 新建并查发送 | `{"intent":"ops_query","memory":{"new":true},"cross_id":"1700035","date":"2026-11-25","time":"08:00","request_text":"实际发了什么？"}` |
| 同批追问 | `{"intent":"ops_query","memory":{"conversation_id":"<id>","after_turn":1},"request_text":"为什么这么发？"}` |
| 查看已整理的主题和证据引用 | `{"intent":"ops_query","memory":{"conversation_id":"<id>","after_turn":2,"digest":true}}` |
| 删除整段会话 | `{"intent":"ops_query","memory":{"conversation_id":"<id>","after_turn":2,"delete":true}}` |

查看摘要与清除只能单独发起，不能捎带查询。参数格式错误返回 HTTP 400。正常响应使用 HTTP 200，分开处理 `data.status` 的业务结果和 `meta.memory.state` 的会话状态。

| 会话状态 | 前端处理 |
| --- | --- |
| `saved` | 保存服务器返回的会话编号和新轮次。业务结果也可能是需补问或证据不足 |
| `pending` / `ready` | 展示 `data.topics` 和 `data.through_turn`。前者说明摘要仍落后，进度为 0 表示尚未整理。查摘要不追加轮次，追问无需等待 |
| `deleted` | 清除当前会话引用，交通原文、配时记录和经验池保持不变 |
| `conflict` | 旧页面的轮次已经过期，停止自动重试，取回最新会话状态或重新开一段会话 |
| `not_found` | 会话已经过期、查无此项或作用域不符，均按不可续接处理 |
| `unavailable` | 无可信绑定、缺少存储、整理线程启动失败或库暂时不可用。完整查询可交付原结果，依赖历史的请求需补充条件。停止续接提示 |

## 显式跨会话续查

**【本地可完成】** 在已有单用户绑定和会话保存功能之上，每段会话单独选择是否参与跨会话召回。普通 `new`、早期版本保存的会话和无状态请求均不参与。以下请求沿用同一令牌与归档。

| 操作 | JSON 请求体 |
| --- | --- |
| 将新会话加入可召回范围 | `{"intent":"ops_query","memory":{"new":true,"remember":true},"cross_id":"1700035","date":"2026-11-25","time":"08:00","request_text":"实际发了什么？"}` |
| 单独查看可续查主题 | `{"intent":"ops_query","memory":{"recall":true}}` |
| 选中一项，另开会话追查同批原因 | `{"intent":"ops_query","memory":{"new":true,"from":{"conversation_id":"<id>","after_turn":2,"turn":1}},"request_text":"为什么这么发？"}` |
| 删除来源会话并取消其召回 | `{"intent":"ops_query","memory":{"conversation_id":"<id>","after_turn":2,"delete":true}}` |

- 首问保存成功时 `meta.memory.remember=true` 表示整段会话参与整理后召回。查看列表无需提供旧会话编号。仅检查同一受信作用域内最近活跃的 16 段已授权且未过期的会话，按会话活跃时间、会话内轮次倒序列出最多 16 个单口主题。若 `data.pending=true`，部分会话尚在整理，仅展示其余已整理到最新轮次的主题。待补问、全路口、歧义、缺证、部分结果和未匹配的查询不用于跨会话续查。
- 每项 `data.topics[]` 给出工具、路口、可用的日期和批次等查证条件、查询追踪编号及 `expires_at`（Unix 秒）。选中后原样回传该项的 `from`，其中 `after_turn` 是来源会话最新轮次，`turn` 是被选中的历史轮次。上表以第 2 轮结束后选择第 1 轮为例。客户端不能自行向 `from` 添加路口、批次或身份。
- 摘要第 2 版在 `cutoff.date` 和 `cutoff.time` 单独保留已核验的北京时间截止点。即使两个截止点命中同一批发送，也会分别展示。升级后，旧摘要从未过期的结构化轮次重新整理，完成前不参与召回。
- 选择主题后询问「截至当时最近一次发送」可按原截止点重新规划。只继承路口且截止条件有歧义时先补问。按原批次查原因沿用实际命中时间。新计划需重新确认并读取证据，不复用旧授权或旧答案。
- 新会话返回自己的编号和轮次，`meta.memory.from` 标明本次指定的来源。仍须明确指代该路口或该批，实际继承字段见 `route.inherited`。普通新会话不读取历史主题。续查只用定位条件重新读原始证据，原始文件已移除时按缺证处理。若来源轮次已更新，返回 `conflict`，请重新选择。过期、已删除、未授权、其他作用域或不可选的主题均返回 `not_found`。
- 查看或续查不为来源续期。新会话默认不参与后续召回。删除来源会话会级联删除其摘要和召回授权，不影响其他独立会话中已经保存的新查证记录。需要一并清除时，按各自最新轮次分别删除。

## 在线学习证据的补问

**【本地可完成】** 用 `{"intent":"ops_query","memory":{"new":true},"request_text":"查在线学习"}` 开始，后续按上表的同会话方式，依次回复“2026-11-25”“1700035”“批次 B1”。日期指学习来源日，可用 `review_id` 指定复核任务。会话只保留当前查询的路口、来源日、批次及复核任务筛选条件。切换来源日时不沿用旧批次或复核任务，切换路口时须重新指定日期。查询条件不证明配时已采用该经验。

缺路口时先补问。用户明确回答“全部路口”或明确提交 `all_roads=true` 时才能查询全表。按批次核对须指定单个路口。全表结果不会把其中第一条路口记录存成用户所查路口，也不会让新查询自动沿用全表范围。

## 会话边界和查证过程

1. [HTTP 入口](../runtime/http_server.py) 由宿主同时注入 `ops_memory=OpsMemory(path, ttl_seconds=..., idle_seconds=60)` 和 `session_scope=resolve_scope`。后者接收 HTTP 请求头，返回经过宿主验证的非空会话作用域字符串，验证失败返回 `None`。服务启动、停止时相应调用 `store.start()`、`store.close()`。旧客户端不带 `memory` 时不读写会话，具名工具和独立 MCP 调用继续自带完整参数。
2. [会话处理](../agent/ops_conversation.py) 分离控制字段和业务参数，核对作用域、会话编号与轮次。[Harness](../agent/harness.py) 仅通过内部参数把上一轮受限记录交给 [OpsAgent](../agent/ops_agent.py)。显式字段和文本冲突时补问。明确指代上一轮且范围一致时，补齐缺失控制条件。切换路口不继承旧时间，改变日期或时刻不带旧批次或观测标识。问“该路口最近一次”会重新查询。
3. 发送查询只读 send 记录。原因追问用原诊断工具核对同批候选、决策和发送证据。若只有日志时刻、无批次，提示补充条件。多个候选时要求选择具体秒或批次，再按原文查证。遇到“下一批”等无法定位的相对时间描述时先补问。追查单条过车优先继承稳定的接收标识，缺标识时需明确指定原记录，避免重新归档后误认另一条过车记录。每轮独立生成 `query_trace_id`，`meta.trace.steps` 的 `route.inherited` 列出继承字段名。原决策的 `trace_id` 和 `batch_id` 仅用于定位。
4. 工具调用期间不持有 SQLite 事务。提交时复核会话仍有效且轮次未变化，防止并发覆盖。存储失败不重复调用已成功的工具。会话状态不进入周期配时、经验池或发送链。

## 本地存储与 Dreaming

[OpsMemory](../agent/ops_memory.py) 使用独立的 SQLite 文件。表 `conversations` 按作用域摘要和随机会话编号管理当前轮次和有效期，`turns` 保存结构化查证条件、状态和引用，`digests` 保存整理版本、进度与主题。新增的 `remembered` 表只保存显式允许召回的作用域摘要和会话编号，旧库首次打开时自动创建空表。只记录白名单字段，不保存原始问答、原始报文、车牌、凭据、内部路径和模型思维。

后台线程在无活跃会话查询且达到空闲时间后分段整理。一次最多处理 32 轮，每轮结构化记录上限 4096 字节。按路口、时段、工具及结果等字段去重，保留最多 16 个近期主题和未解决标志。整理在事务外进行，写入前复核轮次和进度，无法把失效的旧任务写回已删除的会话。摘要供人工回顾和显式选择续查条件。提交新会话前再次校验所选来源、轮次与过期时间。当前没有跨会话自动召回、自然语言长期画像或模型后台训练。

## 验证与后续

```bash
.venv/bin/python -m unittest test.test_ops_session test.test_ops_memory_store test.test_ops_memory_http test.test_ops_memory_recall \
  test.test_round_diagnosis test.test_ops_observation_queries
.venv/bin/python -m tools.eval_ops_agent --output "$(mktemp -d)"
```

- **【本地可完成】** 以 1700035 的 2026-11-25 晨间归档实测，首问定位 08:00:14 发送记录，追问关联同批 08:00:02 候选，两轮查询追踪独立。发送日志和候选文件均含坏行，只能按可解析部分查证。该发送记录仅有日志时间，无法证明现场执行。另用隔离数据、可控时钟和真实 HTTP 覆盖同批追问、歧义选择、切日换口、删除原证据、作用域隔离、轮次冲突、存储不可用、异步整理和删除。旧冻结集单独回归。
- **【需合作方处理】** 生产宿主需提供可验证、随退出失效的会话作用域，剥离客户端伪造的身份字段。客户端只带服务端返回的编号和轮次。单用户本机令牌仅用于开发联调。
- **【本地实现、生产验收】** 确定保留期、备份和清理规则后再启用。现场对比启用前后周期配时内容、顺序、资源占用和查询耗时。平台账号权限和多实例共享另行设计。
