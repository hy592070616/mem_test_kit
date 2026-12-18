# 性能对比评测与部署指南

本文档面向需要部署待评测记忆系统并执行跨系统性能对比的使用者。它说明 `mem-perf` 当前支持哪些项目、每个项目需要怎样的运行环境、计划如何编写、对比评测如何计算与判定，以及如何扩展新的待评测项目。

性能对比评测与质量评测是两条独立链路：

- **性能对比评测**使用 `mem-eval-perf-sut-v1`、`mem-perf run/verify/compare`，比较固定语料和固定负载下的吞吐、延迟、拐点与安全阀位置。它是本文档的主题。
- **质量评测**使用 `mem-eval-sut-v1`、`mem-eval` / `mem-daily`，比较回答与检索质量。仓库中的 `configs/sut/*.yml`（`jiuwen`、`resurface`、`mnemotree`、`starwing`）属于质量评测配置，不是 `mem-perf` 的性能计划，不能直接作为 `--config` 传给 `mem-perf run`。

协议、指标与实现的架构说明见 [性能评测剖面](perf-profile.md)。

## 1. 支持的项目与边界

当前 `mem-perf` 内置的参考适配器只有两个：

| 项目标识 | `plan.sut.kind` | 适配器 / 服务 | 协议 | 典型部署方式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| selftest | `selftest` | `SelfTestPerfSUT`，通过 `mem-perf sut serve --kind selftest` 启动 | `mem-eval-perf-sut-v1` | 单进程内存服务；无外部存储、无模型依赖 | 用于验证协议、执行器、持久化、报告与对比链路；声明 `embedding_model="none"`、`embedding_via_gateway=false`；**不代表真实项目容量结论** |
| jiuwen | `jiuwen` | `JiuwenPerfSUT`，通过 `mem-perf sut serve --kind jiuwen` 启动 | `mem-eval-perf-sut-v1` | 先用 agent-memory 运行时环境装配内核，再暴露 perf HTTP 服务 | 需要 `jiuwen_memory` SDK、内核配置、模型与存储后端；默认本地 embedding，`embedding_via_gateway=false` |
| 其他项目 | 自定义标签 | 由项目自行实现 HTTP 服务；`mem-perf` 通过 `plan.sut.base_url` 连接 | `mem-eval-perf-sut-v1` | 任意可并发提供 HTTP 端点的服务 | `plan.sut.kind` 是用于身份与报告的自由文本标签；`mem-perf sut serve` 没有对应 `--kind` 内置实现，需要项目自己部署服务 |

支持边界需要特别注意：

- 质量评测侧的 `jiuwen`、`resurface`、`mnemotree`、`starwing` 适配器使用 `mem-eval-sut-v1`，不能直接用于 `mem-perf`。需要把其中某个项目纳入性能对比时，必须按第 6 节暴露 `mem-eval-perf-sut-v1` 服务，或在 `mem_eval/sut/` 中新增对应的 `PerfSUT` 适配器。
- 当前没有内置的外部项目 perf 适配服务；没有代码实现的项目不能仅靠修改 `system` 名称就认为已支持。
- `plan.sut.kind` 不限制取值，但 `plan.sut.expected_protocol` 必须是 `mem-eval-perf-sut-v1`；`mem-perf run` 会调用 SUT 的 `/v1/identity` 并校验协议与可比性声明。
- 对比报告只做性能口径对照，不计算 Recall@10 等召回质量分数，也不替代质量评测。

## 2. 运行环境与目录

### 2.1 控制面环境（运行 `mem-perf`）

`mem_test_kit` 要求 Python 3.11 及以上。推荐在仓库根目录创建锁定环境：

```bash
uv sync --frozen --python 3.11
uv run --frozen mem-perf --help
```

如果环境没有安装 console script，可以使用等价入口：

```bash
python -m mem_eval_workbench.cli.perf_cli --help
```

运行 `mem-perf` 的工作目录应能读取仓库中的 `configs/perf/*.yml`。建议使用独立的 `work/perf`（或其它非 Git 跟踪目录）作为 `--perf-root`，避免把 SQLite、token、日志和报告提交到 Git。

### 2.2 网关模型环境

`perf-stub` 网关在启动时加载本地 BGE-M3，需要运行环境中存在 `torch` 与 `FlagEmbedding`；工作台控制面环境不需要安装这两个重型依赖。推荐两种方式：

1. 使用已安装 `torch`、`FlagEmbedding` 的模型环境（例如 agent-memory 的虚拟环境），通过 `PYTHONPATH` 指向本仓库源码执行模块入口：

   ```bash
   PYTHONPATH=/path/to/mem_test_kit \
     /path/to/model-env/bin/python \
     -m mem_eval_workbench.cli.perf_cli gateway serve ...
   ```

2. 单独创建同时安装本项目依赖与 `torch`、`FlagEmbedding` 的环境，再使用 `mem-perf gateway serve`。

网关进程还需要本仓库的基础 Python 依赖（如 `PyYAML`、`httpx`），但不依赖工作台 FastAPI 服务；它本身就是独立的标准库 HTTP 服务。不要把模型路径或密钥写入仓库配置。

### 2.3 jiuwen 运行时环境

`jiuwen` 适配器直接调用 `jiuwen_memory.api.assemble_runtime()`，因此运行环境必须满足：

- 已安装 `jiuwen_memory` SDK（通常位于 agent-memory 的虚拟环境）。
- 可按内核配置访问 Redis、Elasticsearch、Milvus 等存储后端；本仓库不负责启动、停止或重配这些共享基础设施。
- 本地存在 BGE-M3 模型文件（若使用本地 embedding）；若配置使用共享网关 embedding，则需同时调整内核配置并声明 `--embedding-via-gateway`。
- 通过 `PYTHONPATH=/path/to/mem_test_kit` 让该环境能够导入 `mem_eval_workbench.cli.perf_cli`。

参考部署中使用的环境变量由内核配置的占位符读取，典型名称包括：

| 环境变量 | 用途 |
| --- | --- |
| `REDIS_URL` | Redis 连接地址 |
| `ES_HOSTS` | Elasticsearch 地址 |
| `MILVUS_URI` | Milvus 地址 |
| `MILVUS_COLLECTION` | 独立向量 collection；建议为性能评测专用名称 |
| `EMBED_MODEL` | BGE-M3 模型路径 |
| `RERANK_MODEL` | rerank 模型路径；关闭 rerank 时仍可能被配置占位符引用 |
| `LLM_API_KEY` | 内核配置占位符需要的一个非空值；参考部署在关闭推理时使用占位值 |
| `PERF_SUT_TOKEN` | perf SUT 的 Bearer token（服务端和 runner 必须一致） |

实际必需变量以所使用的 agent-memory `memory_api` 配置为准。不要修改 `agent-memory` 部署目录或共享存储中的其他项目数据。

### 2.4 perf root 布局

`<perf-root>` 默认是 `<bench>/perf`，也可以通过 `--perf-root` 指定。一次运行会生成：

```text
<perf-root>/
├── perf_runstore.sqlite           # perf_runs / perf_levels / perf_samples
├── artifacts/                     # 内容寻址的 raw 请求 JSONL
└── runs/<run_id>/
    ├── plan.json
    ├── environment.json
    ├── summary.json
    ├── summary.csv
    └── report.md
```

`run` 完成时会自动渲染 `report.md` 并执行一次 `verify`；`verify` 默认要求报告存在。所有运行时产物都应留在 perf root 中，不要纳入版本库。

### 2.5 访问 token

SUT 服务认证是可选的，但推荐为每个环境生成独立 token。token 只通过环境变量传递，plan 只保存变量名：

```bash
mkdir -p work/perf
openssl rand -hex 16 > work/perf/sut.token
chmod 600 work/perf/sut.token
export PERF_SUT_TOKEN="$(cat work/perf/sut.token)"
```

启动 SUT 服务时传入 `--token-env PERF_SUT_TOKEN`，执行 `mem-perf run` 时也在同一环境中导出同名变量。服务端与 runner 的 token 不一致会返回 HTTP 401。不要把 token 值写入 plan、文档、日志或提交记录。

## 3. 部署步骤

### 3.1 启动 perf-stub 网关

`perf-stub` 网关提供：

- `GET /health` 与 `GET /healthz`：健康与负载配置检查；
- `GET /stats`：`embed_calls`、`embed_texts`、`embed_batches`、`embed_s`、`chat_calls` 等计数；
- `POST /v1/embeddings`：本地 BGE-M3 dense embedding；
- `POST /v1/chat/completions`：确定性 chat stub（固定返回 `{"facts": [], "ok": true}`），不使用真实 LLM；
- `GET /v1/models`：模型列表。

推荐使用与 plan 相同的端口和参数启动。例如使用本仓库示例计划的默认配置（端口 8100、`batch_max=16`）：

```bash
mkdir -p work/perf/logs work/perf/pids
PYTHONPATH=/path/to/mem_test_kit \
  /path/to/model-env/bin/python \
  -m mem_eval_workbench.cli.perf_cli gateway serve \
  --model-path /path/to/bge-m3 \
  --model-name bge-m3 \
  --dimensions 1024 \
  --digest local-bge-m3 \
  --max-length 1024 \
  --batch-max 16 \
  --batch-window 0.02 \
  --workers 1 \
  --torch-threads 8 \
  --host 127.0.0.1 \
  --port 8100 \
  --backlog 256 \
  > work/perf/logs/gateway.log 2>&1 &
echo $! > work/perf/pids/gateway.pid
```

网关启动参数与 plan 的关系如下。`run` 启动前会请求 `/health` 并按这些字段校验，任一项不一致都会拒绝运行：

| 网关参数 | plan 字段 | `/health` 返回字段 |
| --- | --- | --- |
| `--model-name` | `gateway.model` | `model` |
| `--dimensions` | `gateway.dimensions` | `dim` |
| `--digest` | `gateway.digest` | `digest` |
| `--workers` | `gateway.workers` | `workers` |
| `--batch-max` | `gateway.batch_max` | `batch_max` |
| `--batch-window` | `gateway.batch_window_s` | `batch_window_s` |
| `--max-length` | `gateway.max_length` | `max_length` |
| `--backlog` | `gateway.backlog` | `backlog` |
| `--host` / `--port` | `gateway.base_url` | 由访问地址决定 |

plan 中的 `gateway.chat_stub`、`gateway.cache_disabled`、`gateway.retry_disabled` 必须为 `true`，否则 `run` 的 preflight 会直接失败。`gateway.base_url` 不参与指纹计算，但必须是实际可访问的网关地址。

等待健康检查：

```bash
curl -fsS http://127.0.0.1:8100/health
```

重要口径：即使 SUT 使用本地 embedding（例如参考 `jiuwen` 配置），`mem-perf run` 仍会要求共享网关在线并完成健康检查、环境快照和 `/stats` 起止采集。不要只启动 SUT 而省略网关。

### 3.2 启动 selftest SUT

selftest 使用内存分 store，适合先验证协议、执行器、持久化、报告和对比链路：

```bash
export PERF_SUT_TOKEN="$(cat work/perf/sut.token)"
PYTHONPATH=/path/to/mem_test_kit \
  /path/to/kit-env/bin/python \
  -m mem_eval_workbench.cli.perf_cli sut serve \
  --kind selftest \
  --host 127.0.0.1 \
  --port 8200 \
  --token-env PERF_SUT_TOKEN \
  --backlog 256 \
  > work/perf/logs/selftest.log 2>&1 &
echo $! > work/perf/pids/selftest.pid
curl -fsS http://127.0.0.1:8200/healthz
```

selftest 声明：

- `embedding_model="none"`、`embedding_digest="none"`、`embedding_via_gateway=false`；
- `llm_mode="disabled"`、`rerank_enabled=false`；
- 进程模型为 HTTP，后端为内存字典，检索按 token 重叠度排序。

因此 selftest 与真实使用 BGE-M3 embedding 的项目在对比报告中被判定为“不可直接比较”（embedding 与写入是否含 embedding 等 hard 字段不同）。这是预期行为，不要把 selftest 的 QPS 当作真实项目容量。

### 3.3 启动 jiuwen（agent-memory）参考 SUT

#### 3.3.1 准备内核配置

`JiuwenPerfSUT` 的 `--jiuwen-config` 需要 agent-memory 的**内核两层命名空间配置**，即部署 YAML 中 `memory_api` 段的内容，而不是包含 `profile` / `memory_api` 外层包装的完整部署 YAML。若直接传入完整部署 YAML，可能报未知顶层段（例如 `profile`）。

可以用下面的方式从 agent-memory 部署配置中抽取并关闭 rerank / BGE fp16：

```bash
python - <<'PY'
from pathlib import Path
import yaml

source = Path("/path/to/agent-memory/deploy/docker/local/config.yml")
target = Path("work/perf/jiuwen-config.yml")
config = yaml.safe_load(source.read_text(encoding="utf-8"))["memory_api"]
globals_section = config["globals"]
globals_section["rerank_enabled"] = False
globals_section["embedder_bge_m3_fp16"] = False
globals_section["reranker_bge_fp16"] = False
globals_section["policies"]["rerank.enabled"] = "false"
target.parent.mkdir(parents=True, exist_ok=True)
target.write_text(
    yaml.safe_dump(config, sort_keys=False, allow_unicode=True),
    encoding="utf-8",
)
PY
```

关闭 rerank 与 fp16 是为了让实际运行配置与 `JiuwenPerfConfig` 的 `rerank_enabled=false` 声明一致，并避免不必要的性能和数值差异；如部署确实需要其他配置，必须同步修改适配器声明与可比性字段，而不能只改内核配置。

#### 3.3.2 启动命令

```bash
export PYTHONPATH=/path/to/mem_test_kit
export REDIS_URL=redis://127.0.0.1:6379/0
export ES_HOSTS=http://127.0.0.1:9200
export MILVUS_URI=http://127.0.0.1:19530
export MILVUS_COLLECTION=mem_eval_perf_vectors
export EMBED_MODEL=/path/to/bge-m3
export RERANK_MODEL=/path/to/bge-reranker-v2-m3
export LLM_API_KEY=unused
export PERF_SUT_TOKEN="$(cat work/perf/sut.token)"
/path/to/agent-memory-env/bin/python \
  -m mem_eval_workbench.cli.perf_cli sut serve \
  --kind jiuwen \
  --host 127.0.0.1 \
  --port 8201 \
  --token-env PERF_SUT_TOKEN \
  --backlog 256 \
  --jiuwen-config work/perf/jiuwen-config.yml \
  --org-prefix mem-eval-perf-e2e \
  --version agent-memory-local \
  --embedding-model bge-m3 \
  --embedding-dimensions 1024 \
  --embedding-digest local-bge-m3 \
  --process-model http \
  --notes perf-e2e \
  > work/perf/logs/jiuwen.log 2>&1 &
echo $! > work/perf/pids/jiuwen.pid
curl -fsS http://127.0.0.1:8201/healthz
```

参数与声明的对应关系：

- `--org-prefix` 与 `--space` 组成 jiuwen 的 scope；三个逻辑 store 的 org 分别为 `<prefix>-corpus`、`<prefix>-add`、`<prefix>-warmup`。不同环境应使用唯一前缀，避免互相清库。
- `--version`、`--backend`、`--process-model`、`--notes` 等参数进入 comparability 声明和报告；它们应与实际部署一致。参考适配器将 `write_api` 固定为 `MemoryAPI.add(system_metadata={infer:false})`，`retrieval_api` 固定为 `MemoryAPI.search`，`reset_semantics` 固定为 `scope-list-and-purge-assert-zero`。
- `--embedding-model`、`--embedding-dimensions`、`--embedding-digest` 必须与 plan 的 `gateway` profile 以及实际 embedding 一致。参考 E2E 使用本地 BGE-M3，因此保留 `--embedding-via-gateway` 默认关闭；只有内核配置实际把 embedding 路由到共享网关时才应传 `--embedding-via-gateway`，此时 `verify` 会检查网关 `embed_calls` 增量必须大于 0。
- `reset` 会枚举该 scope 下的 unit 并调用 `DeleteSelector(PURGE)`，最后断言计数为 0。它只清理该前缀下的 `corpus`/`add`/`warmup` 三个 store，不清理整个 Milvus/ES/Redis 集群。
- `sut.timeout_s` 同时约束普通请求与 reset 清理请求。7 档正式测量在 `add_multiplier=10` 时，最后收尾需要删除约 1280 条写入；参考部署需要把 `sut.timeout_s` 提高到 `900.0`，否则可能在 300s 超时并导致 `verify` 报 cleanup error。清理慢的具体原因是后端删除索引耗时，不应通过删除断言或跳过清理来绕过。

### 3.4 隔离配置与文件锁

`perf run` 会持有文件锁（默认 `<perf-root>/perf.lock`），同一个 perf root 不允许并行运行。隔离策略模板见 [isolation.example.yml](../../configs/perf/isolation.example.yml)：

```yaml
enabled: false
lock_path: work/perf/perf.lock
allowed_container_patterns:
  - "^agent-memory-evaluation-.*$"
stop_commands: []
```

- `enabled: false`：不检查容器，不执行 stop 命令，适合本地或专用机器。
- `enabled: true`：先执行 `stop_commands`（每项必须是 argv 数组，单条 120 秒超时），再抓 `docker ps` 快照；所有运行中的容器名必须匹配至少一个 `allowed_container_patterns` 正则，否则阻止运行并写入 `environment.json`。Docker 不可用也会失败。
- 共享机器上不要随意把共享基础设施列入 stop 命令；只停止明确属于本次测量的容器或服务。
- 配置出现未知键、非字符串列表或非法布尔值会直接报错。

准备就绪后可等待两个 SUT 的 `/healthz` 并开始执行。

## 4. 计划文件与执行

### 4.1 plan 字段

`PerfPlan` 支持 JSON 或 YAML。两个可直接加载的示例在 `configs/perf/`：

- [plan.selftest.example.yml](../../configs/perf/plan.selftest.example.yml)：selftest，端口 8100/8200。
- [plan.jiuwen.example.yml](../../configs/perf/plan.jiuwen.example.yml)：jiuwen，端口 8100/8201。

主要字段：

| 字段 | 说明 |
| --- | --- |
| `plan_version` | 当前为 `1` |
| `run_id` | 必须匹配 `[A-Za-z0-9][A-Za-z0-9._-]{0,127}`；相同 `run_id` 已存在时 runner 拒绝覆盖。省略时 loader 生成 `perf-<sanitized-system>-<UTC时间戳>`；也可用 `--run-id` 覆盖 |
| `system`、`label` | 报告与对比中的系统名和标签 |
| `corpus` | 必须内联完整语料；包含 `conv_id`、`sample_id`、`dataset_sha256`、`selection_sha256`、`turns`、`qa`。`turns` 每项含 `dia_id`、`session`、`speaker`、`text`、可选 `event_time`；`qa` 每项含 `conv_id`、`qa_idx`、`category`、`question`、可选 `question_sha256`、`evidence_dia_ids` |
| `load` | 并发档、检索时长、写入倍数、SLA、join grace、RSS 上限、安全阀、预热、轮数、top-k、可见性超时 |
| `gateway` | 网关地址、模型、维度、digest、worker/batch/backlog、chat stub、缓存/重试禁用声明 |
| `sut` | `kind`、`base_url`、`token_env`、`timeout_s`、`expected_protocol` |

语料身份约束：

- `selection_sha256` 不是任意的：它由选中 `turns` 的 `dia_id` 列表和 `qa` 的 `[conv_id, qa_idx]` 列表按 canonical JSON 计算，代码在构造 `PerfCorpus` 时会重新计算并校验；不匹配会直接拒绝计划。可使用 `mem_eval.common.contracts.perf.compute_selection_sha256` 生成。
- `dataset_sha256` 是声明式的冻结数据来源 hash，代码不读取原始数据集文件重新校验；生成计划时应由实际冻结数据集计算并保持一致。
- `question_sha256` 缺失时由 `PerfQA.from_dict` 根据 question 计算。
- `corpus` 当前要求内联完整 `turns`/`qa`，不是路径引用；从 LoCoMo 等原始语料构造计划时，需要生成这个内联结构（示例计划可用于验证链路，但不是正式容量语料）。

负载默认值：

```text
levels = (1, 4, 8, 16, 32, 64, 128)
search_duration_s = 60.0
add_multiplier = 10
sla_ms = 60000.0
join_grace_s = 10.0
rss_limit_mb = 12288.0
valve_fail_ratio = 0.5
warmup_turns = 2
rounds = 1
top_k = 10
visibility_timeout_s = 30.0
```

正式 7 档计划应使用上述默认 levels、60 秒检索时长和 `add_multiplier=10`。冒烟计划可以缩短参数，但：

- `rounds < 2` 或实际完成轮次 `< 2` 会写入“单轮数据：<10% 的差异不构成结论”告警；
- 非默认 `levels`、非默认 `search_duration_s` / `add_multiplier` 会写入“不得与正式数据直接对比”告警；
- 其他非默认负载参数虽不一定触发上述专门告警，但会改变 measurement fingerprint，导致对比时被判定为不可直接比较。

### 4.2 快速执行 selftest

以下流程使用示例计划的默认端口（网关 8100、selftest 8200）。先按 3.1 启动网关，再启动 selftest：

```bash
export PERF_SUT_TOKEN="$(cat work/perf/sut.token)"
PYTHONPATH=/path/to/mem_test_kit \
  /path/to/kit-env/bin/python -m mem_eval_workbench.cli.perf_cli sut serve \
  --kind selftest --host 127.0.0.1 --port 8200 \
  --token-env PERF_SUT_TOKEN --backlog 256 \
  > work/perf/logs/selftest.log 2>&1 &
echo $! > work/perf/pids/selftest.pid
curl -fsS http://127.0.0.1:8200/healthz

# 在可导入本仓库的终端执行（同时保留 PERF_SUT_TOKEN）
mem-perf run \
  --config configs/perf/plan.selftest.example.yml \
  --perf-root work/perf \
  --isolation-config configs/perf/isolation.example.yml
```

成功后输出运行目录、报告路径与 `PROBLEMS: none`，随后校验与重新渲染：

```bash
mem-perf verify \
  --run-dir work/perf/runs/perf-selftest-example \
  --perf-root work/perf
mem-perf report \
  --run-dir work/perf/runs/perf-selftest-example \
  --perf-root work/perf
```

### 4.3 快速执行 jiuwen

按 3.3 准备内核配置并启动 jiuwen（端口 8201），确认 `gateway` 与 SUT 都健康后执行：

```bash
export PERF_SUT_TOKEN="$(cat work/perf/sut.token)"
mem-perf run \
  --config configs/perf/plan.jiuwen.example.yml \
  --perf-root work/perf \
  --isolation-config configs/perf/isolation.example.yml
```

jiuwen 示例计划同样使用 `PERF_SUT_TOKEN`；示例计划使用小的内联语料和 5 秒/2 档冒烟参数，仅用于验证链路。正式 7 档计划需复制示例并修改：

- `run_id`、`label`；
- `load.levels` 为 7 档、`search_duration_s: 60.0`、`add_multiplier: 10`（或直接使用默认值）；
- `sut.timeout_s` 建议为 `900.0`（见 3.3）。

### 4.4 校验、天花板探测与跨系统对比

```bash
# 验证单个 run：默认要求 report.md 存在
mem-perf verify \
  --run-dir work/perf/runs/perf-selftest-example \
  --perf-root work/perf

# 可选：测量共享 embedding 网关自身天花板
mem-perf gateway probe \
  --url http://127.0.0.1:8100 \
  --levels 1,4,8,16,32,64,128 \
  --seconds 10 \
  --model bge-m3 \
  --out work/perf/ceiling.json

# 对比两个或多个 run（第一个作为基线，逐项与后续 run 比较）
mem-perf compare \
  --run-dir work/perf/runs/perf-selftest-example \
            work/perf/runs/perf-jiuwen-example \
  --out work/perf/comparison.md \
  --ceiling work/perf/ceiling.json
```

`compare` 只读取每个 run 目录下的 `summary.json`（以及显式传入的 ceiling JSON），不重新计算 raw artifacts；建议先对每个 run 执行 `verify`，再生成对比报告。

### 4.5 查看只读 API

工作台配置 `WorkbenchConfig.perf_root`，CLI 对应 `--perf-root`：

```bash
mem-workbench serve \
  --host 127.0.0.1 --port 8744 \
  --sut /path/to/agent-memory \
  --perf-root work/perf
```

只读接口：

- `GET /api/perf/runs?system=&status=&limit=`
- `GET /api/perf/runs/{run_id}`
- `GET /api/perf/runs/{run_id}/report`

接口不触发执行、不修改数据库；路径解析经过 `safe_resolve_*` 校验。

### 4.6 收尾

停止本次启动的 gateway、selftest、jiuwen 进程，并确认端口释放：

```bash
kill "$(cat work/perf/pids/gateway.pid)" 2>/dev/null || true
kill "$(cat work/perf/pids/selftest.pid)" 2>/dev/null || true
kill "$(cat work/perf/pids/jiuwen.pid)" 2>/dev/null || true
# 用实际端口或进程名确认已关闭
```

不要停止共享的 Milvus / Elasticsearch / Redis 容器；只清理由本次 perf scope 拥有的三个 store，并保留测量产物用于审计与复现。

## 5. 对比评测方式与口径

### 5.1 一次 run 的测量流程

每轮执行顺序（由 `mem_eval/engine/perf/runner.py` 固定）：

1. 清理 `corpus`、`add`、`warmup` 三个 store，并记录每次 reset 的 `count_before`/`count_after`。
2. 单线程向 `corpus` 写入全部语料 turns，再顺序执行全部 QA 检索，得到顺序写入/检索基线。
3. 可见性探针：向 `warmup` 写入一个 turn，轮询检索直到返回非空或超时，记录 `visible_after_ms`、`hit`、`content_match`；探针不计入梯度延迟。
4. 预热后按并发档交错执行：先检索梯度（固定时长、闭环并发），再清空 `add` store 并执行 `level × add_multiplier` 次写入。
5. 每档记录 RSS、失败率、stragglers、invalid 状态；满足安全阀时写入 `ladder_stop` 并停止更高档位。
6. 收尾清理三个 store，将 summary、CSV、环境快照、raw JSONL 落盘，并运行 `verify`。

### 5.2 关键指标口径

| 指标 | 计算方式 |
| --- | --- |
| `requests` / `ok` / `failed` | 一个档位内全部请求数、成功数、失败数；`requests = ok + failed` |
| `throughput` | `ok / wall_s`，其中 `wall_s` 为该档位从启动到所有 worker join/超时的墙钟时间；写入为 TPS，检索为 QPS |
| 延迟分布 | 只统计 `status=ok` 的请求；包含 `n`、`mean`、`min`、`p50`、`p90`、`p95`、`p99`、`p999`、`max`、`stdev`；`p999` 仅在 `n >= 1000` 时给出，否则为 null |
| `failed_timeout` | 成功的请求中延迟超过 `sla_ms` 的数量（注意：不是 HTTP 超时失败数；HTTP 失败计入 `failed`） |
| `failure_ratio` | `(failed + failed_timeout) / requests`，用于连续失败安全阀 |
| `stragglers` | worker join 超时后仍存活的线程数；检索 join 超时为 `join_grace_s + sla_ms/1000`，写入为 `join_grace_s + add_multiplier * sla_ms/1000` |
| `empty_rate` | 检索成功样本中 `items == 0` 的比例；无成功检索样本时为 1.0；写入恒为 0 |
| `invalid` | 档位作废条件：`stragglers > 0`、检索 `empty_rate > 0` 或 `ok == 0`；作废档不参与拐点计算，但会出现在报告中并标记“作废” |
| `bimodal` | 仅对单线程顺序写入样本计算：样本数 `>= 20` 且 `p90 > 2.5 × p50` 时为 true；报告建议此时主口径使用 mean，不单独引用 p50 |
| 写入双峰展示 | 来自 `summary.write.bimodal`；不表示每个并发档位单独计算了双峰 |

安全阀（`evaluate_valve`）在每档结束后检查，任一条件满足则停止：

- 当前 runner 进程 RSS（`/proc/self/status` 的 `VmRSS`）超过 `rss_limit_mb`；
- 检索或写入档位 `stragglers > 0`；
- 检索或写入连续两档 `failure_ratio > valve_fail_ratio`。

**RSS 口径提醒**：`current_rss_mb()` 读取的是执行 `mem-perf run` 的 runner 进程自身 RSS，不是独立 SUT 服务进程的 RSS。RSS 安全阀主要防止 runner 侧资源失控；SUT 服务内存需要由部署侧另行监控。`environment.json` 记录的 `mem_total_mb` 是主机总内存。

拐点三值只使用有效档位：

- **饱和点**：从第二个有效档开始，首个相邻有效档吞吐增益 `(current - previous) / previous < 5%` 的档位（包含吞吐下降）；前一个档位吞吐为 0 时不触发。
- **峰值档**：有效档中 `throughput` 最大的档位；并列时取排序后的第一个。
- **断崖点**：峰值档之后的第一个有效档，若 `failed + failed_timeout > 0` 或吞吐 `< 80% × 峰值吞吐`，记为断崖点；断崖后不再外推。

告警口径：

- `rounds < 2` 或实际完成轮次 `< 2`：summary 写入“单轮数据：<10% 的差异不构成结论”，verify 也会提示；
- `levels` 不等于标准 7 档：summary/verify 写入“非默认 levels，不得与正式阶梯数据直接对比”；
- `search_duration_s != 60.0` 或 `add_multiplier != 10`：写入“非默认测量参数，不得与正式数据直接对比”；
- `embedding_model="none"` 或 `llm_mode="stub"` 会在 preflight 产生额外提示；
- 其他负载字段（例如 `sla_ms`、`join_grace_s`、`rss_limit_mb`、`valve_fail_ratio`、`warmup_turns`、`top_k`、`visibility_timeout_s`、`rounds`）非默认会改变 measurement fingerprint，使跨系统对比判定为不可直接比较；不要把它们当作可无记录调整的“实现细节”。

### 5.3 身份指纹

每次 run 记录三类指纹：

| 指纹 | 包含内容 | 用途 |
| --- | --- | --- |
| `method_fingerprint` | `plan.system`、`plan.sut.kind`、`PerfComparability` 全部声明字段 | 追溯方法与可比性声明 |
| `deployment_fingerprint` | 网关 profile 指纹 + 主机 `platform`/`machine`/`cpu_count`/`mem_total_mb` | 追溯部署环境类别 |
| `measurement_fingerprint` | 协议版本、corpus `dataset_sha256`/`selection_sha256`、完整 `load`、网关 profile 指纹（不含 `base_url`） | 判断语料、负载和网关配置是否一致 |

网关 profile 的指纹包含 `model`、`dimensions`、`digest`、`workers`、`batch_max`、`batch_window_s`、`max_length`、`backlog`、`chat_stub`、`cache_disabled`、`retry_disabled`，不包含 `base_url`。SUT 的 `base_url`、token 和超时不属于上述测量指纹；`sut.timeout_s` 只影响请求超时行为，记录在 `plan.json` 中。

### 5.4 对比判定规则

`mem-perf compare` 将第一个 `--run-dir` 作为基线，依次与后续 run 比较。对比报告先输出可比性矩阵和并排表，再按 hard/soft 字段判定：

**hard 字段（任一不同 → “不可直接比较”）**：

- `comparability.embedding_model`
- `comparability.embedding_dimensions`
- `comparability.embedding_digest`
- `comparability.llm_mode`
- `comparability.embedding_via_gateway`
- `comparability.cache_disabled`
- `comparability.retry_disabled`
- `comparability.write_contains_embedding`
- `measurement_fingerprint`
- `corpus.selection_sha256`
- 完整 `load` 负载参数
- `gateway` 的 `model`、`dimensions`、`digest`、`workers`、`batch_max`、`batch_window_s`、`max_length`、`backlog`、`chat_stub`、`cache_disabled`、`retry_disabled`

**soft 字段（不阻断并排，但必须逐项披露）**：

- `comparability.version`
- `comparability.backend`
- `comparability.rerank_enabled`
- `comparability.process_model`
- `comparability.async_index`
- `comparability.retrieval_api`
- `comparability.write_api`
- `comparability.reset_semantics`

判定文本：

- 存在 hard 差异：`不可直接比较`，并同时列出 hard 与 soft 差异；
- 无 hard 差异但有 soft 差异：`可直接并排，但存在可比性差异`；
- 全部一致：`测量指纹与可比性字段一致，可直接并排；仍须结合单轮/样本量纪律解读`。

对比报告不会自动给出“哪个系统更快/更省”的单一结论，也不会修正差异；使用者必须结合 hard/soft 判定、安全阀、invalid 档、单轮/样本量告警与共享网关天花板自行解读。`comparability.thread_model` 与 `comparability.notes` 会保存在 summary 的 comparability 中，但当前对比报告的 hard/soft 判定和矩阵不单独列出它们。

`compare` 报告固定包含：可比性矩阵、检索/写入并排表、拐点与长梯度、可比性判定、可选共享 embedding 天花板、明确未做项。它明确不做：多 Scope/多租户对照、召回质量专项（Recall@10）、子阶段耗时拆解、参数敏感度/交互效应。

`gateway probe` 生成的 `ceiling.json` 包含每档 `qps`、`latency`、`p50`、`p95`、`stragglers` 与峰值 `peak_qps`/`peak_level`。`compare --ceiling` 只读取并展示峰值，不校验该 ceiling 是否来自同一个网关 profile 或相同 levels/seconds；应自行确保使用同一网关、同一模型/配置的 probe 结果。接近共享网关上限的系统不能被解读为自身容量上限。

### 5.5 verify 检查什么

`mem-perf verify` 默认要求 `report.md` 存在，并检查：

- `plan.json`、`environment.json`、`summary.json`、`summary.csv` 存在且可解析；
- run 身份、measurement fingerprint、可比性声明与 plan 一致；
- 网关健康检查与 plan gateway 的 model/dim/digest 一致，缓存/重试必须声明为禁用；
- `llm_mode=disabled` 时网关 `chat_calls` 起止增量必须为 0；`embedding_via_gateway=true` 时网关 `embed_calls` 增量必须大于 0；
- 每个声明的档位都有 raw artifact，raw JSONL 的重新计算结果与 summary 的 `requests`、`ok`、`failed`、`failed_timeout`、`sample_count`、`p50`/`p95`/`p99`、throughput 一致；
- 顺序写入/检索的 phase artifact 行数匹配语料 turns/QA 数；
- 收尾清理三个 store 的 `count_after` 为 0，且 `cleanup.errors` 为空；
- verify 会提示单轮/非默认 levels/非默认测量参数告警，其中单轮告警必须存在于 summary.warnings；报告不含占位符，存在 invalid 档时报告必须包含“作废”；
- `summary.csv` 表头为 `system,stage,level,metric,value` 且不是空表。

任一检查失败都会给出 `PROBLEMS:` 列表；不要通过手工删除 raw artifact、修改 summary 或删断言绕过 verify。

## 6. 扩展新的待评测项目

### 6.1 必须实现的服务契约

新项目需要一个能被 `HttpPerfSUT` 调用的 HTTP 服务，协议固定为 `mem-eval-perf-sut-v1`。所有 `POST` 请求的 JSON 都必须带 `"protocol": "mem-eval-perf-sut-v1"`；若启用 token，还必须带 `Authorization: Bearer <token>`。成功响应格式为：

```json
{"protocol": "mem-eval-perf-sut-v1", "result": {}}
```

错误响应格式为：

```json
{"protocol": "mem-eval-perf-sut-v1", "status": 422, "error": "invalid request"}
```

端点：

| 方法与路径 | 请求（除 protocol 外） | `result` | 要求 |
| --- | --- | --- | --- |
| `GET /healthz` | 无 | `{"ok": true, "protocol": "mem-eval-perf-sut-v1"}`（直接返回，不包 result） | 服务存活 |
| `POST /v1/identity` | 无 | `PerfSUT.describe()` 返回的对象，含 `protocol` 与 `comparability` | 协议必须匹配；comparability 字段完整且真实 |
| `POST /v1/reset` | `{"store": "corpus|add|warmup"}` | `{"count_before": int, "count_after": int}` | 完成后 `count_after` 必须为 0；只能清理该 store/scope |
| `POST /v1/memories/add` | `{"store": "...", "turn": {...}}` | `{"added": true}` | turn 至少含 `dia_id`、`session`、`speaker`、`text`；并发安全 |
| `POST /v1/memories/search` | `{"store": "...", "question": "...", "top_k": int}` | `{"items": [string, ...]}` | 返回字符串列表；并发安全；`top_k` 为正整数 |
| `POST /v1/count` | `{"store": "..."}` | `{"count": int}` | 返回当前条数 |

服务应实现 `PerfSUT` 语义：`describe()` 返回 `protocol` 与 `comparability`；`reset(store)` 清空并返回前后计数；`add(store, turn)` 写入；`search(store, question, top_k)` 返回字符串；`count(store)` 返回条数。`mem_eval/sut/perf_http_service.py` 提供了参考 HTTP 外壳和 `ThreadingHTTPServer`；`perf_selftest.py` 是内存参考实现，`perf_jiuwen.py` 是外部 SDK 参考实现。

服务必须正确处理并发请求，不能引入隐藏缓存、自动重试或会改变请求顺序的调度；否则对比数字不代表真实 SUT 行为。测试/部署时建议先绑定回环地址，并通过防火墙或隔离网络限制访问。

### 6.2 comparability 声明

`/v1/identity` 返回的 `comparability` 必须包含并真实反映以下字段：

- 必填文本：`version`、`backend`、`embedding_model`、`embedding_digest`、`retrieval_api`、`write_api`、`reset_semantics`
- 必填数值：`embedding_dimensions`（正整数）
- 必填布尔/枚举：`llm_mode`（`disabled` 或 `stub`）、`rerank_enabled`、`async_index`、`write_contains_embedding`、`cache_disabled`（必须 true）、`retry_disabled`（必须 true）、`process_model`（`in-process` 或 `http`）；`embedding_via_gateway` 可选（默认 true，本地 embedding 时应显式设为 false）
- 可选文本：`thread_model`、`notes`

`embedding_model="none"` 仅适用于不调用 embedding 的参考系统；其他系统声明的 model/dimensions/digest 必须与 plan 的 `gateway` profile 一致，否则 preflight 拒绝运行。如果 SUT 实际通过共享网关执行 embedding，必须声明 `embedding_via_gateway=true`，并且 `verify` 会检查网关 embedding 调用增量；如果 SUT 在本地执行 embedding，应声明 `false`。声明与实际配置不一致会导致对比结论失真。

### 6.3 新项目接入步骤

1. 实现一个线程安全的 SUT 服务，按 6.1 提供端点与错误响应。
2. 确认 `comparability` 中的模型、维度、digest、LLM 模式、rerank、缓存/重试禁用、写入是否含 embedding、清库语义与实际部署一致。
3. 准备 plan：把 `sut.kind` 设为项目标签，`sut.base_url` 指向新服务，`sut.token_env` 指向 token 环境变量，`sut.timeout_s` 考虑清理耗时；`system` 用于报告中显示。
4. 先使用小语料、短时长、少量档位的冒烟计划运行 `mem-perf run` 和 `mem-perf verify`，确认协议与清理通过。
5. 再执行与基线系统相同 corpus/load/gateway profile 的正式计划，并使用 `mem-perf compare` 生成对比报告；若 hard 字段不同，应修改部署/声明或明确按“不可直接比较”解读。

如果希望在仓库内提供 `mem-perf sut serve --kind <project>`，需要在 `mem_eval/sut/` 新增 `PerfSUT` 适配器并在 `perf_cli` 中接入；当前内置 choices 只有 `selftest` 和 `jiuwen`。外部项目也可以独立启动服务，无需修改 `mem-perf`。

## 7. 常见问题与排查

| 现象 | 可能原因与处理 |
| --- | --- |
| `gateway ... differs: health=... profile=...` | 网关启动参数与 plan `gateway` 字段不一致；按 3.1 表格逐项核对 `model/dim/digest/workers/batch_max/batch_window_s/max_length/backlog` |
| `gateway is not healthy` | 网关未启动、模型加载失败或端口不可达；查看网关日志与 `/health` |
| `docker snapshot unavailable` 或 `container not allowed by isolation config` | `isolation.yml` 开启了容器检查，但 Docker 不可用或存在不在白名单的容器；在专用机器上关闭 isolation，或清理/白名单化容器并确保 `docker ps` 可用 |
| `isolation stop command failed` | `stop_commands` 命令返回非零或超时；检查 argv 与执行权限，避免误停共享容器 |
| `perf run already exists` | 相同 `run_id` 的数据库记录或 run 目录已存在；使用新的 `run_id` 或新 perf root，不要覆盖已有证据 |
| `cleanup error: add: ... ReadTimeout` / `cleanup left data` | 收尾 reset 超过 `sut.timeout_s`；参考 `jiuwen` 7 档 1280 条写入清理将 `sut.timeout_s` 设为 `900.0`，并确认 SUT 端删除已完成 |
| HTTP 401 | 服务端与 runner 使用的 `PERF_SUT_TOKEN` 不一致、未导出，或 plan 的 `token_env` 指向错误变量名 |
| `invalid` 档位出现 `empty_rate>0` | 检索返回空；检查写入可见性、store 是否正确清库、top-k 与 embedding/索引状态；invalid 档不会参与拐点 |
| `embedding_via_gateway=true` 但 verify 报没有 embedding 调用 | SUT 实际仍使用本地 embedding，或内核配置未路由到共享网关；改为 `false` 或修正内核配置 |
| jiuwen 报未知顶层段 `profile` | `--jiuwen-config` 传入了完整部署 YAML；按 3.3.1 抽取 `memory_api` 两层配置 |
| 单轮/非默认参数告警 | 冒烟或单轮计划的预期告警；不要把这类 run 与正式 7 档/60 秒数据直接对比，也不要删除告警 |
| `verify` 报 raw artifact 或 summary 不一致 | 不要手工改 summary/raw；重新运行 `mem-perf run` 或按 verify 提示修复部署后重跑 |

## 8. 当前限制

- 内置 perf 参考适配器只有 `selftest` 与 `jiuwen`；其他项目需按第 6 节自行实现 `mem-eval-perf-sut-v1` 服务或新增适配器。仓库质量评测侧的 `resurface` / `mnemotree` / `starwing` 配置不是 perf 适配器。
- 正式复测应使用默认 7 档、60 秒检索、`add_multiplier=10`，并与基线使用相同的语料、网关 profile 和负载参数；单轮结果带有“<10% 差异不构成结论”告警，不能替代多轮统计显著性或质量评测。
- RSS 安全阀读取的是 runner 进程 RSS，不覆盖独立 SUT 进程；共享网关 `ceiling.json` 只是参考上限，`compare` 不自动校验其与 run 的网关/档位/时长一致。
- 不包含多 Scope/多租户对照、Recall@10 召回质量专测、子阶段耗时拆解、参数敏感度/交互效应、前端 perf 页面或定时 perf 计划。
- `jiuwen` 参考适配器依赖 agent-memory SDK 与两层内核配置；不同 SDK 版本可能需要同步适配。共享基础设施的生命周期与清理范围仍由部署侧负责，perf runner 只清理自己 scope 下三个 store。
