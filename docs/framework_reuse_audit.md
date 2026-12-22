# AITC 框架复用审计与验证

当前自然语言查询需要可信会话和人工确认。接口和旧版对照范围以[总控只读调查与人工确认](ops_investigation.md)为准。

2026-12-21，基线 `6f35c33`（#221），最终代码 `22b28cb`，其后仅更新说明。范围是总控查证和公共工程能力。合并记录、版本出包与现场验收分别管理。

先读 [当前架构](v2_current_architecture.md) 开头和本文。专项表是本报告的一部分，分别列出实现位置、安装版本、官方依据、替换差异、取舍及验证。

- [工具、注册表与 MCP](audit_tools_reuse.md) 涵盖注册、参数、权限及真实 stdio。
- [模型网关](audit_model_reuse.md) 涵盖传输、失败分类、SDK、兼容参数和用量。
- [后端与基础设施](audit_backend_reuse.md) 涵盖 HTTP/TCP、定时任务、配置、缓存、序列化及全部依赖。

分类 A 删除，B 原生替换，C 官方扩展，D 薄适配，E 保留领域实现，F 暂缓。P0 正确性和隔离，P1 明确复用机会，P2 需适配的复杂逻辑，P3 低收益或长期方案。未另标注的工程项均为【本地可完成】。

## 1. 运行事实与决策

- [Server_AITC.main](../Server_AITC.py) → [create_application / AITCApplication.start](../runtime/application.py) → [PeriodicDecisionPipeline.run_once](../runtime/decision_pipeline.py) → 单口候选、全局协调、安全校验、结果仓和发送前复核。可选模型探活在后台，强制就绪配置仍能阻止启动。运行中的周期决策没有模型依赖。旁路建议不能替代实际发送，TCP 写入不能证明信号机执行。
- [HTTP](../runtime/http_server.py) → [AgentHarness.handle_query](../agents/harness.py) → [resolve_query](../agents/ops_routing.py) → [OpsAgent.run](../agents/ops_agent.py)。条件冲突或缺项先补问，明确查询直调。仅未定的工具选择和多步查证进入 LangChain。MCP 诊断显式指定工具，沿用同一业务入口。老接口经 `handle` 及独立工具注册，权限没有并入总控。
- 基线已经使用 `create_agent` 和 `ToolNode`。没有第二个在外部反复调图的 Python 循环。问题在于每次查询都定义一套模型类、工具和可变闭包，重新编译图，原 `bind_tools` 也不使用框架绑定结果。新版只复用程序，把运行上下文、条件、证据、工具处理器和模型留在本次调用里。
- [旧阶段设计](v2_langgraph_harness.md) 中的周期状态图及 Planner、Reviewer 已退役。当前 [查证](ops_round_diagnosis.md)、[会话](ops_memory_design.md)、[用量](model_usage.md) 和 [学习诊断](ops_learning_monitor.md) 可由代码与测试互证。历史设计、旧验收数字和待办不作为上线依据。

### 运行时与隔离

在 WSL 的 Python 3.11.16 环境查验 `.venv/lib/python3.11/site-packages`。LangChain 1.2.0 [factory.py](https://github.com/langchain-ai/langchain/blob/langchain%3D%3D1.2.0/libs/langchain_v1/langchain/agents/factory.py) 的 create_agent、ToolNode、StateGraph、bind_tools 和 model_node 位于 541、775、864、1083、1116 行附近。LangGraph 1.0.5 [runtime.get_runtime](https://github.com/langchain-ai/langgraph/blob/1.0.5/libs/langgraph/langgraph/runtime.py) 第 132 行，prebuilt 1.0.5 的 tool_node.py 第 1517 行定义 ToolRuntime。框架介绍见 [Agents](https://docs.langchain.com/oss/python/langchain/agents)、[工具](https://docs.langchain.com/oss/python/langchain/tools) 和 [上下文](https://docs.langchain.com/oss/python/langchain/context-engineering)。

| 分类 | 位置及原有问题 | 本版可用能力与实际差异 | 处置、收益与限制 |
|---|---|---|---|
| P1 C | [OpsAgent._investigate](../agents/ops_agent.py) 构建图、创建 DiagnosticModel 和多个 nonlocal 闭包，类和请求绑定。 | create_agent 支持 context_schema，AgentState 负责 messages，Runtime 提供调用上下文。 | 已将 select / review / execute 提取为 _Investigation 的方法，由 [evidence_agent](../agents/ops_runtime.py) 按只读工具名称和描述缓存一份图。处理器不同也可复用。冷启动并发可能重复构建，签名频繁交替会淘汰缓存。 |
| P0 C | 原工具依赖闭包传递宿主，无框架工具调用 ID 进入业务追踪。相同的占位消息不能用作不同查询的模型缓存键。 | [@tool、ToolRuntime](https://docs.langchain.com/oss/python/langchain/tools) 自动注入上下文和 tool_call_id，ToolNode 回填 ToolMessage。langchain-core 1.9.4 的 BaseChatModel 支持 cache=False。 | 已用 _read_tool 绑定静态名称，通过 ToolRuntime 取参数和宿主，记录实际 ID。关闭此适配器的模型结果缓存。图内仅传占位消息、动作和状态。每步只接受一个动作，不能据此开放同请求并行写上下文。 |
| P1 D | [_EvidenceModel.bind_tools / _generate](../agents/ops_runtime.py) 需要把 JSON 动作变成工具调用。 | BaseChatModel 可返回 ChatResult 和 AIMessage。JSON 端点没有 provider tool_call_id。原生消息构造器 tool_call 也需要调用 ID。 | 已实际绑定并复核工具名，生成一次 ID 贯穿 ToolNode 和 Trace。模型无权填入业务参数。若以后统一为原生 tool calling，优先透传服务端 ID，须重测重放和重复调用。 |
| P1 E | [_Investigation.available / _link_evidence / result](../agents/ops_agent.py) 维护本轮批次、过车标识、已查集合及部分结果。 | LangGraph 的 [StateGraph](https://docs.langchain.com/oss/python/langgraph/overview) 与 Command（types.py:349）能传递更新和跳转，不能证明同一批、数据完整或工具应否重查。 | 只保留一套业务判断，框架负责节点推进。首次过滤必须保留用户条件。多轮不唯一、FLOW 不唯一或跟问时间独立时禁止拼接。结果失败要区分没有证据和已有部分证据。 |
| P2 D | [AgentHarness._register_intents / handle_query](../agents/harness.py)、[IntentRegistry.register](../agents/registry.py)、[ToolRegistry.invoke](../app/core/tool_registry.py) 看似都做分派。 | BaseTool 统一的是工具调用。意图还包含旧业务入口，HTTP 需要补问，MCP 需要协议级发现和校验。 | 只读意图沿用注册工具自动装配，保留两个不同边界，避免把控制、配置或批处理工具交给模型。以后新增工具须同时查三类入口的可见集合。 |

### 预算、失败与中间件

已查 [官方内置中间件](https://docs.langchain.com/oss/python/langchain/middleware/built-in) 和 [自定义钩子](https://docs.langchain.com/oss/python/langchain/middleware/custom)。本机 `langchain/agents/middleware/types.py` 中 AgentState 在 304 行，AgentMiddleware 以及 before_agent、before_model、after_model、wrap_model_call、after_agent、wrap_tool_call 在 330–539 行。下列内置类在 1.2.0 均可导入。

| 分类 | 位置及问题 | 同名能力及行为差异 | 处置、收益与限制 |
|---|---|---|---|
| P0 E | [_Investigation.invoke / select](../agents/ops_agent.py)、[EndpointBreakers.invoke](../agents/endpoint_breaker.py) 区分主备、同端点冷却、协议错误、半开探测。 | model_retry.py 的 ModelRetryMiddleware 和 model_fallback.py 的 ModelFallbackMiddleware 处理模型节点异常。本项目一次模型节点可切主备，也可能只判断终止且零网络。 | 保留选工具时的有限切备，摘要失败直接交付证据。每次 max_retries=0，单次 timeout 取 8 秒与剩余预算较小者。禁止多层重试。共享熔断器只管端点，不持有会话。 |
| P0 E | [_Investigation.next_tool / review / execute](../agents/ops_agent.py) 处理重复调用、末端工具、失败与结果保留。 | model_call_limit.py 和 tool_call_limit.py 支持 ModelCallLimitMiddleware、ToolCallLimitMiddleware 的 run_limit，计数器不认识同批约束。ToolRetryMiddleware 默认还可追加两次尝试。 | 最多四个不同工具，24 秒共用等待预算，recursion_limit=12 仅防图失控。保留到期和失败处理，避免重复扫描。已开始的同步 I/O 不能靠这个时限强制杀掉。 |
| P2 F | [available、_summary_contract](../agents/ops_agent.py) 已动态过滤工具，若原样叠加 Middleware 会有两份规则。 | wrap_model_call 可用 request.override 过滤工具，wrap_tool_call 可拦截执行。before/after_agent 和 before/after_model 只覆盖进图的请求，显式直查不会触发。 | 暂不挂额外中间件。未来有原生多动作模型时，可由同一个 available 生成请求级集合，执行前继续校验。迁移须证明拒绝超范围参数、失败不丢证据、直查不增加模型调用。 |
| P2 D | [ModelGateway.invoke / invoke_sync](../models/gateway.py) 与 [HTTP._dispatch_generate](../runtime/http_server.py) 同时存在同步、异步和并发门限。 | asyncio.to_thread 和 MCP SDK 能卸载阻塞工作，无法取消已执行的同步传输。 | HTTP 沿用请求线程和配额，MCP 诊断交 SDK 工作线程。无嵌套事件循环。遇到工作线程耗尽或归档争用，应先量队列延迟再决定是否改异步客户端。 |

## 2. 协议、记忆与追踪

### 结构化输出与兼容性

在两端各用相同的无业务数据探针，要求只输出整数 7 或调用一次虚拟 read_code，校验返回内容和参数，未执行任何现场工具。两端均关 thinking。Qwen 用 chat_template_kwargs.enable_thinking，DeepSeek 用 thinking.type。保留 reasoning_content 字段的协议兼容，诊断不回传隐藏推理。协议测试和任务测试分开计数。

| 实际测试端点 | JSON 对象 | 单字段 json_schema，strict 请求 | tools 自动选择 | 指定工具 |
|---|---|---|---|---|
| 测试机 Qwen3-8B / vLLM | 200 符合 | 200 符合 | 400 提示自动工具选择和解析器 | 400 提示工具解析器 |
| 开发机配置的 deepseek-flash | 200 符合 | 200 符合 | 200 一次匹配 | 200 一次匹配 |

**冲突复测。** 上表正例的提示本身提供了目标值。追加负对照，提示要求返回 `{"code":42}`，Schema 仅接受 `{"code":7}`，`strict=true`。在普通 json_object 模式两端都回 42。换成 json_schema 后，Qwen 回 7，DeepSeek 仍回 42，四次都是 HTTP 200。实际端点至少有一次未强制遵守枚举。不能仅凭 HTTP 成功或模型名移除宿主校验。复测没有切换线上协议或重试策略，单次结果不代表全部模型版本与约束。

未发现需要增测的第三个已配置总控服务。未修改服务启动参数。对照 [vLLM 结构化输出](https://docs.vllm.ai/en/latest/features/structured_outputs/)、[DeepSeek JSON](https://api-docs.deepseek.com/guides/json_mode) 和 [工具调用](https://api-docs.deepseek.com/guides/tool_calls)。

| 分类 | 位置与问题 | 当前版本与能力差异 | 取舍、收益与限制 |
|---|---|---|---|
| P0 B | [qwen_agent._parse_json_response](../agents/qwen_agent.py) 中同一对象两个 tool_name 会静默取后者，宿主看到的已是单键。 | Python 3.11 [object_pairs_hook](https://docs.python.org/3.11/library/json.html#json.load) 在 dict 折叠前处理键。Pydantic 验证已折叠的 dict 无法还原。 | 已提取并复用 [unique_keys](../lib/_local_json_store.py)，配置读取仍用相同函数。首选动作拒绝歧义，按现有策略切备或补问，续查保留结果。旧模型解析仍兼容 think 块、代码围栏和夹带说明的单个对象。 |
| P1 A | [QwenSignalTimingAgent / QwenToolRouterAgent](../agents/qwen_agent.py) 两个静态方法仅转发解析。 | 同模块普通函数足够。模型动作和交通原文的容错要求不同。 | 已删除转发方法。仓内无外部调用者。保留旧入口的默认动作语义，不能沿用到只读查证。 |
| P1 D | [_summary_contract / _summary_action](../agents/ops_agent.py) 同时构造提示与动作约束。 | 1.2.0 [ProviderStrategy、ToolStrategy](https://docs.langchain.com/oss/python/langchain/structured-output) 在 structured_output.py:246、181。前者需服务端支持，后者会使用工具表示结构化结果，还可触发纠错。core 1.9.4 的 with_structured_output（chat_models.py:2633）依赖相应模型绑定能力。 | 继续按端点设置摘要格式，服务端可选 json_schema。当前 bind_tools 只接受业务工具，不能当成通用模型适配器。用 response_format 替换会混入额外动作或改变重试次数。先通过真实多步和故障用例再评估。 |
| P1 E | [select / review](../agents/ops_agent.py) 必须拒绝字段混用、越权、伪造参数、重复编号及不完整排列。 | Pydantic 2.13.5 [TypeAdapter](https://docs.pydantic.dev/latest/concepts/type_adapter/) 与 [model_json_schema](https://docs.pydantic.dev/latest/concepts/json_schema/) 可描述静态结构。当前可选工具和句子个数逐步变化，布尔值不能混作序号。 | 信封交 Pydantic，动作语义留宿主。动态生成多个模型会重复当前检验，也会改变错误分类。扩展动作前同步测试提示、Schema 和宿主判定。 |
| P0 D | [AITCApplication._check_llm_ready](../runtime/application.py) 原样打印连接地址和上游异常。 | [endpoint_id / model_label](../models/usage.py) 已提供标识，Python 3.11 支持显式异常链。 | 已改为端点代号、受限模型名及失败类型。必需模型失败时只向上连接同类网关异常及 HTTP 状态码，原始上游文本不进入启动栈。代价是需按时间及端点核对服务日志。 |
| P2 F | [QwenSignalTimingAgent._choose_action / _summarize_answer](../agents/qwen_agent.py) 各有一个宽捕获后静默回退。[list_online_configs](../lib/online_intersection_config.py) 枚举旧路口时也可能静默略过。 | Python 可捕获具体异常，框架无法推断兼容调用方如何看待缺项。 | 先确认旧调用量、可接受的日志及缺项标识，再缩窄异常。删除会改变旧客户端的失败语义。不得以这三处为由改动正式配时。 |

### 哪些信息可以跨轮

安装源码对照 LangGraph 1.0.5 的 graph/message.py:307，以及 langgraph-checkpoint 3.0.1 的 checkpoint/base、store/base 中的 BaseCheckpointSaver 和 BaseStore。参考 [短期记忆](https://docs.langchain.com/oss/python/langchain/short-term-memory) 和 [LangGraph 持久化](https://docs.langchain.com/oss/python/langgraph/persistence)。

| 分类 | 位置、现状与风险 | 可用能力与差异 | 取舍、收益与限制 |
|---|---|---|---|
| P0 E | [handle_conversation / _command](../agents/ops_conversation.py)、[OpsMemory.query / _append](../agents/ops_memory.py) 记录条件、候选与 after_turn，宿主提供 scope。 | MessagesState 维护消息，Checkpointer 还可按线程恢复步骤，但线程号不提供归属、过期和并发写入保证。 | 保留版本核对和重读。不得让上轮回答替代当前发送、版本或执行反馈。冲突按原契约补问，持久化默认关闭。 |
| P1 D | [local_session / dev_session](../runtime/ops_session.py)、[OpsMemory.compact_once / recall / delete](../agents/ops_memory.py) 处理宿主绑定、本地 SQLite 和空闲整理。 | Store 可按 namespace 组织长期数据，仍要实现范围、来源轮次、TTL、撤销与清理。 | 暂用已有存储，只召回用户允许的主题条件。保留本机和开发入口差异。跨进程账户隔离【本地实现、生产验收】须有可信身份来源。 |
| P0 E | [RuntimeRepository.query](../datahub/repository.py)、[diagnose_round](../agents/round_diagnosis.py)、[learning_evidence / _batch](../datahub/learning_evidence.py) 分别读取交通时序、决策历史、经验池与版本。 | Checkpointer 保存的是执行状态。FLOW 的 ts、收到时刻、发布版本和执行回读各有独立证据。 | 数据仍归业务服务。总控只使用本轮摘要及引用，正式经验更新与对话无关。归档缺失仍须说明缺口。 |
| P2 F | [OpsAgent._investigate](../agents/ops_agent.py) 当前无需暂停恢复，短生命周期内留有局部结果。 | checkpoint 可做中断恢复，不能保证恢复时原始材料、配置权限和批次仍有效。 | 无长任务先不持久化调用图。以后需要跨进程恢复时再补验证版本与幂等。 |

### 只记一次模型消耗

| 分类 | 位置与问题 | 版本与能力差异 | 处置、收益与限制 |
|---|---|---|---|
| P0 E | [query_trace / step / _observations](../agents/ops_trace.py) 也覆盖直查、补问、证据、回放及故障，导出失败不影响答案。 | langchain-core 1.9.4 的 [RunnableConfig](https://reference.langchain.com/python/langchain-core/runnables/config/RunnableConfig) 能传 callbacks、metadata。Langfuse 3.10.7 [CallbackHandler](https://langfuse.com/integrations/frameworks/langchain) 支持 on_tool_start / on_llm_end（本机 641、905 行），只能看进图的部分。 | 继续由 AITC 生成 query_trace_id，连接 batch_id 和 decision_trace_id。避免追踪全量消息、漏直查或另开一条平行 Trace。导出故障维持本地记录。远端展示未验收。 |
| P1 C | [OpsAgent._execute](../agents/ops_agent.py)、[OpsMonitor.record](../agents/ops_monitor.py) 原先看不到图里哪次调用产生该工具结果。 | ToolRuntime 提供调用标识，内置 LLM usage_metadata 不能表示一次节点里主备两次请求或跳过。 | 透传 tool_call_id 到本轮 Trace 和面板白名单。实际请求沿用 [model_attempt](../models/usage.py) 的 call_id，Token 缺失标未知。无模型直查不虚构模型 ID。 |
| P2 F | [ModelUsageLog.query](../models/usage_log.py) 与可选 Langfuse 导出可能被误当成两套计量。 | 本机 Langfuse CallbackHandler.py 的 _parse_usage可从多种响应结构提取 Token。当前适配模型输出是动作，不能据此还原服务端调用。 | 保留网关计量。以后接入原生模型，只允许一个环节记账，需逐调用对齐响应 ID、重试、缺失用量、脱敏及导出失败。 |

### 参考项目与范围

[Deep Agents 的 graph.py](https://github.com/langchain-ai/deepagents/blob/main/libs/deepagents/deepagents/graph.py) 最终把工具、中间件和 context_schema 交给 create_agent。这里复用同一装配边界，未引入其文件、规划或子 Agent 工具。[OpenAI Agents SDK 的 Runner](https://github.com/openai/openai-agents-python/blob/main/src/agents/run.py) 单独判定 max_turns 和终止原因，启发我们区分运行步数、业务工具数与推理尝试。[FastAPI 社区实践](https://github.com/zhanymkanov/fastapi-best-practices) 的阻塞 I/O 示例用于复核 MCP 的线程调度，未引入新 Web 框架。外部 main 仅用作设计参照，依赖选择按本机安装源码。

## 3. 可复查结果

基线和最终版本均先检查依赖和编译，再跑仓库四组 unittest。主目录 1108 → 1118，三个子目录仍为 233、9、44。新增用例覆盖请求隔离、重复键、Schema 隔离、MCP 阻塞、私有日志、缓存头、监听启停和调度注册。未删除旧断言或调整评分规则。LangGraph checkpoint 3.0.1 提示 allowed_objects 的未来默认值将变化，当前没有开启图检查点，无需为消除提示改持久化设置。

开发中有两次完整回归阻止了行为漂移。第一次缺本地会话退出时需要的监听线程引用，恢复了线程句柄和 join。第二次强制探活抛错时丢失网关异常类型，恢复可分类的异常原因及状态码，并用私有标记验证常规堆栈不含原始探活响应。最终结果以修正后的全量运行和 CI 为准。

另在临时目录用 Cython 3.3.1 编译 19 个变动源码模块，复用发布脚本中 MCP 入口映射，逐个检查加载自 .so，运行相关 291 项测试通过。未生成发布包，未校验其余未改模块的完整编译产物。真实 MCP stdio 对基线和新版分别拉取只读、统一清单，9 和 19 个工具序列化定义逐项一致。query_runtime_history 必填 kind，limit 为整数 1–100，detail 为 summary 或 full。合法和非法调用见 [MCP 测试](../test/test_mcp_server.py)，工具可见性与工作线程隔离见 [契约测试](../test/test_diagnostic_tool_contracts.py)。

### 同题前后对照

以 [eval_ops_agent](../tools/eval_ops_agent.py) 真实入口逐题比较。两份题集哈希前缀分别为 `a4a9fbf92` 和 `1985430c6`。前后各组案例 ID、逐项断言、最终摘要、实际工具顺序、调用次数和已知 Token 均一致，未出现由对变错或由错变对。下表只将有变化的耗时写成前后两列数。选工具和证据摘要只统计评分器适用的题，二者分母不能外推到所有查询。

| 模式 | 正确 | 选工具 / 证据摘要 | 无据归因 | 断言通过 | 工具 / 模型 | 超时 / 失败步骤 | 已知 Token | P50 毫秒 前→后 | P95 毫秒 前→后 |
|---|---|---|---|---|---|---|---|---|---|
| 离线冻结集 | 60/60 | 4/4 · 4/4 | 0/24 | 434/434 | 55 / 24 | 5 / 9 | 未提供 | 1.87 → 3.34 | 15.46 → 8.64 |
| 离线续查 | 4/4 | 3/3 · 3/3 | 0/2 | 39/39 | 6 / 6 | 0 / 0 | 未提供 | 13.16 → 10.08 | 361.75 → 774.60 |
| Qwen3-8B 自然语言 | 4/4 | 4/4 · 4/4 | 0/1 | 40/40 | 4 / 8 | 0 / 0 | 2406 | 359.38 → 361.68 | 596.54 → 603.81 |
| Qwen3-8B 续查 | 4/4 | 3/3 · 3/3 | 0/2 | 39/39 | 6 / 6 | 0 / 0 | 1604 | 198.77 → 197.53 | 543.63 → 533.97 |
| DeepSeek 自然语言 | 4/4 | 4/4 · 4/4 | 0/1 | 40/40 | 4 / 8 | 0 / 0 | 2220 | 686.99 → 1205.90 | 1068.70 → 1881.57 |
| DeepSeek 续查 | 4/4 | 3/3 · 3/3 | 0/2 | 39/39 | 6 / 6 | 0 / 0 | 1421 | 342.82 → 536.04 | 1033.97 → 1677.17 |

- 离线 60 题含 2 条 11 月 25 日历史脱敏摘取、1 条 11 月 27 日平台观察及隔离输入、57 条构造题。连续查证 4 题均为脱敏构造，其中 1 题直查。模型桩 24 和 6 次调用均无真实 Token。离线的 9 个失败步骤包含 5 次超时，都是故障场景，评分要求正确降级。例「模型-07」先成功查 query_round_send，摘要超时，return 保留工具摘要，stop_reason 为 use_tool_result，只执行一次工具。
- 两个真实端点各跑相同的 4 道自然语言题及 4 道续查题，Qwen 摘要用 json_schema，DeepSeek 用 prompt，均禁用备用。每端每版 14 次网络推理都有响应 ID 和用量。分别为 4010 和 3641 Token，不包含独立协议探针。真实调用使用脱敏输入，现场交通效果仍待验证。代码版本为 `ec2df1a`，后续 `22b28cb` 只改启动失败的异常链及其测试，评测不执行应用探活。离线题与完整测试已在后者重跑。
- 每组仅 4 题，P95 在这里就是最慢题。中间版本 DeepSeek 自然语言-04 有一次 4114 ms，Trace 显示摘要占 3595 ms，工具约 1 ms。最后一次该题 908 ms。未能把模型响应波动归因为框架。离线续查最慢为该进程首个进入模型路径的「续查-经验」。采样受冷启动和同期任务影响，不承诺 SLA。
- 另做本机交叉对照，先导入 LangChain，ABBA 顺序重复两组，基线与新版各 4 个进程。每进程真实本地 HTTP 31 次，固定 3 次模型桩调用、查发送和原因 2 个工具，断言定位成功。每进程构图 31 → 1。每版 4 次首次请求的中位数 50.27 → 91.52 ms，120 次后续请求 P50 为 33.24 → 12.15 ms，P95 为 36.57 → 14.05 ms。短命进程未必受益。此优化不减少实际模型推理次数。

### 代码规模和复现

从 `6f35c33` 到 `22b28cb`，生产源码 19 文件 +417/−444，净减 27 行。测试 8 文件 +236。requirements.txt 的 11 项均未变。按 Python AST，ops_agent.py 及新文件 ops_runtime.py 合计 500 → 541 行，最长函数 261 → 53 行。_investigate 从 261 → 12 行，内嵌类和函数 11 → 0，两个文件 nonlocal 4 → 0。新增代码用于状态隔离、真实绑定和调用关联，未靠压缩行数衡量收益。

排除路径段 test、tests 后，逐文件扫描 268 → 269 个跟踪的 Python 文件，裸捕获及 Exception/BaseException 179 → 177，单条 pass 4 → 3。字面 json.loads / load / dumps / dump 调用分别 102 / 55 / 101 / 42，未增减。计数不证明逻辑重复，配置、TCP 帧、回放、记忆、账单和模型动作的错误语义不同。别名、动态导入、未纳入版本控制的脚本和第三方调用不在计数保证内。

```bash
python=.venv/bin/python
"$python" -m pip check
"$python" -m compileall -q app datahub control agents models safety runtime infra
for suite in test lib/data_ANS/tests lib/control_functions/tests lib/control_functions/global_processors/tests
do
    "$python" -m unittest discover -s "$suite" -p 'test_*.py' || exit 1
done
out=$(mktemp -d)
"$python" -m tools.eval_ops_agent --output "$out"
"$python" -m tools.eval_ops_agent --loop --output "$out"
"$python" -m unittest test.test_ops_runtime test.test_ops_evidence_loop test.test_ops_eval test.test_mcp_server test.test_diagnostic_tool_contracts
```

在已授权、配置好模型的隔离环境运行真实题时，对上述两条 eval 命令另加 `--live`。使用各自独立的输出目录。记录模型、thinking、摘要格式、备用和版本。真实模型可能计费。不要读取或上传生产凭据、报文和经验池。

## 4. 后续验收

1. **P0 F【需生产数据】** 先核实 [路径预读与设置读取差异](audit_backend_reuse.md)。只需脱敏的路径配置形式及进程最终解析的目录，无需整份环境文件。对照显式环境变量、引号、注释、导入顺序后，确认两处指向同一目录才合并解析。
2. **P1 F【本地实现、生产验收】** 用有代表性的脱敏大归档测并发和冷启动，核验主备超时、按请求隔离、服务端 Token、远端 Langfuse 及调用历史脱敏。比对同一批次的候选、入仓和发送前结果，有执行结论时须另取现场回读。
3. **P2 F【本地可完成】** 只有测试端点启用了相同工具协议，才试验去掉 JSON 动作转换。优先以现有两套题和主备故障注入对比原生消息与当前方案。不得扩大工具集合，重复调用和错误归因不能增加。不提前引入额外 SDK、检查点或基础设施。
