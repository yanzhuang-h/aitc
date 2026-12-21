# 模型调用层复用审计

基线 `6f35c33`。当前装配从 [runtime/application.py](../runtime/application.py) 进入统一网关。明确的只读问题直达工具。调查阶段的选工具与证据复核共享端点熔断，周期配时不调用此网关。旧 [模型网关记录](v2_model_gateway.md) 中已退役的周期增强不作为迁移依据。

## 已处理 · 【本地可完成】

| 优先级与分类 | 位置和原有问题 | 对照能力、版本与行为差异 | 处理、收益及剩余风险 |
|---|---|---|---|
| P0 · B | [models/schemas.py](../models/schemas.py) 的 ModelRequest、ModelResponse、ChatCompletionEnvelope、ModelListEnvelope 在校验失败时会把输入片段显示在异常中。[QwenProvider.check_ready](../models/providers.py) 的异常会被应用就绪检查写入日志。 | 本地 Pydantic 2.13.5 的 [hide_input_in_errors](https://docs.pydantic.dev/latest/api/config/#pydantic.config.ConfigDict.hide_input_in_errors) 支持隐藏异常字符串中的输入，仍保留字段路径和错误类型。 | 请求与响应信封各复用一份配置，保持 strict、extra 和重校验策略。后续仍不可向外返回原始异常链、ValidationError.errors() 或模型响应原文。 |
| P0 · D | [OpenAICompatibleLLMClient._open_json](../models/openai_compatible.py) 读取完整 HTTP 错误正文并拼入异常，连接错误也会带出上游原因。 | Python 3.11 的 [HTTPError](https://docs.python.org/3.11/library/urllib.error.html) 具有文件接口和 code，URLError 属于 OSError。无须读取正文或单列重复捕获。 | 关闭错误响应，保留 HTTP 状态、异常分类和因果链。缩小常规日志泄露面，避免读错误正文再次超时。现场需细查上游原因时按时刻和请求标识对照服务端。 |
| P1 · A | [models/openai_compatible.py](../models/openai_compatible.py) 的 _get_json 只被 list_models 调用，_is_retryable 只有 chat 使用。 | Python 3.11 [urllib.request.Request](https://docs.python.org/3.11/library/urllib.request.html#urllib.request.Request) 直接构造 GET。集合成员判断可包含 None。 | 删除两个私有包装。GET 不重试。POST 原可重试集合仍为无状态码的传输错误和 429、500、502、503、504。直接抛出的 socket 超时继续按原路径处理。 |
| P1 · D | [QwenProvider._call](../models/providers.py) 和 [model_attempt](../models/usage.py) 分别判断 HTTP 408、504、直接和包装超时。 | Python 3.11 的 [异常链](https://docs.python.org/3.11/library/exceptions.html#exception-context) 和 URLError.reason 可定位原因。状态分类与重试资格独立。 | 共用 [is_transport_timeout](../models/errors.py)，避免网关与账单口径漂移。普通连接故障、校验失败和业务失败继续分开。 |

用合成错误正文及缺失字段的 HTTP 200 响应复现了两种异常泄露。新增 [test_probe_and_chat_do_not_surface_private_service_body_or_validation_values](../test/test_model_gateway.py) 覆盖就绪探测和对话。六套模型基线共 85 项通过。改后连同旧客户端和熔断器共 98 项通过，统计范围不同。复现可运行下列命令。

```bash
.venv/bin/python -m unittest test.test_model_gateway test.test_model_gateway_integration \
  test.test_model_settings test.test_model_usage test.test_model_usage_http \
  test.test_model_usage_legacy test.test_llm_client test.test_ops_endpoint_breaker
```

## 保留与迁移条件

| 优先级与分类 | 位置和现状 | 官方实现及版本核对 | 收益、差异与风险 |
|---|---|---|---|
| P0 · E · 【本地可完成】 | [agents/ops_agent.py](../agents/ops_agent.py) 的 invoke 给总控单次调用指定零重试和剩余时间上限，选工具阶段允许切备，摘要失败保留已有工具证据。[EndpointBreakers.invoke](../agents/endpoint_breaker.py) 跨请求按端点共享半开探测。 | langchain-core 1.9.4 的 [with_retry](https://reference.langchain.com/python/langchain-core/runnables/base/Runnable/with_retry) 默认最多三次，[with_fallbacks](https://reference.langchain.com/python/langchain-core/runnables/base/Runnable/with_fallbacks) 默认按 Exception 触发。本机源码 langchain_core/runnables/base.py 的同名方法已核对。 | 保留现有编排边界。统一包裹整条调查会重复调用工具或丢失已成功证据。熔断只在单进程共享。计时预算不能强行取消运行中的阻塞 I/O。 |
| P1 · D · 【本地实现、生产验收】 | [OpenAICompatibleLLMClient.chat](../models/openai_compatible.py) 在 Qwen 上保留 chat_template_kwargs，提升 response_format 到顶层，其余历史扩展保留原位。DeepSeek 使用顶层 thinking，兼容附加字段。响应 content 和 reasoning_content 分开解析。 | [vLLM 兼容协议](https://docs.vllm.ai/en/stable/serving/online_serving/openai_compatible_server/)和 [DeepSeek thinking](https://api-docs.deepseek.com/guides/thinking_mode) 有各自约定。ChatOpenAI 对[第三方字段有保留限制](https://docs.langchain.com/oss/python/integrations/chat/openai)。langchain 1.2.0 的 chat_models/base.py 中 init_chat_model 使用 OpenAI 时需 langchain-openai，本机未安装该包。 | 保持现有薄适配。两端隔离探测均完成小型整数对象 json_object 和 json_schema。DeepSeek 的 tools auto 和指定工具成功，当前 Qwen 对这两项返回 HTTP 400，需确认解析器与自动选工具配置。[反向探针](framework_reuse_audit.md) 中 DeepSeek 返回了 Schema 枚举之外的 42，保留宿主校验。 |
| P2 · F · 【本地实现、生产验收】 | [models/openai_compatible.py](../models/openai_compatible.py) 和 [ModelGateway](../models/gateway.py) 仍用 urllib，网关不重复重试。 | 本地 OpenAI SDK 3.46.0 未列入 requirements.txt。核对 openai/_constants.py、[openai/_base_client.py](https://github.com/openai/openai-python/blob/main/src/openai/_base_client.py) 的 _build_request、_should_retry 和 [SDK 重试说明](https://github.com/openai/openai-python#retries)。默认额外两次，涵盖 HTTP 408、409 及更广的 5xx，默认超时 600 秒，extra_body 会合并到请求顶层。 | 暂缓切换。需要连接池或流式能力时，先禁用 SDK 额外重试，逐项对照旧扩展字段位置、超时分类、逐次记账和就绪协议。不能假设部署环境含该 SDK。 |
| P2 · D · 【本地可完成】 | [ModelGateway.invoke / invoke_sync](../models/gateway.py) 各在调用前验证并深复制，另有 ChatCompletionResult 兼容旧客户端。 | Python 3.11 [asyncio.to_thread](https://docs.python.org/3.11/library/asyncio-task.html#asyncio.to_thread) 保持上下文传播。Pydantic 2 的 [model_copy](https://docs.pydantic.dev/latest/api/base_model/#pydantic.BaseModel.model_copy) 可深复制。 | 继续在入队前复制，避免排队时入参被修改。取消调用者不会停止已运行的线程。旧返回类型支持位置参数，直接换成 BaseModel 会破坏调用约定。 |
| P1 · E · 【本地实现、生产验收】 | [model_attempt / model_stage](../models/usage.py) 与 [ModelUsageLog.query](../models/usage_log.py) 记录每次尝试、熔断跳过、降级和不完整用量。 | langchain-core 1.9.4 有 [UsageMetadata](https://reference.langchain.com/python/langchain-core/messages/ai/UsageMetadata)，按模型输出汇总。未发请求的跳过和旧客户端 urllib 传输重试没有逐次 AIMessage。 | 保留传输侧单次记账，业务 Trace 按 call_id 关联。禁止框架回调二次累计。缺失 Token 继续标未知。费用与峰值吞吐仍需服务端对账。 |

本轮未新增模型依赖、升级框架、修改模型调用预算或变更现场参数。真实端点探测和联合评测使用哪些样例，以同轮主报告为准。
