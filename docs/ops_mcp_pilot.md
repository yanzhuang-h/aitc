# 单口结果仓只读试点

## 既有 stdio 接口

受限工厂仅支持 `query_latest_plan`。整包保留原有 MCP 默认工具和 `--diagnostics-only` 行为，不加 CLI 开关、HTTP 参数或网络监听。由已核实身份的宿主绑定一条 stdio 连接和对应主体的查询层、动态授权目录。每次读取目录绕过客户端缓存。资源只提供该主体可查的路口和配置修订，业务参数仍只有 `cross_id`。计划绑定目录摘要，摘要随 MCP 请求元数据传递，只用来检查授权是否已变化。

在持仓的 Core 子进程中，`service` 指向其实际在用的结果仓查询层。`scope_provider()` 每次返回当前身份的 `ReadScope`，`tools` 仅含 `query_latest_plan`，`all_roads=False`。撤权或来源失效时应拒绝查询。读取前后都复核授权，发生变更时抛弃结果。

```python
from core.mcp.plan_server import create_plan_server
from core.queries.diagnostics import authorized_diagnostics

registry = authorized_diagnostics(service, allowed_tools={"query_latest_plan"})
create_plan_server(registry, plan_scope_provider=scope_provider).run()
```

在 Agent 进程中，`params` 由可信宿主预设为固定的 `StdioServerParameters`，命令、路径、环境变量和端点不能来自请求或模型。宿主管理连接生命周期，按各自会话隔离。自然语言仍经原有会话计划和确认流程，显式查询直达只读工具。超时、断连或授权失败时，不会改查本地结果仓。

```python
from anyio.from_thread import start_blocking_portal
from mcp import Client
from agent.harness import AgentHarness
from agent.ops_mcp import StdioPlanBackend

with start_blocking_portal() as portal, portal.wrap_async_context_manager(
    Client(params, read_timeout_seconds=10)
) as client:
    agent = AgentHarness(ops_backend=StdioPlanBackend(client, portal),
                         ops_plan_only=True, ops_fallback=False)
    reply = agent.handle_query({"intent": "query_latest_plan", "cross_id": "1900001"})
```

在独立目录执行 `python -m unittest test.test_ops_mcp test.test_mcp_server test.test_ops_backend_scope`。夹具子进程使用独立合成结果仓，模型和确认操作用桩。此试点只核实跨进程取回已入仓的方案，不代表已接入常驻 Core，也无法证明发送和信号机执行。另启普通 MCP Server 不会自动共享现有常驻实例的内存。撤去试点注入即可沿用旧入口，旧计划不应跨来源重用。

## 工具来源和授权范围

| 来源 | 已有入口 | 边界 |
|---|---|---|
| Agent 本地 | 计划、确认、会话与证据整理 | 使用已确认的参数和返回的证据，不读交通目录，不启动业务实例 |
| Core 只读 | 受限试点通过 [回环客户端](../agent/plan_backend.py) 或 [stdio 客户端](../agent/ops_mcp.py) 访问 [单口工厂](../core/mcp/plan_server.py) | 仅 plan-v1 的 query_latest_plan 和 cross_id。目录 aitc://core/read-scope 只供核权，版本用 aitc/scope-ref 传递。整包原有进程内查询和普通 stdio 工具继续保留，不自动加入独立试点 |
| 外部 MCP | 由可信宿主预先建立的连接 | 本次不增加外部连接或自动发现，不允许模型提供命令、端点或凭据。新增工具须单独确定来源、可见字段、授权与断连处理 |

旧的 agents.mcp_server.create_mcp_server、agents.ops_backend.authorized_diagnostics 和 agents.plan_bridge 导入兼容。只安装 Agent 时不包含 Core 服务端。后端不可用时保留查证缺口，不回读本机缓存。

## 第 5 阶段的回环模式

带 `plan_scope_provider` 的整包 MCP 入口委托给同一受限工厂。回环服务端在 `core/mcp/bridge.py`，客户端在 `agent/plan_backend.py`。资源读取、工具调用与仓库读取单独计数。

[安装、启动、退出与回退](ops_install_modes.md)列出分服务清单与原整包。不要同时启动两套 Core。下图只画查询方向。接收、计算、协调、复核、撤回和逐帧发送仍由原应用独立运行。

```mermaid
flowchart LR
    Staff[已认证的测试客户端] -->|POST| A[独立 PlanService]
    A -->|显式启用自然语言规划| Q[本机推理 API 或隔离替身]
    A --> H[AgentHarness 和 OpsAgent]
    H -->|显式直查或计划确认| C[PlanBackend]
    C -->|回环 Streamable HTTP| B[Core 的 PlanBridge]
    B --> D[ScopedDiagnostics]
    D --> M[在用 MemoryQueryLayer]
    M -->|同锁取一个路口及其批次| W[ResultWarehouse]
```

- 默认入口不增加监听。试点宿主只绑定 127.0.0.1，主机应隔离并受信。每个 Core 随机令牌绑定一份只读授权，登录凭据单独生成。Agent CLI 仅绑定一个登录身份，宿主可注入多个独立后端。内存授权不能跨重启恢复。没有公网认证、跨机 TLS、统一账号或通用 MCP 发现。
- Agent 的 SQLite 只用于本进程的会话和确认。使用新建的私有目录，不能指定业务库。Core 可撤权和重新发放，重新发放更换修订。授权摘要不能代替凭据。批次切换不改变授权，确认后读取当时的最新帧。
- 明确直查只接收 `{"intent":"query_latest_plan","cross_id":"1700452"}`。自然语言需给独立 Agent 加 `--qwen`，从进程环境注入本机模型密钥。第 5 阶段历史示例使用 `AITC_OPS_PLAN_FORMAT=json_schema`、Qwen3-8B、18093、关闭 thinking、禁用备用模型。测试客户端发送 `{"request_text":"1700452 最近一次生成的配时是什么？请查当前结果仓。"}`。检查返回的 `data.plan.steps` 只有目标路口和工具。用户同意后，用相同登录凭据向原地址提交以下对象。值来自本轮响应，不能由模型提供。

```python
memory = response["meta"]["memory"]
body = {
    "memory": {"conversation_id": memory["conversation_id"], "after_turn": memory["turn"]},
    "approval": {**response["data"]["approval"], "action": "confirm"},
}
```

取消用 `cancel`，修改用 `modify` 并附新的 `request_text`。失联、过期、来源变化时重新提问，不重放旧确认。授权校验可多次读目录，业务工具每次有效确认最多执行一次。模型只负责理解目标，工具给出事实与最终文字。

| 返回 | 解释 |
| --- | --- |
| published | 同一帧的路口、批次、方案和有序绿时，保留零秒。未核验发送及执行 |
| no_match | 查询时该口确实无帧，可能刚撤回，不能推断整日未配时 |
| partial | 归档无法证明当前持仓 |
| unavailable / HTTP 503 | 当前无法核验来源或查询失败 |
| HTTP 401、403 | 登录不可信或拒绝访问。输入格式非法返回 400 |

一次业务查询可产生多次短连接。桥默认同时处理 4 个请求，超出拒绝，ASGI 请求上限 16 KiB，回复 64 KiB。默认 Agent 到桥一次交换上限 3 秒，桥请求上限 5 秒，独立限制慢连接。超时后调用方放弃结果，底层已开始的只读工作可能稍后结束。业务锁只保护快照，序列化和网络均在锁外。排障先看查询 Trace 中的 transport、tool、model.select，再以批号和路口核对 Core 决策记录。各层耗时内嵌，不累加。

## 复验

在非特权独立副本、私有回环、临时数据根上执行。以下只使用合成输入和模型桩。性能对照采用固定业务时钟 50 秒、墙钟驱动间隔 2.5 秒、每组 10 轮、单个查询者。对照不构成现场时限承诺。

```bash
python -B -m unittest test.test_live_result_read test.test_plan_service test.test_plan_limits test.test_plan_bridge
python -B -m test.test_plan_faults
for mode in off idle queries hung faults; do
  python -B -m test.test_phase5_control "$mode" || exit 1
done
```
