# 模型调用明细与分时统计

【本地实现、生产验收】合作方后端可用本机只读接口获取脱敏记录。前端展示使用合作方后端转发的结果。接口不信任客户端传入的转发地址，仅接收回环请求。既有 `/api/agent/calls` 保留最近 200 条意图调用，与这里的模型请求分开。

## 从一次回答查到用量

取 `POST /api/agent/query` 返回的 `meta.trace.query_trace_id`。查询 ID 标识本轮运维问答。每次实际推理尝试都有独立的 `call_id`，在总控 Trace 的 `model.select`、`model.summary` 步骤和明细之间对应。原始配时的 `batch_id`、`decision_trace_id` 仍从该轮业务 Trace 查询。只问实际发送、条件不足直接补问或模型关闭时可没有模型记录。直接查看当前响应的 `meta.trace.model_usage` 即可确认本轮调用次数。

默认端口以实际启动配置为准。下面两个请求分别查询当日小时汇总和最近的超时记录。

```bash
curl -sG http://127.0.0.1:8088/api/agent/usage \
  --data-urlencode "start=$(date -d 'today' +%F)" --data-urlencode 'bucket=hour'
curl -sG http://127.0.0.1:8088/api/agent/usage/details \
  --data-urlencode 'status=timeout' --data-urlencode 'limit=20'
```

| 参数 | 口径 |
|---|---|
| 两个接口通用的 start、end | 按完成时间左闭右开。支持 YYYY-MM-DD、带时间的 ISO 8601。无时区取北京时间。默认截至当前的最近 24 小时，最长 31 天。时钟回拨时默认截止点覆盖本进程已写入的最新完成时间，返回 end_adjusted=true。显式 end 一律严格执行。带 +08:00 时 URL 中的加号须编码 |
| 两个接口通用的精确筛选 | query_trace_id、call_id、server_response_id、action_error、intent、stage、model、provider、endpoint_id、role、status 可组合。role 为 primary 或 backup。明细不接受文件路径 |
| 汇总专用 bucket | minute、hour（默认）、day，按北京时间自然边界。分钟查询最多 24 小时，只返回有记录的时间桶 |
| 明细专用 limit、offset | 最新完成的记录在前。limit 默认 50，范围 1 至 100。offset 从 0 开始。分页请固定起止时间 |

统计请求互斥，独立于接收锁。参数错误、重复参数或匹配超过 20000 条返回 400，请缩小时间范围。非本机或跨域返回 403。POST 返回 405。已有统计在途返回 429。未装配或存储读取失败返回 503。禁止直接公开运维接口。

## 怎样看结果

- 两个接口的 count 统计筛选后的记录行数，包括跳过事件。详情的 calls 为数组，has_more 指示下一页。汇总的 total 和 buckets 各自包含下列指标，不应重复求和。
- calls 统计实际进入 chat 传输的请求尝试，包含失败、超时和重试。attempt 从 1 开始，在每次客户端调用内累加。role=backup 和 retries 独立。熔断跳过的 attempt 为 0，仅计入 skipped。健康检查、模拟 Provider、工具本身和直接查询不计。客户端尝试不能证明服务端已接收或完成计费。
- ok、failed、timeouts、errors、success_rate 表示调用状态。timeouts 包含在 failed 内。旧模型入口按响应协议成功统计，总控另把工具选择或摘要动作无效计作 invalid_response。要判断用户问题是否答对，另看业务 Trace 和评测。degradations 按步骤记录降级选择。延迟包含应用等待传输与校验时间，排除重试间隔，单位为毫秒，分位数取最近秩。completed_qps 用实际完成尝试数除以查询窗与时间桶的重合秒数。
- prompt_tokens、completion_tokens、total_tokens 逐项累计服务返回值。任一实际调用缺字段，对应总数为 null。known_total_tokens 仅计已知总量，missing_usage 是缺总量的尝试数。cached_tokens 支持 prompt_tokens_details.cached_tokens 或 prompt_cache_hit_tokens，缓存命中已包含在输入时不可再次相加。正常零请求可显示零。
- status=partial 表示有缺日、坏行、重复行或进程内写入异常，检查 missing_days、invalid_rows、duplicate_rows 和 process_write_errors。缺日也可能是没有请求。无文件时不宣称该天调用为零。重复 call_id 的匹配行只计第一条。即使 status=ok 也仅表示可读日志完整通过本次校验。按日只查已记录的请求，不推断监控启用前的消耗。
- 示例可查看本机接口测试 `test/test_ops_memory_http.py` 的 `test_qwen_http_round_usage_keeps_missing_summary_unknown`。模拟选工具消耗 14、摘要 9，整轮为 23。下一轮选工具 14、摘要 504，整轮总量未知。两轮累计已知 37，缺 1 次。原始查询结果仍可交付。

## 存储与验收

常规运行由 `runtime/application.py` 装配，按北京时间追加到 `<AITC_DATA_ROOT>/logs_data/model_usage/YYYY-MM-DD.jsonl`，未设置根目录时使用项目目录。首次有记录时创建。无原始问答、车牌、工具参数、服务 URL 或密钥字段。日志仅包含运行元数据，需按运维日志管理。未增加自动清理。若同一时间存在多套服务，各自使用独立数据根目录。

本机复验命令为 `.venv/bin/python -m pytest -q test/test_model_usage*.py test/test_ops_memory_http.py`。执行 `.venv/bin/python -m tools.eval_ops_agent --live --output "$OUT"` 时明细仅写到该次输出的 `live/model_usage/`，按同目录上层 `live/latest.json` 的查询 ID 对账。使用真实端点前核对模型服务和备用设置。常规冻结题使用模型桩，不写真实推理台账。

现场还需对照推理引擎原始 usage、服务端并发、排队、峰值 Token/s 及 GPU/NPU 指标。应用日志无法单独证明峰值吞吐、硬件资源或真实计费。生产侧由合作方确认接入方式和试点验收时段。

## 更换模型与端点

【本地实现、生产验收】主端点用 `AITC_OPS_SUMMARY_FORMAT`，备用端点用 `AITC_OPS_FALLBACK_SUMMARY_FORMAT`。默认 `prompt` 沿用通用 JSON 提示。仅对明确支持结构化输出的端点设为 `json_schema`，摘要请求才会带顶层 `response_format`。参见 [vLLM 0.23 的结构化输出接口](https://docs.vllm.ai/en/v0.23.0/features/structured_outputs/)。模型名称、参数规模和是否支持结构化输出分别核对。换模型无需改业务工具、证据读取或安全校验。

- 摘要每次只允许一个动作。`use_summary` 原样交付，`order` 只能完整重排证据句，`next` 只能从本轮可续查工具中选一个。无唯一关联时不会提供续查选项。应用仍校验序号、取值和工具白名单。模型超时、端点拒绝格式、输出冲突时交付原工具结果，不重查。需要切回通用模式可在下一次隔离运行前恢复 `prompt`。
- Trace 中的 `response_format` 表示请求模式。启用明细记录后，按 `call_id` 对应 `http_status` 与 `server_response_id`。前者来自实际 HTTP 响应，后者只取白名单允许的服务端 ID，未获得时留空。HTTP 200 与 `invalid_action` 可以同时出现。按 `action_error` 查 `multiple_actions`、`invalid_order`、`invalid_next` 等错误，汇总查看 `action_errors`。旧记录缺字段时不补造回执。
- 换模型前保持同一代码、冻结输入、推理预算、思考开关和输出模式，禁用备用端点。先分别验证同模型的格式切换，再单独比较不同模型。确认隔离进程的端点、认证、模型名后执行以下命令。两个模型使用各自的输出目录，避免覆盖。

```bash
export AITC_OPS_FALLBACK_MODEL='' AITC_OPS_FALLBACK_BASE_URL=''
export AITC_LLM_ENABLED=true AITC_LLM_REQUIRED=false AITC_LLM_ENABLE_THINKING=false
export AITC_OPS_SUMMARY_FORMAT=json_schema
OUT=$(mktemp -d)
echo "$OUT"
.venv/bin/python -m tools.eval_ops_agent --output "$OUT"
.venv/bin/python -m tools.eval_ops_agent --live --output "$OUT"
```

对照两份 `live/latest.json` 的题库及代码指纹、`attempts_by_model`、`backup_attempts`、`summary_formats`。模型名由响应提供，缺报时回落到请求名，须与服务端部署记录核对。四道只读题逐题看选工具、只调用一次工具、证据和最终摘要是否正确。再对照 `action_errors`、`http_statuses`、`server_response_ids`、Token 缺报、超时和 P50/P95。四题用于接口验证，负载、长上下文和现场性能另测。
