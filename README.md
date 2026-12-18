# Mem Eval Kit

多数据集记忆评测控制面、独立双进程模型网关、每日例行评测与 FastAPI Web 工作台。

## 架构概览

仓库采用三顶层包物理隔离布局，零过渡兼容层、零 `sys.path` 注入：

```text
mem_test_kit/
├── pyproject.toml / uv.lock      # 统一依赖锁定、CLI 入口与 ruff/mypy/pytest 配置
├── mem_eval/                     # 【顶层包 1】纯评测内核（零 Web / Gateway 内部耦合）
│   ├── common/                   #   contracts / ports / settings / errors / hashing / atomic_io / timefmt / repo_url / logging
│   ├── benchmark/                #   LongMemEval / LoCoMo / PersonaMem / BEAM / daily-v1 采样与注册表
│   ├── storage/                  #   SQLite WAL + PRAGMA user_version（RunStore / EvaluationJobStore / ArtifactStore / SUTJournal）
│   ├── model_access/             #   业务层单次代理调用、重试/退避、审计与任务协议
│   ├── sut/                      #   JiuwenMemory 与竞品适配器、observer、MCP/HTTP 客户端
│   ├── metrics/                  #   IR / QA / 延迟 / 缓存 / 根因诊断纯指标引擎
│   └── engine/                   #   identity / method_profile / launcher / lifecycle / finalize / comparison / replay / workers
├── mem_eval_gateway/             # 【顶层包 2】独立双进程模型网关与公共中继（零业务语义）
│   ├── config/                   #   provider policy / key pool / 热加载
│   ├── cache/                    #   SQLite WAL + user_version=3 + 端点无关 logical_model_id 缓存
│   ├── runtime/                  #   admission / lease / forwarder / server / telemetry
│   └── {llm,embedding,rerank}_gateway.py, public_relay.py
├── mem_eval_workbench/           # 【顶层包 3】接入形态与工作台
│   ├── daily/                    #   日评套件编排、时间盒、留存裁剪与孤儿进程回收、临时后端容器、竞品执行
│   ├── reporting/                #   单对象报告 / 汇总 / 同题配对 Diff / 跨天趋势 / migrations / 外置 assets
│   ├── server/                   #   FastAPI + Pydantic + Uvicorn（/healthz, /readyz, CSP, 同源保护）
│   ├── mcp/                      #   任务专属 loopback MCP 宿主与服务管理
│   ├── frontend/                 #   原生 ES Modules + 分层 CSS（零构建链，含 explorer 存储浏览器）
│   ├── perf/                     #   性能评测剖面隔离、perf-stub 网关、网关天花板探测与运行编排
│   └── cli/                      #   mem-eval / mem-daily / mem-perf / mem-workbench 薄 CLI
├── configs/                      # 脱敏配置模板（sampling / suites / profiles / sut / perf / environments.example.yml / local.env.example）
├── deploy/                       # Docker / Compose / systemd / nginx / release.sh 不可变发布脚本
├── scripts/check.sh              # 本地一键质量门禁
└── tests/                        # architecture（零基线）/ unit / integration / e2e
```

## 快速开始

### 1. 安装锁定环境

```bash
uv sync --frozen --python 3.11
```

安装完成后可直接使用四个统一 CLI：
- `mem-eval --help`：评测控制面与引擎命令（`ctl`、`e2e`、`ir`、`scheduler`、`cache-doctor`、`identity`）
- `mem-daily --help`：每日例行评测与报告生成（`run`、`target`、`prune`、`update`、`diff`、`summary`、`trend`）
- `mem-perf --help`：性能评测剖面（`run`、`verify`、`report`、`compare`、`gateway`、`sut`）
- `mem-workbench --help`：启动 FastAPI + Uvicorn 工作台（`serve`）或执行单个任务 worker（`worker`）

性能评测剖面与质量评测并列，复用 RunStore / ArtifactStore / 工作台 / 报告基础设施，提供固定语料与并发梯度的吞吐、延迟、拐点与安全阀测量。协议、指标口径、隔离与对照纪律见 [性能评测剖面](docs/architecture/perf-profile.md)；支持项目、环境部署、快速执行与对比判定见 [性能对比评测与部署指南](docs/architecture/perf-comparison.md)；配置模板在 `configs/perf/`。

使用 `mem-daily run --help` 或 `mem-workbench serve --help` 查看分组参数。交互式终端会突出显示命令和错误，设置 `NO_COLOR=1` 可关闭颜色。`mem-daily run`、`diff`、`summary` 和 `trend` 将 HTML 报告路径提示写到交互式标准错误流。重定向标准错误流后不输出这些提示，JSON 标准输出可直接用于脚本。

### 2. 配置环境变量

复制脱敏模板并填入本机端点与密钥（`configs/local.env` 已被 `.gitignore` 忽略，严禁提交密钥）：

```bash
cp configs/local.env.example configs/local.env
```

关键特性：
- **端点无关缓存**：通过 `MINI8_CACHE_MODEL_ID` 指定逻辑模型命名空间，物理 URL（协议/IP/域名）仅写入 SQLite provenance 审计列，切换 HTTPS 或中继不会导致存量缓存失效。
- **配置优先级**：`CLI 参数 > 进程环境变量 > configs/local.env > configs/suites/daily_suite.yml 默认值`，启动期 Fail-Fast 校验。

### 3. 启动工作台与网关

```bash
# 启动 FastAPI Web 工作台
uv run --frozen mem-workbench serve --host 127.0.0.1 --port 8744 \
  --bench /path/to/daily-bench --sut /path/to/sut

# 启动独立公共 LLM 中继
uv run --frozen python -m mem_eval_gateway.public_relay --help
```

生产主机部署请参考 `deploy/systemd/`、`deploy/nginx/` 与不可变发布脚本 [deploy/release.sh](deploy/release.sh)。

- Linux 发布前确保 `DEPLOY_DIR` 指向已有的 `current` 符号链接，旧版本可通过相同的 systemd 单元启动。使用共享虚拟环境的旧部署需先核对解释器路径。默认以当前版本为 Git 来源，也可设置 `SOURCE_REPO` 指向干净的本地仓库。
- `bash deploy/release.sh <ref>` 在独立 worktree 安装锁定依赖，原子切换链接并重启工作台。健康或就绪检查失败后切回旧版本并再次验证。保留旧目录，仍有运行中任务使用时不得删除。
- 升级后刷新已打开的工作台。调用 `POST /api/daily/runs/stop` 或 `/api/daily/runs/cancel` 时须在 JSON 请求中传入 `GET /api/daily/runs/active` 返回的 `batch_id` 和 `instance_id`，防止旧页面停止后续批次。

## 本地质量门禁

```bash
# 快速离线门禁（Shell/JS 语法 + Node ESM 单测 + 全仓 Ruff + 零基线架构护栏 + 全量单测 + 核心 mypy）
bash scripts/check.sh --fast

# 完整离线门禁（额外包含全量 integration 与 FastAPI TestClient 测试）
bash scripts/check.sh --full

# 启用本地 pre-commit 钩子
git config core.hooksPath .githooks
```

### GitHub Actions

PR 和主分支推送会并行运行五项检查。运行页的 Test results 摘要集中列出各套件的通过、失败和跳过数量以及总计。报告缺失时只显示已收集的小计。任务失败时，已有的 JUnit 文件保留 5 天。可用 `bash scripts/check.sh --stage <分组>` 复现各组的测试部分。

| 分组 | 覆盖范围 |
| --- | --- |
| `static` | Shell 与 JS 语法、Ruff、mypy 和架构测试。CI 另跑 ShellCheck 和 wheel 构建校验 |
| `unit` | Node.js 24 前端单测和基础 Python 单测 |
| `integration` | 离线集成测试和工作台 API |
| `jiuwen` | 依赖 Agent Memory SDK 的单元与集成测试 |
| `browser` | Chromium 下的工作台交互与离线报告布局 |

本地 `--fast` 和 `--full` 不联网安装 SDK。缺少 SDK 时会逐项标记跳过。CI 将这些用例交给独立的 `jiuwen` 任务，安装失败、结果缺失、空报告或跳过都会导致 CI 失败。日志中的 `deselected` 表示该用例由其他分组负责。要在本机单独验证兼容性，可在仓库根目录执行以下命令。

```bash
UV_PROJECT_ENVIRONMENT=work/ci-jiuwen uv sync --locked --python 3.11
uv pip install --python work/ci-jiuwen/bin/python "$(grep '^JiuwenMemory @ ' configs/sut/native-suts.requirements.txt)"
PYTHON_BIN=work/ci-jiuwen/bin/python bash scripts/check.sh --stage jiuwen
```

浏览器测试只使用本地样例。先安装测试依赖和 Chromium，再执行以下命令。

```bash
npm ci --prefix tests/e2e/mem_eval_workbench --ignore-scripts
tests/e2e/mem_eval_workbench/node_modules/.bin/playwright install chromium
PLAYWRIGHT_CHANNEL=chromium bash scripts/check.sh --stage browser
```

详细架构与规范请阅读 [AGENTS.md](AGENTS.md)、[全景工程整改设计方案](docs/architecture/engineering-overhaul-design.md) 与 [编码与工程规范](docs/architecture/coding-standards.md)。

### 定时任务管理和手动补跑

在「任务管理」总表下方的「定时任务管理」查看各项任务的运行周期、已保存方案数、每个方案的题量和下次触发时间。时间均按上海时区计算，新安装默认关闭定时。

| 计划 ID | 定时日期 | 默认触发时间 | 默认截止时间 | 默认题集 |
| --- | --- | --- | --- | --- |
| `daily` | 周一至周五 | 00:00 | 08:00 | 正式日评 1,152 题 |
| `weekly_locomo` | 周六 | 00:00 | 不限时 | LoCoMo Refined 全量 1,382 题、10 段完整对话 |

- 点「编辑」在当前行下方依次设置定时器、运行方案、代码和题集。运行方案可多选。日评、周评和「发起评测」共用选题面板。「按数据集」中，LoCoMo Refined 由一个开关控制。启用后可选择 500 题或全量 1,382 题。调整题量会选满该范围并保留其他数据集，点「全选」沿用当前题量。「按测试维度」与「按数据集」共用同一份选择，也可按题号建立定向题单。周评默认选中 LoCoMo Refined 全量题集，可修改为其他数据集组合或定向题单。日评和周评各自保存，互不影响。
- 横条始终显示已保存配置。无论从任务管理、发起评测的日评或周评入口点「立即运行」，还是由定时器触发，都读取最后一次保存成功的配置。草稿、取消编辑或保存失败均不改变执行内容。关闭定时仍可手动运行。有批次运行时可编辑和查看进度，空闲后需手动启动。
- 「代码配置」中，评测工具（默认 `master`）、Agent Memory（默认 `mem2.0`，支持官方仓或 Fork 仓）、Resurface（默认 `main`）和 mnemotree（默认 `main`）均填写 HTTPS 仓库地址和分支名或提交 ID，每次定时或手动运行均拉取对应最新代码并在隔离检出目录中执行。旧计划首次加载时会自动将原默认固定提交升级为分支配置并保留用户自定义提交。
- 启动批次时按已保存的配置拉取评测工具、Agent Memory 和本次选中的竞品，并在隔离检出目录中切换至最新评测工具版本后执行。分支在每次运行时解析为最新提交，指定提交时校验实际版本，任一检出失败立即中止。批次目录下的 `.console-suite/code.json` 记录启动配置，`.console-suite/resolved-code.json` 与 `.console-suite/suite.json` 记录各仓实际解析的完整与短提交 ID，并在运行日志与批次详情页展示。
- 启动器按仓库地址隔离 Git 镜像。成功拉取分支或 `HEAD` 后，镜像保留对应引用，供下次拉取时协商增量。旧镜像缺少持久引用时，升级后首次拉取仍可能需要全量下载。远端拉取失败时不会使用旧版本启动评测。
- 补跑保留计划归属，记录为手动触发，不占用当天的定时记录，也不发送定时飞书报告。周评独立成批，不计入正式日评趋势。
- 在「评测趋势」切换「日评」和「周评」，各自查看趋势与报告归档。按样本集、评测对象和配置分别取每天或每周（周一至周日）最新一次完整结果。先看各配置最新完整结果，再看趋势图。日评和周评共用趋势图，只有一期时按配置分开展示数据点和数值，满两期后按时间连线。各配置按 Agent Memory 基线、关闭推理关键词、Resurface、mnemotree 的顺序展示，其余配置排在后面。卡片、图例和图表用相同的颜色和点形标识配置。悬停图例可突出对应配置，点击图例可隐藏或恢复曲线。点击数据点或数值标签可打开对应报告。版本与配置变化可展开「变更记录」查看。
- 「记忆检视」按对话样本展示记忆和关联题目。数据集名表示对话来源，错题按钮上的数字是报告题号。展开「样本详情」可查看对话 ID 和对应的报告题号。
- 「自定义评测」也能选择 LoCoMo 全量题集，仍按单任务、对比或扫描处理。记忆方案的日评、周评标签表示该方案被哪些计划选中。
- `GET /api/routine-plans` 返回计划和运行方案。`POST /api/routine-plans/{plan_id}` 保存计划，`POST /api/routine-plans/{plan_id}/run` 仅按已保存配置启动。`POST /api/daily/runs` 指定 `routine_plan` 时不接受临时覆盖字段。独立批次和自定义评测直接提交 `sample` 对象，包含 `view` 和 `quotas` 或 `kind=targeted` 和 `query_ids`。
- `mem-daily run --sampling-config <选题文件.yml>` 直接指定选题配置。未指定时使用套件中的配置，仓库默认文件为 `configs/sampling/selection.yml`。启动时工作台为每个批次写入实际选题文件。历史报告按当时的题量展示。
- 工作台用内置调度线程统一触发，`--no-scheduler` 可关闭线程。迁移部署时请先核对并停用已有的独立 systemd 计时器或 cron 任务，避免重复运行。旧版 `.daily-schedule.json` 和第 1 版 `.routine-plans.json` 首次加载时转换为报告根目录下的第 2 版 `.routine-plans.json`，保留原选题和定时触发历史。已保存的 422 题计划仍为 422 题。要扩充至 1,152 题，将 LoCoMo Refined 和 PerLTQA 中文分别选满 500 和 300 题，核对总数后保存。
- 可公开读取的报告目录使用 `0755`，报告文件使用 `0644`。计划和触发状态文件保持私有。此设置适用于新生成的报告，不会批量重写历史报告。
