# AITC：交通信号配时算法系统

[当前架构与目录](docs/v2_current_architecture.md#第-9-阶段目录与入口) · [总控只读调查与人工确认](docs/ops_investigation.md) 说明自然语言规划、确认接口和本机接入测试机 Qwen 的步骤。

AITC 接收视频、雷达等交通数据，通过经验、时刻表和规则生成路口配时。周期任务使用固定控制策略生成候选，
在全局协调后通过确定性安全校验，再写入结果仓库并由 TCP 服务发送。每轮日志记录输入、候选、最终方案和安全校验。

HTTP Agent 与 MCP 工具服务各有入口。HTTP Agent 可以使用 Qwen 或 DeepSeek，周期配时直接调用固定策略。
原整包沿用 `requirements.txt` 和[原部署命令](tools/README.md#单个-zip-上线)。第 9 阶段的[独立安装与回切](docs/ops_install_modes.md#独立安装与回切)仅用于隔离演练。Core 可单独运行，选装授权桥后独立 Agent 仅能读一个路口的当前结果仓。显式直查无需模型，模型协议替身不能证明真实推理可用。

- [三服务边界、单口只读复核试点与统一评测](docs/ops_services_evaluation.md) · 离线运行 `.venv/bin/python -m tools.ops_eval`
- [只读调查与人工确认](docs/ops_investigation.md) · 核对跨日截止点、同批证据和缺项
- [配置外置后的控制与评测基线](docs/ops_services_evaluation.md#配置外置后的基线)
- [CI 脱敏产物与多轮失败定位](docs/ops_services_evaluation.md#ci-失败定位) · 复用单元测试内的 92 题，030 双轮专项另计
- [总控提示词维护与回归](agent/ops_prompts.md) · [路口配时查证 Skill](agent/skills/aitc-timing-evidence/SKILL.md)
- [总控运行时、框架复用与评测对照](docs/framework_reuse_audit.md)
- [原始业务链路审计](docs/v2_baseline_audit.md)
- [核心数据与配时契约](docs/v2_contracts.md)
- [Qwen / DeepSeek / Mock / Disabled 模型网关](docs/v2_model_gateway.md)
- [确定性 Safety Gate](docs/v2_safety_gate.md)
- [逐决策追踪](docs/v2_decision_tracing.md)
- [当前目录、兼容入口与历史验收](docs/v2_current_architecture.md)

生产入口为 `Server_AITC.py`，应用装配在 `runtime/application.py`。
依赖由 `requirements.txt` 维护，Python 版本见 `.python-version`。

```bash
# 以下启动示例仅用于已有依赖、无现场连接的隔离环境
AITC_LLM_ENABLED=false .venv/bin/python Server_AITC.py
```

为 HTTP Agent 启用 DeepSeek 时，在 `.env` 中设置下列字段：

```dotenv
AITC_LLM_ENABLED=true
AITC_MODEL_PROVIDER=deepseek
AITC_MODEL_NAME=deepseek-flash
AITC_MODEL_BASE_URL=https://api.deepseek.com
AITC_MODEL_API_KEY=你的密钥
AITC_LLM_ENABLE_THINKING=false
```

然后启动服务：

```bash
.venv/bin/python Server_AITC.py
```

原 MCP 工具服务通过 stdio 提供工具列表与调用。单独启动的进程看不到另一进程的内存仓。查询正在运行的仓需要[单口授权桥](docs/ops_mcp_pilot.md)。

```bash
.venv/bin/python -m agents.mcp_server
```

## 开发验证

按[协作流程](docs/CONTRIBUTING.md)推送干净的短分支后，从 WSL 仓库根发起测试机隔离验证。脚本核对提交、依赖与源码编译，运行四套发现及跨版本逐口对照。默认离线矩阵已由主测试执行一次。此命令不打包、不部署。

```bash
bash tools/verify_control.sh
```
