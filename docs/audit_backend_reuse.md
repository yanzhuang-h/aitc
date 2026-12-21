# Python 后端与基础设施复用审计

基线 `6f35c33`。核对 WSL Python 3.11.16、已安装包源码、[当前架构](v2_current_architecture.md)首节和 [AITCApplication.start / stop](../runtime/application.py)。历史 Phase 0–10 的周期模型方案已经退役。本轮保持调度算法、发送许可、报文格式、路口配置和经验目录不变。

## 已处理 · 【本地可完成】

| 优先级与分类 | 位置和原有问题 | 对照能力、版本与行为差异 | 处理、收益及剩余风险 |
|---|---|---|---|
| P0 · B | [TcpRuntimeServer._ingest_line](../runtime/tcp_server.py) 解析失败时将整条原始数据再次写入错误日志，可能包含车牌。 | Python 3.11 [JSONDecodeError](https://docs.python.org/3.11/library/json.html#json.JSONDecodeError) 自带行列位置。 | 只记定位信息。错误行不进入业务层，同连接下一帧仍可处理。排查载荷需回到授权原始记录。此改动仅处理 JSON 解码失败。 |
| P0 · D | [HttpRuntimeServer._build_handler](../runtime/http_server.py) 的路由按路径匹配，缓存头却比较完整 URI。附带查询串的诊断请求曾漏掉 no-store，HTTP 访问日志也会带出查询串。 | Python 3.11 [urlparse](https://docs.python.org/3.11/library/urllib.parse.html#urllib.parse.urlparse) 可分离路径与查询条件，缓存策略仍需宿主指定。 | 诊断、调用历史、观测和用量接口复用同一份路径集合，统一响应头和访问日志判断。新设隐私接口时需加入集合。其他业务路由保持原状。 |
| P1 · B | [HttpRuntimeServer.start / stop](../runtime/http_server.py) 另起 Event，循环 handle_request，关监听后限时 join。重复启停时等待旧监听退出依赖轮询。 | 本机 [socketserver.BaseServer](https://docs.python.org/3.11/library/socketserver.html#socketserver.BaseServer.serve_forever) 已有退出事件、选择器与 shutdown 等待机制。[ThreadingHTTPServer](https://docs.python.org/3.11/library/http.server.html#http.server.ThreadingHTTPServer) 使用守护请求线程。 | 删除手写循环，后台 serve_forever，应用主线程依次 shutdown、join 监听线程、server_close。轮询 0.1 秒提升退出响应，空闲唤醒频率增加。shutdown 不可在监听线程内调用，也不承诺等待所有在途请求。保留业务串行锁、查询并发上限与 Memory 收尾。 |
| P1 · A | [PredictionScheduler.start / _info](../runtime/prediction_scheduler.py) 两份相同日程配置，重复定义日志转发。 | APScheduler 3.11.3 的 [add_job](https://apscheduler.readthedocs.io/en/3.x/modules/schedulers/base.html#apscheduler.schedulers.base.BaseScheduler.add_job) 支持独立 ID、cron 和 replace_existing。[LoggingMixin](../infra/logging.py) 已处理无 logger 情形。 | 仅循环注册两个任务，删除本地 _info。保留 Asia/Shanghai、原时刻、300 秒宽限、顺序和 ID。两任务仍可独立执行，不能合成一次调用。 |

## 保留和待核实

| 优先级与分类 | 位置和原有问题 | 对照能力、版本与行为差异 | 推荐、收益及风险 |
|---|---|---|---|
| P0 · F【需生产数据】 | [app/paths.py 的 _load_dotenv_for_paths](../app/paths.py) 预加载 AITC_DATA_ROOT，[app/config.py 的 _load_dotenv](../app/config.py) 再加载全量配置。隔离样例 `AITC_DATA_ROOT="/tmp/aitc-archive" # test` 前者读成 `/tmp/aitc-archive" # test`，后者单独解析得到 `/tmp/aitc-archive`。已存在键不会覆盖。 | pydantic-settings 2.15.0 [dotenv 配置源](https://pydantic.dev/docs/validation/latest/concepts/pydantic_settings/) 支持文件加载，默认来源顺序、变量展开和进程环境副作用与现有实现不同。 | 先核对运行进程解析出的数据根目录、活动清单路径与路径配置有无行内注释，勿回传密钥或完整 .env。确认后统一解析器。贸然替换可能让经验池指向另一个目录。 |
| P1 · D【本地可完成】 | [ModelSettings.settings_customise_sources、TrafficMemorySettings、RuntimeSettings.from_environment](../app/config.py) 有多组旧键、空白跳过和严格标量规则。 | Pydantic 2.13.5 [AliasChoices](https://docs.pydantic.dev/latest/concepts/alias/#aliaspath-and-aliaschoices) 和 pydantic-settings 2.15.0 [EnvSettingsSource](https://pydantic.dev/docs/validation/latest/concepts/pydantic_settings/) 已承担主要配置读取。默认布尔宽松转换会额外接受 y 等输入。 | 保留旧别名及转换边界。后续按字段添加环境优先级对照，避免原部署开关静默改变。 |
| P1 · E【本地可完成】 | [TcpRuntimeServer.broadcast_once](../runtime/tcp_server.py)、[ResultSender.send_batch](../datahub/result_sender.py)、[sent_timestamp](../infra/send_evidence.py) 分别处理订阅、发送许可和证据。 | Python 3.11 [sendall](https://docs.python.org/3.11/library/socket.html#socket.socket.sendall) 失败时无法获知已写字节数。通用重试无法判断对端收到几帧。 | 保留逐帧校验、连接和批次关联、旧日志缺项。不可因部分写入而自动重发。阻塞客户端仍有拖慢广播的风险，平台接收和执行需额外回执。 |
| P1 · E【本地可完成】 | [aggregate_flow](../datahub/cache_processor.py)、[RuntimeRepository.query](../datahub/repository.py)、[replay._timestamp](../runtime/replay.py) 都有时间处理，实际分别涉及事件时钟、接收记录及回放输入。 | Python 3.11 [datetime.fromisoformat](https://docs.python.org/3.11/library/datetime.html#datetime.datetime.fromisoformat) 负责解析，无法推断秒与毫秒、接收顺序和计算截止点。 | 保留不同时间语义与左开右闭窗口。通用缓存替换可能改变过期判定，须先做跨日、晚到与重复输入对照。 |
| P1 · E【本地可完成】 | [trace_value / emit_trace_record](../runtime/tracing.py) 确实另有序列化，处理混合键碰撞、循环、深层对象、非有限数及写日志故障。 | Python 3.11 [json.dumps](https://docs.python.org/3.11/library/json.html#json.dumps) 和 Pydantic 2.13.5 [model_dump](https://docs.pydantic.dev/latest/concepts/serialization/) 均不能自动保留 AITC 缺省原因和路径。 | 保留领域缺口记录，可移植的纯模型优先原生输出。移除检查可能漏掉输入异常，日志失败不得阻断出方案。 |
| P1 · D【本地可完成】 | [ops_session.local_session](../runtime/ops_session.py)、[build_positions / lookup_positions](../datahub/archive_index.py) 各自访问 SQLite。 | Python 3.11 [sqlite3.connect](https://docs.python.org/3.11/library/sqlite3.html#how-to-work-with-sqlite-uris) 提供只读 URI，[os.replace](https://docs.python.org/3.11/library/os.html#os.replace) 支持同文件系统提交。 | 保留独立库。会话有所有者和失效语义，归档索引按原文件版本回退原文。合并会混用写权限及故障边界。 |
| P2 · D【本地可完成】 | [AITCApplication.start / _run_decision_loop](../runtime/application.py) 自行计量周期，另有 APScheduler 预测作业。 | [time.monotonic](https://docs.python.org/3.11/library/time.html#time.monotonic) 和 [Event.wait](https://docs.python.org/3.11/library/threading.html#threading.Event.wait) 已支持扣除计算耗时及立即退出。cron 的时钟、错过执行及并发语义不同。 | 保留周期与后台预测各自的运行机制。迁移到统一调度器前要验证计算超期和进程重启下的批次次序。 |

## 依赖与验证

[requirements.txt](../requirements.txt) 的 11 个条目均保留。直接导入按跟踪的 Python 文件复查，再核对包元数据和安装源码。

- APScheduler 3.11.3、Pydantic 2.13.5 和 pydantic-settings 2.15.0 的调用见上表。chinesecalendar 1.11.0 用于 [Get_time_map](../lib/AITC_tool.py) 等工作日分流。NumPy 2.4.6 在同一模块顶层导入，`generate_rl_report` 使用它计算离线演示指标，不可把该函数当成在线训练。先隔离离线脚本并核对全部导入方，再讨论移出运行依赖。
- 本地 MCP 2.3.0、jsonschema 4.26.0 用于 [MCP 服务](../agents/mcp_server.py)，Langfuse 3.10.7 用于 [可选追踪](../agents/ops_trace.py)。无需为此次 HTTP 生命周期改动增加 Web 或中间件依赖。
- LangChain 1.2.0 的 `langchain/agents/factory.py` 导入 StateGraph 和 ToolNode。LangGraph 1.0.5 通过包元数据要求 langgraph-prebuilt 版本满足 `>=1.0.2,<1.1.0`。本地锁为 1.0.5。本轮 [ops_runtime._EvidenceModel._generate](../agents/ops_runtime.py) 也直接调用 `langgraph.runtime.get_runtime`。保留兼容锁，避免删除显式约束后解析到未经回归的组合。

用 Python 3.11 [unittest](https://docs.python.org/3.11/library/unittest.html) 的真实回环 HTTP、模拟 TCP 和调度器测试，未连接现场。下列第一组改前 48 项通过，新增缓存头及坏帧用例在旧代码上均失败，改后 51 项通过。第二组 131 项通过，存在重叠。验证内容包括同端口重启、坏帧后下一帧仍交给接收器、HTTP 隐私头、调度参数和 Agent 续查。

```bash
.venv/bin/python -m unittest test.test_http_runtime_server test.test_prediction_scheduler test.test_application test.test_tcp_runtime_server test.test_app_config test.test_ops_session
.venv/bin/python -m unittest test.test_model_usage_http test.test_ops_monitor test.test_ops_memory_http test.test_config_api_full test.test_ops_evidence_loop test.test_http_runtime_server test.test_tcp_runtime_server test.test_prediction_scheduler
```
