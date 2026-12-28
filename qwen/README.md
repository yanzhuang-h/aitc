# Qwen 模型服务

AITC 的模型网关通过 OpenAI 兼容接口发起推理。交通服务与模型服务各自使用独立 Python 环境。这里的 `main.py` 转至 `model/qwen/main.py` 的早期 0.6B 样例，测试机使用受管的 vLLM 服务。

## 本地 0.6B 冒烟入口

在源码仓根使用独立推理环境执行 `python -m model.qwen.main`，兼容 `python -m qwen.main` 和 `python qwen/main.py`。旧用法 `python -m infra.model.qwen.main`、`python infra/model/qwen/main.py` 和在旧目录运行 `python main.py` 保持兼容。这些调用共用原有的 `--prompt`、`--max-new-tokens` 与 `--thinking` 参数。仅从仓库内的 `infra/model/qwen/Qwen3-0.6B/` 加载本地文件，不移动或复制权重。

此脚本需要独立环境中的 torch、transformers 及兼容的 numpy。Core 与独立 Agent 的安装清单不增加推理依赖。隔离测试仅验证入口、路径和参数，无法证明 Qwen3-8B 服务可用。

## 测试环境基准

下表来自 2026-12-26 只读核对的 systemd 参数。服务当时已停止，表中参数仅代表配置，无本轮在线推理或吞吐结果。

| 项目 | 测试机值 |
| --- | --- |
| 服务、账户、工作目录 | `aitc-qwen8b`、`aitc-llm`、`/srv/aitc-llm` |
| 模型与权重目录 | `Qwen3-8B`、`/srv/aitc-llm/models/Qwen3-8B` |
| 服务地址 | `http://127.0.0.1:18093/v1`，仅在测试机本机监听 |
| 精度和调度 | bfloat16，上下文 8192，最多同时调度 2 条序列，显存利用率参数 0.90 |

只读查看单元状态可用 `systemctl show aitc-qwen8b -p ActiveState -p SubState`。在已授权且服务已启动的测试机上，健康探测使用 `curl --fail --max-time 3 http://127.0.0.1:18093/health`。健康探测成功只证明进程可响应。

同机隔离调用端示例，不写入仓库配置。

~~~bash
export AITC_LLM_ENABLED=true AITC_LLM_REQUIRED=false AITC_LLM_ENABLE_THINKING=false
export AITC_MODEL_PROVIDER=qwen AITC_MODEL_NAME=Qwen3-8B
export AITC_MODEL_BASE_URL=http://127.0.0.1:18093/v1
export AITC_OPS_FALLBACK_MODEL='' AITC_OPS_FALLBACK_BASE_URL=''
~~~

调用凭据由宿主安全注入 `AITC_MODEL_API_KEY`。权重、服务环境文件、令牌、缓存、日志和虚拟环境均保留在受控机器上。异机接入见[只读调查的 SSH 转发示例](../docs/ops_investigation.md#本机连接测试机-qwen3-8b)。模型接入、真实评测和服务启停分别授权。后台配时、离线回放和经验预检无须启动此服务。
