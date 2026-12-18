# 性能评测剖面（Perf Profile）

性能评测剖面与质量评测并列，复用 RunStore、ArtifactStore、身份指纹、SUT 描述、工作台、报告与定时基础设施，但不改变质量评测的既有语义。它回答的是“固定语料、固定写入与检索原语下，系统在不同并发档位的吞吐、延迟、拐点和安全阀位置”，不替代质量评测，也不用单次 QPS 替代质量结论。支持的待评测项目、环境部署、快速执行与对比判定细则见 [性能对比评测与部署指南](perf-comparison.md)。

## 范围与边界

本轮交付：

- `mem-eval-perf-sut-v1` 通用 HTTP SUT 协议与 HTTP 客户端/服务端。
- `selftest` 与 `jiuwen`（agent-memory）参考适配器。
- 独立 perf-stub 网关：本地 BGE-M3 embedding + 确定性 chat stub，无缓存、无重试、无排队改序。
- 执行器、写入/检索梯度、可见性探针、安全阀、隔离编排、报告、跨系统对照与只读工作台 API。
- 独立 `mem-perf` CLI；不修改 `mem-eval` / `mem-daily`。

本轮不做：外部系统的独立 perf 适配服务、前端 perf 页面、定时 perf 计划。当前内置参考适配器只有 `selftest` 与 `jiuwen`；正式 60 秒/7 档单轮容量测量以手工计划执行，未接入周期任务。

## 模块地图

| 路径 | 职责 |
| --- | --- |
| `mem_eval/common/contracts/perf.py`、`perf_results.py` | `PerfPlan`、`PerfCorpus`、`PerfLoadProfile`、`PerfGatewayProfile`、`PerfComparability`、`PerfSample`、`PerfLevelResult`、`PerfLadderStop` |
| `mem_eval/metrics/perf_ladder.py` | 延迟分位数、梯度档汇总、拐点三值、失败率、双峰检测 |
| `mem_eval/sut/perf_protocol.py`、`perf_http_client.py`、`perf_http_service.py` | `PerfSUT` 协议与 HTTP 传输 |
| `mem_eval/sut/perf_selftest.py`、`perf_jiuwen.py` | 内建 selftest 与 agent-memory 参考适配器 |
| `mem_eval/storage/schema.py`、`perf_store.py` | `perf_runs` / `perf_levels` / `perf_samples` 持久化（`user_version` 1→2） |
| `mem_eval/engine/perf/` | 运行身份、执行器、汇总、runner、校验 |
| `mem_eval_workbench/perf/` | 隔离策略、计划加载、perf-stub 网关、网关天花板探测、运行编排 |
| `mem_eval_workbench/reporting/perf_report.py` | 单 run 报告与跨系统对照报告 |
| `mem_eval_workbench/server/routes/perf.py` | 只读 `/api/perf/*` |
| `mem_eval_workbench/cli/perf_cli.py` | `mem-perf` 入口 |

依赖方向保持 `mem_eval.common ← mem_eval.{storage,sut,metrics,engine} ← mem_eval_workbench`。`mem_eval` 不依赖网关或工作台内部实现；`perf_jiuwen` 对 `jiuwen_memory` 的导入保持延迟。

## SUT 协议 `mem-eval-perf-sut-v1`

SUT 是独立 HTTP 服务，围绕三个逻辑 store 名称工作：`corpus`（顺序语料与检索梯度）、`add`（写入梯度）、`warmup`（预热与可见性探针）。协议端点：

- `GET /healthz`：存活检查。
- `POST /v1/identity`：返回协议名与可比性声明（`describe()`）。
- `POST /v1/reset`：清空指定 store，返回清理前后计数；实现必须确保清空后计数为 0。
- `POST /v1/memories/add`：向指定 store 写入一条 turn。
- `POST /v1/memories/search`：在指定 store 检索，返回字符串列表。
- `POST /v1/count`：返回 store 当前条数。

认证可选：启动服务时通过 `--token-env` 指定环境变量；plan 的 `sut.token_env` 指向同名变量。token 不写入 plan、数据库或日志。服务默认只绑定回环地址，错误响应脱敏。

`sut.timeout_s` 同时约束普通请求与 `reset` 清理请求；批量删除较慢的 SUT（例如 7 档正式测量收尾时清理 1280 条写入）需要预留更长时间，否则 `verify` 会报告 cleanup error。

`selftest` 适配器使用内存分 store 实现，声明 `embedding_model="none"` 与 `embedding_via_gateway=false`，用于校验协议、指标、持久化与报告链路。`jiuwen` 适配器通过 `jiuwen_memory.api` 装配运行时，使用 scope 隔离 `corpus/add/warmup` 三个 store，reset 通过枚举 unit 后 `DeleteSelector(PURGE)` 并断言计数归零。

`jiuwen` 适配器的 `config_path` 需要传入**内核两层命名空间配置**（即 agent-memory 部署配置中 `memory_api` 段的内容），而不是带 `profile` / `memory_api` 外层包装的服务部署 YAML。使用部署 YAML 时请先抽取 `memory_api` 段，并保持 embedding 模型、维度、digest 与 plan 的 gateway profile 一致。

## 负载协议与指标口径

默认 `PerfLoadProfile`：并发档 `(1, 4, 8, 16, 32, 64, 128)`，检索每档 60 秒，写入每档 `level × 10` 次，单请求 SLA 60 秒，join grace 10 秒，runner 进程 RSS 上限 12288 MB，连续两档失败率安全阀 0.5，预热 2 个 turn，top-k 10，rounds 默认 1。冒烟/进度测量可缩短参数但运行时自动告警，且不得与正式阶梯数据直接对比。

执行顺序（每轮）：

1. 清理 `corpus` / `warmup` / `add`，并记录清理证据。
2. 向 `corpus` 灌入顺序语料（写入原语），随后顺序执行全部 QA 检索（单线程基线）。
3. 可见性探针：写入一个 turn 后轮询检索，记录可见耗时与内容匹配；用于发现异步索引场景下“写完立刻查不到”的假失败。
4. warmup 后，按档交错执行检索梯度与写入梯度：同一档内先检索（固定时长、闭环并发），再在独立 `add` store 上执行 `level × add_multiplier` 次写入；每个档位开始前清空 `add` store。检索固定时长，不把慢请求折算成少请求；时间用单调时钟，逐请求记录原始样本。
5. 每档记录 runner 进程 RSS、失败率、stragglers、invalid 标记；连续两档失败率超过阀门，或 RSS 超限，或出现 stragglers，则记录 `ladder_stop` 并停止更高档位。
6. 收尾清理三个 store，写入 summary、summary.csv、环境快照与 raw 逐请求 JSONL。

关键口径：

- 延迟分布：`n`、`mean`、`min`、`p50`、`p90`、`p95`、`p99`、`p999`（仅当 `n >= 1000` 时可靠）、`max`、`stdev`。p95 等靠小样本的极端值不单独作为容量结论。
- 检索 `empty_rate`：命中为空的比例；`empty_rate > 0` 时整档作废（invalid），不参与拐点。stragglers 同样使档位作废。
- 写入双峰：仅基于单线程顺序写入样本计算；`n >= 20` 且 `p90 > 2.5 × p50` 时 `bimodal=true`，此时报告建议主口径用 mean，禁止只引用 p50。
- 拐点三值（只使用有效档）：饱和点（相邻有效档吞吐增益 < 5%，包含下降）、峰值档（有效档吞吐最大）、断崖点（峰值后失败或吞吐 < 峰值的 80%）。断崖后不再外推。
- 单轮测量允许执行，但 `rounds < 2` 或实际完成轮次 `< 2` 时，summary/report 必须出现“单轮 / <10% 不构成结论”告警；非默认 `levels`、非默认 `search_duration_s`/`add_multiplier` 也会告警。其他负载字段非默认会改变 measurement fingerprint，阻断直接对比。

## 持久化布局

`<perf-root>` 默认是 `<bench>/perf`，工作台可用 `--perf-root` 覆盖：

```text
<perf-root>/
├── perf_runstore.sqlite           # perf_runs / perf_levels / perf_samples
├── artifacts/                     # 内容寻址 raw 逐请求 JSONL
└── runs/<run_id>/
    ├── plan.json
    ├── environment.json
    ├── summary.json
    ├── summary.csv
    └── report.md
```

Schema 版本从 1 升到 2，只新增 `perf_*` 表与索引，不迁移/不改写质量评测既有表。raw 样本按请求保存在 ArtifactStore，summary 通过 ArtifactRef（路径 + SHA-256 + 大小 + media type）引用；`verify` 会从 raw 重新计算档位统计并核对 summary。

## 隔离、锁与网关

- `perf run` 持有文件锁（默认 `<perf-root>/perf.lock`），同一 perf root 不允许并行运行。
- 可选 `isolation.yml`：`enabled`、`lock_path`、`allowed_container_patterns`、`stop_commands`。开启后先执行 stop 命令，再抓 `docker ps` 快照；不允许的容器名会阻止运行并写入环境证据。所有配置项未知即报错，stop 命令只接受 argv 数组。
- 环境快照记录平台、CPU/内存、磁盘、容器、网关 `/health` 与 `/stats` 起止。网关健康要求 `ok=true` 且 model/dim/digest/workers/batch_max/batch_window_s/max_length/backlog 与 plan 完全一致；缓存与重试必须声明禁用。
- `perf-stub` 网关（`mem-perf gateway serve`）用本地 BGE-M3 提供 embedding，chat 返回固定 stub；不包含缓存、重试或隐藏排队。可用 `mem-perf gateway probe` 测共享 embedding 网关自身天花板。网关进程除运行环境中的 FlagEmbedding/torch 外，还需要本仓库的基础依赖（如 `PyYAML`、`httpx`）；它不依赖工作台 FastAPI/Pydantic 服务。
- 若 SUT 通过共享网关做 embedding，plan 的 `PerfGatewayProfile` 必须与网关完全匹配，且 comparability 应声明 `embedding_via_gateway=true`；此时 verify 会检查网关 embedding 调用增量必须大于 0。进程内本地 embedding 的参考适配器（含当前 jiuwen 参考部署）使用 `embedding_via_gateway=false`，verify 不检查 embedding 调用增量。

## CLI

安装后使用 `mem-perf`；未安装 editable console script 时也可用 `python -m mem_eval_workbench.cli.perf_cli`：

```bash
# 启动 stub 网关（通常用带 FlagEmbedding/torch 的 venv）
mem-perf gateway serve --model-path /path/to/bge-m3 --dimensions 1024 \
  --digest local-bge-m3 --host 127.0.0.1 --port 8100 --batch-max 16 --workers 1

# 启动 SUT 服务
mem-perf sut serve --kind selftest --host 127.0.0.1 --port 8200
mem-perf sut serve --kind jiuwen --host 127.0.0.1 --port 8201 \
  --jiuwen-config /path/to/jiuwen-kernel-config.yml --embedding-model bge-m3 \
  --embedding-dimensions 1024 --embedding-digest local-bge-m3

# 计划运行、校验、重渲染、跨系统对照
mem-perf run --config configs/perf/plan.selftest.example.yml \
  --perf-root work/perf --isolation-config configs/perf/isolation.example.yml
mem-perf verify --run-dir work/perf/runs/<run-id> --perf-root work/perf
mem-perf report --run-dir work/perf/runs/<run-id> --out work/perf/runs/<run-id>/report.md
mem-perf compare --run-dir work/perf/runs/<id-a> work/perf/runs/<id-b> \
  --out work/perf/comparison.md --ceiling work/perf/ceiling.json
mem-perf gateway probe --url http://127.0.0.1:8100 --levels 1,4,8 --seconds 5 \
  --out work/perf/ceiling.json
```

`run` 成功返回 0，校验失败返回 1，配置/计划错误返回 2。运行前必须确保网关与 SUT 服务已启动，且没有其他 perf 测量占用同一资源。

## 工作台只读 API

工作台配置 `WorkbenchConfig.perf_root` 可覆盖 perf root，`mem-workbench serve --perf-root` 对应同一配置；默认 `<bench>/perf`。新增只读接口：

- `GET /api/perf/runs?system=&status=&limit=`：列出持久化 perf run。
- `GET /api/perf/runs/{run_id}`：返回 run 记录、level 记录、summary、samples 引用与报告可用性。
- `GET /api/perf/runs/{run_id}/report`：返回 Markdown 报告（`text/markdown`）。

只读接口不触发执行、不修改数据库；路径解析经过 `safe_resolve_*` 校验。前端 perf 页与定时 perf 计划本轮未实现。

## 报告与对照纪律

单 run 报告包含：环境与可比性快照、检索梯度、写入梯度、拐点三值、安全阀/提前终止、隔离与清库证据、与参照对照、本章结论。invalid 档必须显示“作废”，单轮/非默认参数告警必须出现。

跨系统对照先输出可比性矩阵和并排表，再按 hard/soft 差异判定：

- hard 差异（例如 embedding model/dim/digest、LLM 模式、缓存/重试、语料 selection hash、负载参数、网关 profile、`write_contains_embedding`、测量指纹）会标记“不可直接比较”，禁止仅凭并排数字下速度结论。
- soft 差异（版本、存储后端、精排、进程模型、异步索引、检索/写入 API 名等）会明确列出并要求结合语义解读。
- 报告明确列出本轮未做项（多 Scope/多租户、召回质量专项、子阶段拆解、参数敏感度/交互效应）。

## 已确认限制

- `mem-perf` 仅新增独立入口；`mem-eval` / `mem-daily` 行为不变。
- 已在部署环境完成 selftest/jiuwen 的 60 秒/7 档单轮容量测量（jiuwen 收尾清理配置 `sut.timeout_s=900`）；结果只代表该部署当次快照，周期复测仍需另行执行。
- 共享网关天花板测试独立于 SUT 梯度；接近网关上限的系统不能解读为自身容量上限。
- 依赖 agent-memory SDK 的 `jiuwen` 参考适配器不保证在其他版本 SDK 上无需调整；其配置形态以两层内核配置为准。
- 内置 perf 参考适配器只有 selftest 与 jiuwen；其他项目需按 `mem-eval-perf-sut-v1` 自行部署或新增适配器。
- RSS 安全阀记录的是 runner 进程 RSS，不覆盖独立 SUT 服务进程；SUT 进程内存需由部署侧监控。
- `compare --ceiling` 只读取并展示 ceiling 的峰值字段，不校验其与 run 的网关 profile/档位/时长完全一致；使用前需人工确认。
