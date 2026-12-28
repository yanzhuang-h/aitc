# 开发协作流程（分支 + PR）

> 2026-09-24 起启用。目标：`main` 始终稳定可运行，所有改动走「短分支 + PR」合入。
> 流程对齐主流团队（含实习团队）的协作方式，命令可平移使用。
> 开发环境为 WSL2（Ubuntu）`~/projects/aitc`，下文命令均在 WSL 终端（bash）执行。

## 一、分支模型（简化主干式）

| 分支 | 用途 | 生命周期 |
| --- | --- | --- |
| `main` | 稳定主线，任何时候可运行 | 常驻，按团队约定走 PR |
| `feature/<名称>` | 新功能 | 1~3 天，合入即删 |
| `fix/<名称>` | 缺陷修复 | 尽量短 |
| `docs/<名称>`、`chore/<名称>` | 文档、配置、依赖等杂务 | 尽量短 |

- 分支名用简短英文小写 + 连字符，如 `feature/experience-pool-scheduler`
- 一个分支只做一件事，不混入无关改动

## 二、一次改动的完整流程

### 1. 同步并开分支

```bash
git switch main
git pull --ff-only
git switch -c feature/xxx
```

### 2. 小步开发与提交

提交信息 = 约定式前缀 + 中文简述（见第三节）。

### 3. 推送 GitHub 并同步待测提交

本机负责开发和查看差异，项目测试放在测试机执行。以下命令适用于已配置 `origin`（GitHub）和 `aitc-test`（测试机 Git 仓库）的开发工作区。

```bash
set -e
git diff --check HEAD
git push -u origin HEAD
sha=$(git rev-parse HEAD)
branch=$(git branch --show-current)
test "$(git ls-remote origin "refs/heads/$branch" | cut -f1)" = "$sha"
git push aitc-test "HEAD:refs/aitc/verify/$sha"
test "$(git ls-remote aitc-test "refs/aitc/verify/$sha" | cut -f1)" = "$sha"
```

每次修订都重新核对 SHA。Git 只同步已提交的项目文件。密钥、原始报文、经验池和测试结果留在受控目录。

### 4. 测试机验证后开 PR

- 在测试机从已核对的 SHA 导出到独立目录，使用匹配依赖的开发虚拟环境和非特权账户。不要加载常驻实例的环境变量。临时输出、日志、记忆和经验池均隔离，回放只读使用历史输入，禁止连接现场下发。
- 跑第五节的 CI 检查和涉及的业务回归。记录 Git SHA、Python 版本、测试目录、数据版本、失败原因和复测结果。服务器不可用时明确报告，改用本机需用户同意。
- 在开发机运行 `gh pr create` 或通过 GitHub 创建 PR，按模板填写实际结果。GitHub CI 仍独立运行。

### 5. 自审并合入

在 PR 的 Files changed 中过一遍 diff -> **Squash merge** -> 自动删除源分支。

### 6. 回到 main 并清理

```bash
git switch main
git pull --ff-only
git fetch --prune
test "$(git rev-parse HEAD)" = "$(git ls-remote origin refs/heads/main | cut -f1)" &&
  git push aitc-test HEAD:refs/heads/dev
```

合入后只快进同步测试机 Git 的 dev 分支，核对它与 GitHub main 的 SHA。若 dev 有独立提交，保留现场并核对差异，不强推。验证用临时引用可在记录结果后清理。常驻实例的 current 目录、进程实际版本和 Git 引用分开记录。切换服务需要单独的部署指令。

## 三、提交信息规范

| 前缀 | 含义 | 示例 |
| --- | --- | --- |
| `feat:` | 新功能 | `feat: 新增经验池调度工具` |
| `fix:` | 缺陷修复 | `fix: 修复绿波服务顺序问题` |
| `docs:` | 文档 | `docs: 补充数据契约说明` |
| `chore:` | 配置、杂务、依赖 | `chore: 启用分支保护` |

描述用中文，一句话说清“做了什么”；需要时在正文补充“为什么”。

## 四、PR 规范

- 标题与提交信息同格式（`feat: ...`）
- 描述自动套用 `.github/pull_request_template.md`（背景 / 改动 / 验证 / 自查 / 影响面）
- 合并方式统一 **Squash**（仓库配置为仅允许 Squash），合入后自动删除源分支
- 每个 PR 自动运行 CI，团队约定通过后合入。远端强制限制见第六节
- 单人阶段无需批准即可合入；引入评审后可在仓库设置中要求批准数

## 五、CI（自动检查）

`.github/workflows/ci.yml` 在每次 PR 与 main 推送时自动运行：

1. 源码编译检查使用 `python -m tools.compile_sources`。测试机与 CI 共用[范围定义](../tools/compile_sources.py)，新增包时核对覆盖范围。该命令只验证源码可编译，正式交付还要另验编译产物和入口。
2. 依赖一致性检查：`python -m pip check`
3. 通州控制回归统一入口。先在测试机的同 SHA 隔离目录执行，下列命令要求可读取 HEAD 与 PR 基点 Git 对象，输出目录放在仓库外。CI 使用 PR 的 base.sha 或 main 推送前的 before。

```bash
python -m tools.tongzhou_ci --base "$BASE_SHA" --output "$OUT/tongzhou.json"
```

该命令依次在独立进程运行 `test`、`lib/data_ANS/tests`、`lib/control_functions/tests`、`lib/control_functions/global_processors/tests` 四套 unittest discover，每套匹配 `test_*.py`，复用实际 TestResult。主套件仍包含原 Agent 离线矩阵。CI 始终核对执行结果，分别上传控制与 Agent 脱敏摘要。上游中断、必测缺项、未运行或版本不符时不可采信。用同一命令加 `--verify` 只核报告，不再跑题。

### 新增、复用与回退

- [通州场景清单](../test/tongzhou_regression.json)是唯一索引。每组的 expected 为业务预期，counterexample 保留原反例描述（历史清单的 pending 文本）。required 下的子项只证明关联方法的既有断言通过。新口仅参考回送不能代替动态正例，隔离回环不证明现场执行。
- 新增优化在同一 PR 补正常用例、最小反例与稳定 ID。在对应组追加稳定子项，例如 `"REG02.08":{"test":"test/test_new.py:New.test_pair","kind":"synthetic","subtests":{"dynamic":1,"reference":1}}`。测试用 `with self.subTest(guard="dynamic"):` 包住实际业务断言。每个必测方法至少调用一次 TestCase.assert*，声明 count 大于 1 时精确核对成功子测总数，subtests 分别核对独立场景。已有 ID 不重排。首次引入的类别独立分配 ID。修复保留最小失败例和合法近邻。
- 已有用例足够，或修改已保护的方法、清单预期、CI、回归器时，同一清单顶层提供 `"review":{"base":"完整基点提交号","ids":["REG02"],"reason":"说明具体输入、旧新差异和复用依据"}`。改名在原子项加 `renamed_from` 指向旧入口。删减必测项仍会失败。对期望、回归器和工作流差异另行查看 PR diff，审查记录不等于独立审批。
- 摘要的 audit 列出增删、方法与断言变化。未识别的业务路径需显式说明复用或补用例，纯文档和不涉及控制的既有独立模块除外。声明跨版本等价另须同输入、不同 SHA、逐批逐口证据。完整历史材料不足时按项标未验。提交时写明首个差异和单项回退方式，回退业务代码保留最小反例和已生效的保护。

#### 一个 PR 改动多个测试

在同一清单逐个处理新增、改动的测试方法。按 unittest 的 test 方法前缀检查，修改同文件辅助断言或夹具时还需复核相关已有子项。CI 的 `audit.methods` 列出关联子项 `linked`、复用 `reuse`、非控制项 `non_control`。缺关联的控制方法 `unlinked_control` 和待归类方法 `unclassified` 会列出入口并阻止通过。一个方法新增关联或一段笼统的 PR 说明无法代替其他方法的证据。

- 控制链优先在 `required` 下关联。仅复用时，在已有 `review` 的 `reuse` 对象中，按精确测试入口填入如 `"test/test_x.py:Check.test_alias":{"case":"REG02.08","reason":"复用同一输入、许可和两种实收断言"}`。该子项和证明它的测试在基点和本次都应保持不变。复用不会给新方法虚增必测记录。
- 归类参考已有子项、发现目录以及测试模块的导入依赖。仅依赖标准库和独立 Agent、模型模块的无关联测试自动列为非控制。共享 HTTP 入口、混合或未知模块中确属无关的用例，在 `review.non_control` 逐条填写入口与具体理由，绑定 `review.base`，无需虚填场景号。控制模块直接依赖、专属控制套件和回归器测试不可用此项豁免。说明只保存在版本化清单，报告保留摘要指纹。
- 当前待证事项按子项填入组内 `needs`。例如 `"needs":{"REG02.08":{"field":"补同批平台接收和设备回读"}}`。来源用 `isolated`（隔离补例）、`history`（历史补证）或 `field`（现场核对）。同一子项可有多类缺口。完成时保留原反例和方法，单独按基点审查待证变更。报告的 `cases` 记录实际执行，`scenarios.*.pending_evidence` 列出仍待补证的子项及来源。组内 `pending` 只表示清单是否列有额外待证项，不证明历史或现场已经完成验收。

查看方式（PR 页面会自动显示检查状态）：

```bash
gh pr checks               # 当前 PR 的检查结果
gh run list -L 10          # 最近的工作流运行
gh run view --log-failed   # 失败时查看日志
```

### 目录迁移的额外检查

对照[入口和兼容清单](v2_current_architecture.md#第-9-阶段目录与入口)。新旧导入需要同一份状态时，在 `test/test_module_name_compatibility.py` 登记并检查两种导入顺序。源码可导入后，还需核对独立安装清单、工作目录无关的资源定位、隔离回放的私有代码和发布清单。对照时各版本从各自目录启动，固定输入、配置、经验、时间和随机种子。发现决策、回送许可、报文内容或顺序变化时保留首个差异，暂停对应迁移。

交付兼容分三处核对。先在 [发布清单](../deployment/release_layout.py) 检查受保护目录、根模块、六个入口包装、关键导入和资源裁剪，确保同名扩展不会遮蔽入口。再按 [独立安装说明](ops_install_modes.md) 核对清单与收据，用临时根试装、破坏一个必需资源并切回旧版本。最后核对 [日包比较](../evaluation/core/compare_release_replays.py) 能在裁剪后独立运行，分别从两版的私有副本启动回放。对应回归见 `test_release_workflow`、`test_release_layout`、`test_config_upgrade` 和 `test_replay_day`。源码测试不能替代正式编译包验收。涉及跨服务安装或回切时，另查[安装专项](ops_services_evaluation.md#独立安装的跨进程验收)。涉及目录或运行权限时，在隔离目录核对[部署全周期专项](root_move.md#发布前专项)。

## 六、main 分支保护（核对时未启用）

- GitHub 检查会自动运行。最近一次核对 main 未启用保护和适用规则，当前没有远端强制合入限制。
- 团队仍要求通过 PR 合入，禁止直接推送、强推或删除 main。管理员绕过与必需检查需由获授权的仓库管理者另行设置和验证。
- 修改入口：GitHub 仓库 Settings -> Branches / Rulesets

## 七、常用命令速查

```bash
git status -sb                 # 查看分支及领先/落后情况
git switch main; git pull      # 同步主线
git switch -c fix/xxx          # 从当前 HEAD 开修复分支
git log --oneline -10          # 最近提交
gh pr status                   # 我的 PR 状态
gh pr view --web               # 浏览器打开当前 PR
gh pr checks                   # 查看 PR 检查（CI）结果
```

## 受托开发机一条命令

已推送 GitHub 且本机工作区干净时执行 `bash tools/verify_control.sh`。要求已有 origin、aitc-test、测试机 SSH 及隔离运行权限。先核对分支和最新主干，再向测试机 Git 临时引用同步同一 SHA。只在测试机的新临时网络和文件目录中，以非特权用户运行。依赖不符、基点漂移或测试机不可达时停止。勿从未经审查的第三方分支运行脚本，公开 CI 无测试机凭据。

脚本输出独立结果目录，其中 `tongzhou.json` 记录保护项，`ops-ci.json` 为同次四组发现中生成的 Agent 摘要，`comparison.json` 为两个独立导出版本的固定 267 口五批对照。仓库经验、配置与夹具指纹随版本核对。任何差异先定位，业务预期变化需单列原因和独立反例。没有可用基线时不得宣称跨版本等价。高风险改动另核相关历史回放，资料不够时逐项标记。测试机结果暂未接入 GitHub 强制检查，不能用旧提交结果替代。
