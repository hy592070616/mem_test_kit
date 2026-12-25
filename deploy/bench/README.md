# Bench 部署依赖清单与 bootstrap

`bootstrap.sh` 把 bench 全量 run 所需的主机依赖固化为六个幂等阶段，用于新机部署与本机状态核对。目标主机: Ubuntu 24.04 x86_64, 120.46.64.62 (ecs-5933)，全程不需要 GPU。

本 todo 只交付脚本与文档（GAP-8），不是验收门；一次真实全量 run 的验收见 todo 26。

## 用法

```bash
cd <kit 工作树根目录>   # 脚本按自身位置推导仓库根
bash deploy/bench/bootstrap.sh --stage preflight   # 只读体检
bash deploy/bench/bootstrap.sh --stage models      # 缺失才下载 bge-m3
bash deploy/bench/bootstrap.sh --stage runtimes    # 四个 venv/镜像，已存在即跳过
bash deploy/bench/bootstrap.sh --stage stacks      # 三套 compose + 两个 ES 模板
bash deploy/bench/bootstrap.sh --stage kit         # pip install -e ".[dev]"
bash deploy/bench/bootstrap.sh --stage verify      # 只读验收
bash deploy/bench/bootstrap.sh                     # 全部按序
```

- 每阶段幂等：已存在即跳过，可单独重跑，绝不覆盖已有 venv 或 ES 生产模板。
- 失败即停（`set -euo pipefail`），报错带可操作提示。
- preflight / verify 是只读的；models / runtimes / stacks / kit 会变更主机状态。
- 磁盘不足时只报告并给清理建议，脚本绝不自动清理。
- 关键路径支持环境变量覆盖（用于故障注入 QA）：`AM_ROOT BENCH_ROOT RUN_ROOT BENCH_MEMOS_DATA_DIR MODELS_DIR KIT_VENV CONSTRAINTS ES_URL GATEWAY_URL PIP_INDEX PIP_INDEX_AM MS_VENV`。

## 脚本结构

`bootstrap.sh` 是入口（参数解析、使用说明、阶段分发），其余 `.sh` 是被入口 `source` 的片段；目录内每个 `.sh` 文件都不超过 200 行（仓库架构门禁 `tests/architecture/test_file_size_ratchet.py` 的 `SH_LIMIT`）。

| 文件 | 职责 |
|---|---|
| `bootstrap.sh` | 入口：`--stage` 分发、`usage`、`all` 顺序执行 |
| `lib/config.sh` | 可覆盖环境变量默认值 + 固定依赖 manifest（sha256 / 镜像 / ES 模板 body） |
| `lib/common.sh` | 输出助手与通用校验（`ver_ge` / `probe_url` / `check_import` / `check_container` / `check_sha256` / `report_port` / `req_dir`） |
| `stages/preflight.sh` | 阶段 preflight：只读体检 |
| `stages/models.sh` | 阶段 models：bge-m3 缺失时下载 |
| `stages/runtimes.sh` | 阶段 runtimes：四个运行时 venv/镜像 |
| `stages/stacks.sh` | 阶段 stacks：三套 compose 栈 + 两个 ES 模板 |
| `stages/kit.sh` | 阶段 kit：`pip install -e ".[dev]"` |
| `stages/verify.sh` | 阶段 verify：只读验收 |

## 依赖清单（manifest，实测 @ 2026-12-24）

### 主机基线

| 项 | 要求 | 实测 | 验证命令 |
|---|---|---|---|
| OS | Ubuntu 24.04 | 24.04.4 LTS | `cat /etc/os-release` |
| 内核 | 6.8（报告项） | 6.8.0-136-generic | `uname -r` |
| Docker | 29.x | 29.1.3 (overlayfs) | `docker info --format '{{.ServerVersion}}'` |
| compose | >= 2.40 | 2.40.3+ds1 | `docker compose version --short` |
| Python | >= 3.11（配方按 3.12 验证） | 3.12.3 | `python3 -V` |
| vm.max_map_count | >= 262144 | 262144 | `cat /proc/sys/vm/max_map_count` |
| vm.swappiness / fs.file-max / somaxconn | 1 / 2097152 / 4096 | 全部达标 | `cat /proc/sys/vm/swappiness /proc/sys/fs/file-max /proc/sys/net/core/somaxconn` |
| nofile | >= 131072 | 131072 | `ulimit -n` |

### 磁盘预算

全新完整部署约需 18-19 GiB（模型 4.3G + 四 venv ~2.9G + docker 镜像 ~7.5G + 数据卷 ~2G + 构建缓存 ~1G + kit 树 ~0.35G）。`/dev/vda1` 40G 盘当前约 10 GiB 可用，够增量部署；`/opt/bench/memos/up.sh` 在 < 10 GiB 时硬性拒绝。清理建议（人工执行）：`docker system df` 查可回收空间（实测 4.9G 镜像 + 1.6G 卷可回收）、`docker system prune -a --volumes`、`docker volume prune`、`apt-get clean`。

### 网络与镜像源

`huggingface.co` 与 `registry-1.docker.io` 在该主机不可达（超时），必须显式使用镜像：

| 用途 | 镜像源 |
|---|---|
| PyPI | `https://pypi.tuna.tsinghua.edu.cn/simple`（默认）或 `https://mirrors.aliyun.com/pypi/simple/` |
| HuggingFace 模型 | `HF_ENDPOINT=https://hf-mirror.com` 或 ModelScope `www.modelscope.cn` |
| Docker Hub | `/etc/docker/daemon.json` registry-mirrors: `docker.m.daocloud.io` / `docker.1ms.run` |
| 代码 | `https://gitcode.com`（agent-memory mem2.0 分支） |

验证命令：`curl -sI -m 10 -o /dev/null -w '%{http_code}\n' <url>`（`docker.m.daocloud.io/v2/` 返回 401 即可达）。

### 四个运行时配方（幂等，绝不覆盖已有 venv）

| 运行时 | 位置 | 配方 |
|---|---|---|
| Agent Memory | `/opt/agent-memory/.venv` | `git clone --depth 1 --branch mem2.0 https://gitcode.com/openJiuwen/agent-memory.git`；`python3 -m venv`；`pip install -U pip setuptools wheel`；aliyun torch-2.8.0+cpu wheel（cp312 manylinux_2_28）；`pip install -c /opt/constraints.txt -e ".[deploy,embed]"`；`pip install -c /opt/constraints.txt -r evaluation/environment/requirements.txt` |
| mem0 | `/opt/bench/mem0/venv` | `venv --system-site-packages`；`pip install --no-deps mem0ai==2.2.1 qdrant-client==1.12.2`（qdrant-client 的 grpcio-tools 依赖与 mem0ai 的 protobuf<7 冲突，故 --no-deps）；再显式装 `protobuf==6.33.6 grpcio==1.85.3 'openai>=1.90.0' 'httpx>=0.28.0' 'posthog>=7.14.0' 'pydantic>=2.7.3' 'sqlalchemy>=2.0.31' numpy portalocker urllib3 typing-extensions pytz` |
| hy_memory | `/opt/bench/hy_memory/venv` | `venv --system-site-packages`；`pip install --no-cache-dir -i <tuna> "hy-memory==2.0.17"`。**严禁**安装其 159-pin `requirements.txt`（含 30+ 个 Ubuntu dist-packages 泄漏项，干净 venv 装不上） |
| MemOS | docker 镜像 `bench-memos-api:2.0.36` | `docker build -t bench-memos-api:2.0.36 /opt/bench/memos/buildctx`（需 MemOS v2.0.36 源码树，buildctx 含 Dockerfile/requirements.txt/entrypoint.sh/memos 源码） |

### Docker 镜像（9 个）

验证命令：`docker image inspect <ref>`。

```
redis:7-alpine
docker.elastic.co/elasticsearch/elasticsearch:8.13.4
quay.io/coreos/etcd:v3.5.5
minio/minio:RELEASE.2023-03-20T20-16-18Z   # Docker Hub 镜像全 403，经 swr.cn-north-4.myhuaweicloud.com/ddn-k8s/ 拉取后 tag
milvusdb/milvus:v2.4.13
qdrant/qdrant:v1.12.4
neo4j:5.26-community
python:3.11-slim                            # MemOS 构建基座
bench-memos-api:2.0.36                      # 本机构建
```

### 模型与语料

| 项 | 路径 | sha256 | 验证命令 |
|---|---|---|---|
| bge-m3 | `/opt/models/bge-m3`（入口 `pytorch_model.bin`） | `b5e0ce3470abf5ef3831aa1bd5553b486803e83251590ab7ff35a117cf6aad38`（实测 @2026-12-24） | `sha256sum /opt/models/bge-m3/pytorch_model.bin` |
| 语料 locomo10.json | `/opt/agent-memory/evaluation/datasets/locomo/locomo10.json` | `79fa87e90f04081343b8c8debecb80a9a6842b76a7aa537dc9fdf651ea698ff4` | `sha256sum /opt/agent-memory/evaluation/datasets/locomo/locomo10.json` |

- bge-m3 缺失时 `--stage models` 经 ModelScope `snapshot_download('BAAI/bge-m3')` 下载（venv `/opt/venv-modelscope`）。
- **不下载** `bge-reranker-v2-m3`（bench 单臂默认精排关闭）。
- 语料不在 git 仓库内；缺失时向内部负责人索取 tar 包并解压到上述路径。

### ES 索引模板（缺一不可）

| 模板 | index_patterns | body | 语义 |
|---|---|---|---|
| `perf_no_replica`（生产） | `agent_memory*` | `{"index_patterns":["agent_memory*"],"settings":{"number_of_replicas":0,"refresh_interval":"1s"}}` | **仅在不存在时创建，绝不覆盖**。daily 评测依赖它，bench 不得触碰 |
| `bench_perf_no_replica`（bench 专用） | `bench_agent_memory*`, `bench_memory_entities` | `{"index_patterns":["bench_agent_memory*","bench_memory_entities"],"settings":{"number_of_replicas":0,"refresh_interval":"1s"}}` | **必须创建**（AM backend 需同时设 `ES_FULLTEXT_INDEX=bench_agent_memory_fulltext` 等，见 todo 13）。仅 bench run 期间存在，run 结束由恢复步骤删除 |

验证命令：`curl -s http://127.0.0.1:9200/_template/<模板名>`。

### 三套 compose 栈

| 栈 | compose 来源 | 端口 |
|---|---|---|
| agent-memory-evaluation（5 容器） | 只读引用 `/opt/agent-memory/evaluation/environment/docker-compose.yml` | redis 6379 / ES 9200 / milvus 19530+9091 |
| memkit-bench-mem0 | 本仓 `deploy/bench/compose/mem0.yml`（project 名取自文件 `name:`） | qdrant 6333/6334 |
| memkit-bench-memos | 本仓 `deploy/bench/compose/memos.yml`（project 名取自文件 `name:`） | api 8000（host 网络）/ neo4j 7475+7688 / qdrant 6335+6336 |

- `stages/stacks.sh` 不传 `-p`，使用 compose 文件自带的 project 名 `memkit-bench-mem0` / `memkit-bench-memos`（容器名 `memkit-bench-*`，verify 阶段按此断言健康）。
- `memos.yml` 必填 `BENCH_MEMOS_DATA_DIR`（每次 run 的数据目录，绝非 `/opt/bench/memos/data`）；stacks 阶段默认取 `$RUN_ROOT/_bootstrap/memos-data`（`RUN_ROOT` 默认 `/opt/mem-eval-workbench/bench-runs`，可用环境变量覆盖）。

### 网关与端口

网关 `/opt/bench/gateway/start.sh` 绑定 `127.0.0.1:8100`，`GET /health` 应返回 200（bge-m3 嵌入 + 确定性 chat stub）。bench run 前必须启动；verify 对未运行的网关报 NOTE。

### kit 本体

`pip install -e ".[dev]"` 入 `/opt/mem_test_kit_venv`（Python 3.12.3）。幂等：`pip show mem-eval-kit` 的 `Editable project location` 已指向本树则跳过。

## 边界（脚本刻意不做）

- 不自动清理磁盘；不自动 `git push`；不改动 `/opt/bench` 与 `/opt/agent-memory` 的既有文件；不在 `/opt/bench`、`/opt/agent-memory` 之下创建 venv/数据目录（ModelScope 下载 venv 除外，见配方）。
- 绝不覆盖已有 venv（venv 存在但关键 import 失败时报错并给手动修复提示，不自动重装）。
- 绝不覆盖生产 ES 模板；不删除 bench ES 模板（那是 todo 21 恢复步骤的职责）。

## 故障注入 QA

```bash
AM_ROOT=/nonexistent bash deploy/bench/bootstrap.sh --stage preflight; echo $?   # 期望非零，FAIL 行点名缺失路径
bash deploy/bench/bootstrap.sh --stage preflight                                  # 再跑一遍确认无副作用、退出 0
```
