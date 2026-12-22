# 总控查证与本地观测

当前自然语言查询需要可信会话和人工确认。接口和旧版对照范围以[总控只读调查与人工确认](ops_investigation.md)为准。

## 开发机快速验证

【本地可完成】在仓库根目录使用 WSL Bash。以下服务只读归档，独立于配时和发送，以下命令未加载模型。要在页面查询时，请按上方指南注入独立令牌，并追加 --qwen-port 18093。先设定已有的归档目录。没有当日材料时应看到缺证。

```bash
export AITC_OPS_EVAL_DIR="$HOME/.cache/aitc/ops-eval"
.venv/bin/python -m tools.eval_ops_agent --output "$AITC_OPS_EVAL_DIR"
.venv/bin/python -m unittest test.test_learning_evidence test.test_ops_monitor test.test_ops_memory_recall test.test_strategy_dispatch
export AITC_OPS_LOCAL_TOKEN="$(.venv/bin/python -c 'import secrets; print(secrets.token_hex(32))')"
printf '%s' "$AITC_OPS_LOCAL_TOKEN" | clip.exe
.venv/bin/python -m tools.ops_memory_local --archive "$HOME/projects/aitc-shared" \
  --db "$HOME/.cache/aitc/ops-local.sqlite3" --ttl-seconds 3600 --port 18089
```

用本机浏览器打开 http://127.0.0.1:18089/ops ，手动粘贴临时令牌后连接。不使用 Windows 剪贴板的环境请自行安全传递本机令牌。不要分享令牌。退出时关闭该页并用 Ctrl+C 停止服务。令牌变化会隔离旧会话。浏览器页面不缓存凭据。单机入口只允许 ops_query，常驻开发版还支持显式工具意图。常驻实例绑定要求见[会话说明](ops_memory_design.md)。

**观测接口** `GET /api/agent/observability` 仅允许回环连接并校验同一宿主的 Bearer 令牌。进程最多保留 200 条绑定查询，按调用身份筛选。包含查询标识、已确认的决策标识、状态、步骤耗时、已知用量、缺用量轮次和降级记录。没有请求原文、报文或回答。重启清空。页面的查询区单独调用原有诊断接口。刷新成功的查询不会重新执行工具。面板不统计未绑定请求，模型用量的全量对账沿用原有用量接口。

**评测口径** `AITC_OPS_EVAL_DIR` 只允许宿主指定。分别读取基础、loop 续查、multi 多目标三组目录中的 latest.json 和 live/latest.json 汇总字段，标记代码版本和题集摘要，缺报告时不补零。原 60 题和模型子集不变。新增回归独立运行，见 test/test_ops_monitor.py。15 个自然语言案例中，前两个使用同一张运维终端照片重建的字段子集，保留全池候选数和两个示例路口。其余为隔离异常或边界场景。均不充当生产日记录。

在面板中选中查询，可核对每次工具返回的批次、决策标识和证据状态。模型步骤展示系统指令 SHA-256、当次加载的 Skill 片段、选择的动作与降级原因。整轮未完成时另列待查工具。工具执行成功且证据不足可以同时成立。三组评测各自展示离线和实测结果，实测子集与离线题重合，不能合计独立案例数。

## 直查与连续调查

明确的路口、来源日和补训问题直接执行。要检查一次配时是否采用了经验，可通过配置模型的总控入口询问“先查 1700035 2026-12-15 00:00 实际发了什么，再查同批经验是否改变绿时”。LangChain 按已查证据选择下一步，宿主只在发送或决策能唯一定位时提供同批续查。学习来源日和配时日期分别解释。工具返回的历史事实与用户提问中的 table_updated 值不一致时会提示核对任务，避免混用原日记录和本次补训结果。

单独运行新增的 4 题。第一题验证已明确的查询不调用模型，其余三题验证工具选择、同批续查和停止条件。仅提供脱敏样例。以下第二条命令需要已配置的模型，报告分别保存在 loop 和 loop/live 子目录，评分文件仅由评分程序读取。

    .venv/bin/python -m tools.eval_ops_agent --loop --output "$AITC_OPS_EVAL_DIR"
    .venv/bin/python -m tools.eval_ops_agent --loop --live --output "$AITC_OPS_EVAL_DIR"

### 同一批次的多项查证

以下请求用脱敏样例演示，路口和日期仅供评测。业务入口为 `POST /api/agent/query`。

```json
{
  "intent": "ops_query",
  "request_text": "1900001 2026-11-25 08:00 先查实际发了什么，再查为什么这么发，然后查同批经验是否影响绿时，最后查这轮绿波建议"
}
```

- 首问确定范围。后问新增时间、改查其他路口或切换批次时，先补问。已定位同一批次时，按本次请求的顺序提供可查工具。每个工具至多一次，共用四次调用和 24 秒预算。
- 用 `meta.evidence` 查看已查各项，用 `data` 取最后成功的结构化结果。查到同批决策但缺少绿波对照时，可继续查同批经验。查完整个问题仍可能缺少证明经验有效或信号机实际执行的记录。
- 如果模型早停、跳过目标、超时或工具失败，已有成功结果保留。`meta.completion=partial` 表示有后问未完成，`pending_tools` 按用户顺序列出待查项，兼容字段 `pending_tool` 取第一项。观测面板的返回步骤也显示待查工具。短期会话可沿用已核实的路口、日期、时刻和批次，回答须重新查询。该定位不会进入长期摘要。

若回答中有待查项，按[会话续查说明](ops_memory_design.md)操作。只有本轮保存了可核实批次和允许续查的目标，页面才提供补查按钮。观测页的“续查自”对应上一条查询的 Trace ID。

10 道多步题独立保存在 [multi](../test/fixtures/ops_eval/multi)。第一条运行模型桩、故障注入和范围检查，第二条仅用已配置的真实模型执行其中 4 道查证题。报告分别在 `multi/latest.json` 与 `multi/live/latest.json`，不会覆盖原 60 题或 4 道续查题。比较时固定题集、评分程序和模型配置，先看各步工具是否符合问题、实际返回批次是否一致，再看耗时与 Token。

    .venv/bin/python -m tools.eval_ops_agent --multi --output "$AITC_OPS_EVAL_DIR"
    .venv/bin/python -m tools.eval_ops_agent --multi --live --output "$AITC_OPS_EVAL_DIR"

日任务因部分路口需要重建或缺配置而整批跳过，只向名单中的路口归因。没有单口依据时查询返回 `partial`，`requires_chronological_rebuild` 为 `null`，并保留全池状态和其他待重建路口数量。

## 工具契约

`POST /api/agent/query` 传入任一请求。使用 `python -m agents.mcp_server --diagnostics-only` 时，调用 query_learning_evidence 工具并省略 intent。明确条件由宿主直接执行，不经过模型。未指定路口时需要明确要求查全部。复核目录由宿主授权，不能在请求中指定路径。

```json
{"intent":"ops_query","request_text":"1700035 2026-11-14 补训为什么 table_updated=False？"}
```
```json
{"intent":"query_learning_evidence","date":"2026-11-14","all_roads":true}
```
```json
{"intent":"query_learning_evidence","date":"2026-12-15","cross_id":"1700035","batch_id":"99a0aab92a1d45959f430938cf578dce"}
```

- date 是北京自然日，定位学习来源日。指定 batch_id 后额外核验这个自然日的配时。跨日消费须单独按配时日查批次，再比对版本及路口行指纹。同日出现两件事不会自动建立因果关系。
- review_id 是可选的复核目录名。归档支持共享根、单次复核目录、解包的经验导出目录和单日目录。current 表示启动标记所选池，before 表示导出快照，candidate 只代表候选，shared 为普通归档。工具不会根据任务文件中记载的绝对路径查其他目录。
- status 为 missing、error、no_match、ambiguous、partial 或 ok，分别表示缺材料、读取或校验错误、扫描未匹配、不唯一、证据不齐、相应核验完成。请同时查看 missing 与 sources。能力只读，不执行补训、切换、授权或发送。
- table_updated 是日任务的全池结果。先看 run_status、reason、requires_chronological_rebuild，再区分未产生样本、已入池未重复累积、累计不足、表值相同等情形。全量查询返回 rebuild_required_roads。单口只返回该口和其他需重建口数。该字段不能证明生产加载了新表。
- batch 分开展示读取、匹配、候选采用和阶段变化。仅在同批候选、Fine_turn 方向与版本、阶段原因、最终发布秒数均能对上时列出 retained_adjustments。final_green_changed 是经验调整相对参考值是否被保留。未知为 null。未做反事实实验，不据此判断现场执行或通行改善。

## 归档与续查

对已停止写入的归档，用查询进程的账户预先建立可丢弃的行位置索引。把下例中的归档根和日期换成实际值。只读查询进程和建索引程序需要使用相同的两个环境变量。

```bash
export AITC_DIAGNOSTIC_LOG_DIR=/srv/shared/dev/replay
export AITC_ARCHIVE_INDEX_DIR="$HOME/.cache/aitc/ops-index"
umask 077
python -m tools.index_traffic_archive --start 2026-12-15 --kinds send shadow trace
python -m tools.index_traffic_archive --start 2026-12-15 --kinds send shadow trace --status
```

- `shadow` 定位算法候选，`trace` 定位原决策和同批 flow_control。按路口、批次回读原行，再验证方案号、经验版本、阶段顺序和发布秒数。索引不存原始报文。旧版 trace、shadow 需重建才能提速。无索引、索引过期或位置过多时回读原文件。
- 查询 Trace 中 `learning.evidence.lookup_modes` 分别记录两种材料的 index 或 scan。发送记录和调整依据分开查。耗时需分列首次构建、已有索引的查询、模型往返。
- 先问发送，再问“这批经验是否改变绿时”，可以沿用已定位的批次重新查证。多轮时先选序号或批次。学习来源日、补训任务和另一个“最近一次”需要独立定位。查到首问但明确的续查未执行或工具出错时，`meta.completion=partial`，保留上次成功的结构化结果。每项工具自身的 `data.status` 单独反映证据是否齐备。

## 验收与分工

【本地实现、生产验收】真实模型目标为 Qwen3-8B，单独在已授权的隔离进程运行 `python -m tools.eval_ops_agent --live`。模型只接触冻结题的脱敏输入。明确的学习查证可在无模型时运行。绿波与区域策略约定见[独立交接单](coordination_handoff.md)。

【需生产数据】核对本次增量补训需要该次导出中的 review.json、对应日记录、发布清单和运行表。若要证明采用情况，再核对切换后的同批候选、flow_control 与决策。只补缺失的时段。不要为查证改动在用经验池。
