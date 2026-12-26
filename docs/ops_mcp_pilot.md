# 单口结果仓 stdio 试点

仅支持 `query_latest_plan`。保持现有 MCP 默认工具和 `--diagnostics-only` 行为，不加 CLI 开关、HTTP 参数或网络监听。由已核实身份的宿主绑定一条 stdio 连接和对应主体的查询层、动态授权目录。每次读取目录绕过客户端缓存。资源只提供该主体可查的路口和配置修订，业务参数仍只有 `cross_id`。计划绑定目录摘要，摘要随 MCP 请求元数据传递，只用来检查授权是否已变化。

在持仓的 Core 子进程中，`service` 指向其实际在用的结果仓查询层。`scope_provider()` 每次返回当前身份的 `ReadScope`，`tools` 仅含 `query_latest_plan`，`all_roads=False`。撤权或来源失效时应拒绝查询。读取前后都复核授权，发生变更时抛弃结果。

```python
from agents.mcp_server import create_mcp_server
from agents.ops_backend import authorized_diagnostics

registry = authorized_diagnostics(service, allowed_tools={"query_latest_plan"})
create_mcp_server(registry, plan_scope_provider=scope_provider).run()
```

在 Agent 进程中，`params` 由可信宿主预设为固定的 `StdioServerParameters`，命令、路径、环境变量和端点不能来自请求或模型。宿主管理连接生命周期，按各自会话隔离。自然语言仍经原有会话计划和确认流程，显式查询直达只读工具。超时、断连或授权失败时，不会改查本地结果仓。

```python
from anyio.from_thread import start_blocking_portal
from mcp import Client
from agents.harness import AgentHarness
from agents.ops_mcp import StdioPlanBackend

with start_blocking_portal() as portal, portal.wrap_async_context_manager(
    Client(params, read_timeout_seconds=10)
) as client:
    agent = AgentHarness(ops_backend=StdioPlanBackend(client, portal))
    reply = agent.handle_query({"intent": "query_latest_plan", "cross_id": "1900001"})
```

在独立目录执行 `python -m unittest test.test_ops_mcp test.test_mcp_server test.test_ops_backend_scope`。夹具子进程使用独立合成结果仓，模型和确认操作用桩。此试点只核实跨进程取回已入仓的方案，不代表已接入常驻 Core，也无法证明发送和信号机执行。另启普通 MCP Server 不会自动共享现有常驻实例的内存。撤去试点注入即可沿用旧入口，旧计划不应跨来源重用。
