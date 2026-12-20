# 数据底座

`datahub` 是 AITC 的独立数据底座，负责数据接入、分类、短期记忆、长期记忆、结果仓库和统一查询。

V2 运行交通状态统一通过 `TrafficDataHub` 写入；复用原缓存和聚合，新增按路口隔离的
当前事件、最近 N 轮决策输入及质量查询。接口、配置和兼容边界见
[Phase 3 DataHub](../docs/v2_datahub.md)。

## 记忆层

- `memory/short_term.py`：短期记忆，保存带时间窗口的实时运行数据。当前使用线程安全内存实现，不绑定 Redis。
- `memory/long_term.py`：长期记忆，保存运行历史、配置和经验数据。当前使用 JSON/JSONL 文件实现，不绑定具体数据库。
- `memory/manage.py`：统一记忆管理与查询层，为 Agent、HTTP 健康接口和运行决策提供只读查询。
- 记忆模块只从 `datahub.memory` 或 `datahub` 的公共导出访问，避免维护重复兼容入口。
- `MemoryQueryLayer` 只接受语义化参数 `short_term_memory` 和 `long_term_memory`，不再保留旧参数别名。

## 数据工具组件

- `ingest.py`、`receiver.py`：统一接收 TCP/HTTP 协议解析后的数据。
- `service.py`：交通状态写入、路口关联、当前事件查询和有界决策轮次历史。
- `classifier.py`、`contracts.py`：数据分类和契约校验。
- `repository.py`：长期记忆当前使用的文件存储实现。
- `runtime_processor.py`、`cache_processor.py`：将短期记忆快照适配为既有算法输入。
- `result_warehouse.py`、`result_sender.py`：保存最新结果并负责向客户端发送。
- `config.py`、`config_sync.py`：配置访问与配置同步边界。

这些组件按接入、校验、存储、处理和输出职责组织在 `datahub` 中；它们是记忆层的工具实现，不承担长短期记忆语义。

## 历史取证

[archive.py](archive.py) 负责只读归档发现、行解析及文件状态。[archive_index.py](archive_index.py) 负责原文件版本核对、只读行定位和候选、决策、发送记录的检索。[flow_index.py](flow_index.py) 复用同一套存取逻辑，按过车时间、原始行号和接收标识定位 FLOW。详见[统一归档目录与查证](../docs/ops_round_diagnosis.md#统一归档目录与查证)。历史归档与索引均独立于实时窗口、经验池和[总控会话记忆设计](../docs/ops_memory_design.md)。

## 设计原则

短期记忆和长期记忆表达的是数据生命周期语义，而不是数据库类型。未来可以在不修改接收器、Agent 和查询层的情况下，将底层实现替换为 Redis、SQLite、PostgreSQL 或其他存储。

运行记录默认写入 `datahub/runtime/`，运行日志写入 `logs_data/`。这些本地产物不提交到 Git。
