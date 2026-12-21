# 工具与 MCP 契约复用审计

基线 `6f35c33`。默认 MCP 进程在 `build_unified_registry` 中组装 19 项，含历史控制工具。只读进程以 `--diagnostics-only` 启动，只装配 9 项。总控 HTTP 的 `OpsAgent` 仅允许诊断集。三种入口各自限制调用范围，注册表不承担授权。新增模型工具必须先确认其可见范围。

## 已处理 · 【本地可完成】

| 优先级与分类 | 位置、原实现和问题 | 能力、版本与差异 | 处理、收益及剩余风险 |
|---|---|---|---|
| P0 · B | [ToolRegistry.register](../app/core/tool_registry.py) 只浅复制参数字典。两个注册项共用约束时，一处修改枚举会污染另一处。 | Python 3.11 的 [deepcopy](https://docs.python.org/3.11/library/copy.html) 可隔离嵌套 JSON Schema。冻结的 ToolSpec 仅阻止属性重新赋值。 | 注册时深复制参数，函数与服务对象仍按引用绑定。注册成本略增。内部 all_specs() 返回的单个契约仍是可变对象，调用方应只读。 |
| P1 · C | [MCP 服务的 _tool_callable](../agents/mcp_server.py) 以前为同步归档扫描加 async 外壳，SDK 会直接在事件循环上执行，影响其它请求。 | MCP 2.3.0 [FuncMetadata.call_fn](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/src/mcp/server/mcpserver/utilities/func_metadata.py) 对同步工具自动使用 AnyIO 工作线程。 | 将 9 个诊断工具绑定为同步函数。复核了并发调用的线程、ContextVar、路口与查询 Trace 隔离。旧控制工具维持原调度方式。工作线程受池容量限制，尚未实测大日志并发吞吐。 |
| P1 · A | [DataQueryTools._register_tools](../agents/tools.py) 分别维护 7 个同名处理函数映射和 5 个符号动作，4 份 limit 和 6 份 detail 各自重复。 | Python 3.11 [getattr](https://docs.python.org/3.11/library/functions.html#getattr) 支持绑定实例方法。工具名来自内部声明，不接受模型指定的任意属性路径。 | 动作随定义注册，复用分页及详情字段。工具改名需同步改方法，名称错误在装配时暴露。 |
| P1 · D | [validate_request、missing_fields](../agents/ops_routing.py) 对路口、时刻、复核编号和 FLOW 标识另写匹配规则，容易与 MCP 漂移。 | Python 3.11 [re.fullmatch](https://docs.python.org/3.11/library/re.html#re.fullmatch) 可直接复用 [FIELDS](../agents/observation_queries.py) 的模式。HTTP 仍需交互式补问，MCP 按声明拒绝非法参数组合。 | 统一模式，明确使用 ASCII 数字时刻。HTTP 保留日期、严格整数、冲突提示及缺项补问。将来修改模式须验证 JSON Schema 与 Python 正则兼容性。 |

## 保留及暂缓

| 优先级与分类 | 位置、现有职责 | 能力、版本与行为差异 | 建议、收益与风险 |
|---|---|---|---|
| P1 · D · 【本地可完成】 | [create_mcp_server、RegistryServer.list_tools/call_tool](../agents/mcp_server.py) 从注册表发布和校验 Schema。部分旧处理函数仅接收 `**kwargs`。 | MCP 2.3.0 [add_tool](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/src/mcp/server/mcpserver/server.py) 接受 Python 函数并推导参数，不能直接传入完整 input_schema。单靠签名无法表达 oneOf 与 dependentRequired。[jsonschema 4.26.0](https://python-jsonschema.readthedocs.io/en/stable/validate/) 支持 Draft 2020-12 及格式检查器。 | 移除重复描述注入，保留参数签名绑定和原始契约校验。缺少查询范围由宿主补问，冲突则拒绝。低层 Server 可直接注册发现和调用回调，但需另行维护现有服务启动及结果转换兼容性。 |
| P1 · E · 【本地可完成】 | [OpsAgent._execute](../agents/ops_agent.py) 与 [调查工具 _read_tool](../agents/ops_runtime.py) 只允许使用经当前轮核实的参数。 | LangChain 1.2.0 支持 [@tool、ToolRuntime 和 args_schema](https://docs.langchain.com/oss/python/langchain/tools)。本地 langchain-core 1.9.4 的 `tools/base.py::BaseTool._parse_input` 对字典型 Schema 直接返回映射。下方探针对 limit=101 仍执行函数。 | 由宿主决定批次和范围，模型只选择可用工具。Pydantic 类型适合需要构造新对象的输入，直接替换现有 JSON Schema 还需复现缺项补问和严格数值语义。 |
| P3 · F · 【本地可完成】 | [build_unified_registry](../agents/mcp_server.py) 向外提供 MCP 服务，进程内直接调用注册表。 | 官方 [langchain-mcp-adapters 的客户端](https://github.com/langchain-ai/langchain-mcp-adapters/blob/main/langchain_mcp_adapters/client.py) 用于消费外部服务，本地未安装。 | 暂不引入。避免本机查证增加协议往返和重复重试。需要接入外部工具时再按工具白名单和超时预算评估。 |

## 验证

前四套源码测试改动前 21 项通过。新增的嵌套契约隔离、同步诊断执行线程两项在旧版均复现失败。改动后 23 项通过，含真实 stdio 发现、调用、越界和禁止访问控制工具。另六套相关回归 90 项通过。上下文隔离测试直接使用 SDK 的 call_tool，不计入真实 stdio 的并发压测。

```bash
.venv/bin/python -m unittest test.test_mcp_server test.test_diagnostic_tool_contracts test.test_agent_registry test.test_agent_tools
.venv/bin/python -m unittest test.test_ops_observation_queries test.test_ops_eval test.test_ops_time test.test_ops_learning_followups test.test_ops_session test.test_ops_memory_http
.venv/bin/python - <<'PY'
from langchain_core.tools import StructuredTool
schema = {"type":"object","properties":{"limit":{"type":"integer","maximum":100}}}
probe = StructuredTool.from_function(lambda limit: limit, name="probe", description="check", args_schema=schema)
print(probe.invoke({"limit":101}))
PY
```
