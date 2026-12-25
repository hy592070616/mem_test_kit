#!/usr/bin/env bash
# deploy/bench/lib/config.sh - 可覆盖配置 + 固定依赖事实(manifest, 与 README.md 一致)
# 被 deploy/bench/bootstrap.sh source; 不单独执行。

# ---- 可覆盖配置(故障注入 QA 用: 例如 AM_ROOT=/nonexistent bash bootstrap.sh --stage preflight) ----
AM_ROOT="${AM_ROOT:-/opt/agent-memory}"            # Agent Memory 源码树 + .venv
BENCH_ROOT="${BENCH_ROOT:-/opt/bench}"             # 网关 / 四对象运行时
RUN_ROOT="${RUN_ROOT:-/opt/mem-eval-workbench/bench-runs}" # run 产物根(仓库外, 与计划一致)
BENCH_MEMOS_DATA_DIR="${BENCH_MEMOS_DATA_DIR:-$RUN_ROOT/_bootstrap/memos-data}" # memos compose 必填数据目录
MODELS_DIR="${MODELS_DIR:-/opt/models}"            # bge-m3 模型目录
KIT_VENV="${KIT_VENV:-/opt/mem_test_kit_venv}"    # kit 虚拟环境
CONSTRAINTS="${CONSTRAINTS:-/opt/constraints.txt}" # pip 约束(torch==2.8.0+cpu)
ES_URL="${ES_URL:-http://127.0.0.1:9200}"          # 外部 5 容器栈中的 ES
GATEWAY_URL="${GATEWAY_URL:-http://127.0.0.1:8100}"
PIP_INDEX="${PIP_INDEX:-https://pypi.tuna.tsinghua.edu.cn/simple}"
PIP_INDEX_AM="${PIP_INDEX_AM:-https://mirrors.aliyun.com/pypi/simple/}"
MS_VENV="${MS_VENV:-/opt/venv-modelscope}"         # ModelScope 下载用 venv

# ---- 固定依赖事实(manifest, 与 README.md 一致) ----
CORPUS_PATH="$AM_ROOT/evaluation/datasets/locomo/locomo10.json"
CORPUS_SHA256="79fa87e90f04081343b8c8debecb80a9a6842b76a7aa537dc9fdf651ea698ff4"
MODEL_BIN="$MODELS_DIR/bge-m3/pytorch_model.bin"
MODEL_SHA256="b5e0ce3470abf5ef3831aa1bd5553b486803e83251590ab7ff35a117cf6aad38" # 实测 @2026-12-24
MEMOS_IMAGE="bench-memos-api:2.0.36"
BENCH_COMPOSE_DIR="$KIT_ROOT/deploy/bench/compose"
ES_PROD_TEMPLATE="perf_no_replica"      # 生产模板: 仅缺失时创建, 绝不覆盖
ES_BENCH_TEMPLATE="bench_perf_no_replica" # bench 专用: 必须创建(run 期间存在, run 后删除)
ES_PROD_BODY='{"index_patterns":["agent_memory*"],"settings":{"number_of_replicas":0,"refresh_interval":"1s"}}'
ES_BENCH_BODY='{"index_patterns":["bench_agent_memory*","bench_memory_entities"],"settings":{"number_of_replicas":0,"refresh_interval":"1s"}}'
IMAGES=(
  "redis:7-alpine"
  "docker.elastic.co/elasticsearch/elasticsearch:8.13.4"
  "quay.io/coreos/etcd:v3.5.5"
  "minio/minio:RELEASE.2023-03-20T20-16-18Z"
  "milvusdb/milvus:v2.4.13"
  "qdrant/qdrant:v1.12.4"
  "neo4j:5.26-community"
  "python:3.11-slim"
  "$MEMOS_IMAGE"
)
