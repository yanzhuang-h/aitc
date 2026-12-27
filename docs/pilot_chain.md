# 原脚本、连续配时与独立查询联调

仅限 Linux 测试机临时环境。核验 SHA 后使用该提交不含 .git 和 .env 的全新 Git 导出、CPython 3.11 全依赖解释器、非特权身份、独立网络命名空间且仅启用 lo。wheels 是测试机离线 wheel 目录。启动前确保 18095、18096、18098、18099 在该命名空间空闲。不要在共享工作目录或已有服务所在的网络执行。

```bash
python -B -m unittest test.test_pilot_chain
python -B -m test.fixtures.pilot_chain "$sha" "$wheels"
```

第二条命令自动创建临时数据根、独立 Agent 版本和虚拟环境。安装仅使用本地 wheel。三次分别演练默认关桥、显式开桥、桥端口被占。每次都通过原预检、tools/start.sh、tools/experience_review.py 和 Server_AITC.py 启动一个临时 Core。Agent 从本轮独立安装启动 agents.plan_cli，MCP 只查授权路口 1700452。开桥组的预检空仓读取另列。任何必检条件不成立均返回非零。以退出码和最后一行 ordered_frames_equal 同时判断结果，保留输出中演练组 JSON 行即可。

开桥组在同一个 Core 进程、同一个 TCP 连接持续执行五批。每批经 TCP 收 FLOW、QUEUE，经 HTTP 收 RADAR，确认进入缓存后才放行原计算。通过原决策日志、结果仓、发送成功记录、回环实收四处核对。每批同时核对全仓帧数和逐字节有序摘要。三个模式使用相同输入，比较每批摘要。

| 北京合成业务时刻 | 目标口条件 | 验收条件 |
| --- | --- | --- |
| 08:30:40 | 方案 1，42/35 | 自然语言生成计划，未确认不读仓 |
| 08:31:30 | 方案 2，50/35 | 本人确认读取新批一次，随后显式直查同批一次，不再次请求模型 |
| 08:32:20 | 方案 2，新批次 | HTTP 模型桩阻塞期间完成收数、入仓、全批回送，Agent 超时后补问，随后解除故障 |
| 08:33:10 | 临时平台时段缺口 | 实际撤下上一批许可，本批该口拒发，其他路口按原规则回送，直查空仓 |
| 08:34:00 | 恢复方案 1 | 独立 Agent 已退出，同一 Core 继续接收新批输入并回送 |

桥关闭及占用组在首批后直查应收到 503，业务单口读取和模型调用均为零。桥持续不可用时仍完成剩余四批。三组各自记录独立批次，不能把不同进程的记录拼为一次通过。

**替换点与边界**。演练复用已安装的全量解释器、临时 .venv 启动包装与安装标记，调用原预检和交接。未编译、未部署正式包。仅在临时副本 runtime/__init__.py 中为原工厂绑定观测器。保留原主循环、决策线程与广播线程，在原 run_once 和 broadcast_once 入口外加门控。演练使用临时平台表、合成输入、单工作线程、固定随机种子、0.2 秒轮询、Core 进程内受控 time.time()。输入按 50 秒步长推进，门控和超时按单调时钟实测。关闭配置同步、预测日程、经验日程和 Core 模型。此项不测生产调度周期、真实交通效果或信号机执行。

**核查方式**。cycles 记录业务时间、各环节单调毫秒、batch_id、真实 decision_trace_id、broadcast_id、目标口配时、撤回批次、成功记录数和帧摘要。queries 保留 query_trace_id、step_id、确认执行的 tool_call_id、模型 call_id 与服务回执。显式直查不生成 ToolNode ID。按 Core 的使用时刻从 reads 和批次关联决策，不把决策 ID 填进查询响应。receipts 是 HTTP 桩收到的请求元数据。usage 仅汇总推理步骤，超时无回执时总 Token 为 null，已知量单列。

**供模型部署方复用**。本命令固定使用临时 HTTP 桩，无真实模型开关。后续若另获授权，在隔离环境使用同一 CLI 和询问入口。由宿主安全注入三种独立凭据及回环模型配置，凭据不写入命令或文件。

```bash
# 仅供另行批准的独立模型联调，当前演练不执行
(cd "$agent" && .venv/bin/python -B -m agents.plan_cli --qwen --core-port 18095 --port 18096 --memory "$private/agent.db")
```

客户端以登录令牌向 POST /api/agent/query 提交 `{"request_text":"1700452 最近一次生成的配时是什么？请查当前结果仓。"}`。核实 `data.plan` 仅含授权口的查询后沿用同一登录，以首轮返回的 `meta.memory.conversation_id` 和 `meta.memory.turn` 作为 `memory.conversation_id` 和 `memory.after_turn`，将 `data.approval` 加入 `action="confirm"` 后作为第二次请求的 `approval`。不要重放其他会话的确认参数。真实推理的服务日志和实际 usage 须单独核验。回退仅撤回本测试及其可选回调，不涉及运行服务。
