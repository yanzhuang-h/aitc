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

## 独立描述与离线验证

`model/qwen8b.json` 提取上表的启动约束。独立源码安装只需 Python 3.11 标准库、`model/__init__.py`、`model/service.py` 和同目录描述。运行 `python -m model.service check` 只校验该文件，既不读取服务器配置和权重，也不发出请求。完整旧交付链会编译这个辅助模块。Core、Agent 的独立安装无需该描述或推理 SDK。`models/` 和 `agent/models/` 是客户端接口。

隔离环境中向下列两进程注入相同的临时 `AITC_MODEL_API_KEY`，保持云端备用项为空。第一步以 `python -I -S -B test/fixtures/openai_stub.py --port 0` 启动本机 HTTP 替身，读取首行 JSON 的 `port`。第二步运行 `python -m model.service probe --port "$PORT"`，端口取第一步返回值。检查结束后停止该替身进程。没有默认探测端口，18090 至 18099 保留。出错返回 1，不重试、不跳转。

替身分别响应 `GET /v1/models` 和 `POST /v1/chat/completions`。核对中文 JSON、关闭思考、请求与回执 ID、正常终止和模拟用量。未返回 usage 时结果为 null。替身只返回健康探测或单口最新配时的合成调查目标，不能提供任何业务结果。测试机独立安装时替身只属于隔离演练材料，正式交付不含该脚本。

| 环境 | 依据与未测边界 |
| --- | --- |
| NVIDIA 测试机 | 上表是常驻服务的历史配置。此前第 4 阶段临时评测服务另用 GPU 1、vLLM 0.23.0、BF16、上下文 8192、单并发，两者不可混用。当前演练未核实设备、镜像、驱动及推理性能。 |
| 昇腾 310P3 | 适配机。运行时、镜像、驱动、精度及兼容性本轮未核验。 |
| 昇腾 910B | 目标机。运行时、镜像、驱动、精度及容量本轮未核验。 |

真实设备需要独立的推理环境、权重和启动授权。本轮没有 vLLM 启动命令或设备适配层。替身响应时间和合成用量不能代表真实模型。
