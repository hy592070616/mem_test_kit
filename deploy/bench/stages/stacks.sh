#!/usr/bin/env bash
# deploy/bench/stages/stacks.sh - 阶段: stacks (变更主机: 三套 compose + 两个 ES 模板)
# 被 deploy/bench/bootstrap.sh source; 不单独执行。

es_template_exists() { curl -sf -m 5 "$ES_URL/_template/$1" >/dev/null 2>&1; }

stage_stacks() {
  echo "==== stacks: 三套 compose 栈 + ES 模板(幂等) ===="

  echo "-- [1/3] Agent Memory 评测栈(只读引用 AM 自带 compose) --"
  if docker ps --filter name=agent-memory-evaluation- --format '{{.Names}}' | grep -q .; then
    skip "AM 栈已在运行 ($(docker ps --filter name=agent-memory-evaluation- --format '{{.Names}}' | tr '\n' ' '))"
  else
    docker compose -f "$AM_ROOT/evaluation/environment/docker-compose.yml" up -d
    ok "AM 栈已启动 (redis/es/etcd/minio/milvus)"
  fi

  echo "-- [2/3] bench-mem0 / bench-memos 栈(引用本仓 deploy/bench/compose) --"
  local avail_kb
  avail_kb=$(df --output=avail -k / | tail -n1 | tr -d ' ')
  if [ "$avail_kb" -lt 10485760 ]; then
    die "根盘可用 $((avail_kb / 1024)) MiB < 10 GiB (memos 栈硬限; 清理磁盘后重跑, 本脚本不自动清理)"
  fi
  for s in mem0 memos; do
    [ -f "$BENCH_COMPOSE_DIR/$s.yml" ] || die "缺失: $BENCH_COMPOSE_DIR/$s.yml (由并行任务提供, 见 README.md)"
  done
  if docker ps --filter name=memkit-bench-mem0- --format '{{.Names}}' | grep -q .; then
    skip "memkit-bench-mem0 栈已在运行"
  else
    docker compose -f "$BENCH_COMPOSE_DIR/mem0.yml" up -d
    ok "memkit-bench-mem0 栈已启动 (qdrant 6333/6334)"
  fi
  if docker ps --filter name=memkit-bench-memos- --format '{{.Names}}' | grep -q .; then
    skip "memkit-bench-memos 栈已在运行"
  else
    mkdir -p "$BENCH_MEMOS_DATA_DIR"
    BENCH_MEMOS_DATA_DIR="$BENCH_MEMOS_DATA_DIR" docker compose -f "$BENCH_COMPOSE_DIR/memos.yml" up -d
    ok "memkit-bench-memos 栈已启动 (api:8000 host 网络, neo4j 7475/7688, qdrant 6335/6336)"
  fi

  echo "-- [3/3] ES 索引模板 --"
  if es_template_exists "$ES_PROD_TEMPLATE"; then
    skip "生产模板 $ES_PROD_TEMPLATE 已存在 (绝不覆盖 -- daily 评测依赖它)"
  else
    curl -sf -X PUT "$ES_URL/_template/$ES_PROD_TEMPLATE" -H 'Content-Type: application/json' -d "$ES_PROD_BODY" >/dev/null \
      || die "创建生产模板 $ES_PROD_TEMPLATE 失败 (ES: $ES_URL)"
    ok "生产模板 $ES_PROD_TEMPLATE 已创建 (仅因缺失而创建)"
  fi
  if es_template_exists "$ES_BENCH_TEMPLATE"; then
    skip "bench 模板 $ES_BENCH_TEMPLATE 已存在"
  else
    curl -sf -X PUT "$ES_URL/_template/$ES_BENCH_TEMPLATE" -H 'Content-Type: application/json' -d "$ES_BENCH_BODY" >/dev/null \
      || die "创建 bench 模板 $ES_BENCH_TEMPLATE 失败 (ES: $ES_URL)"
    ok "bench 模板 $ES_BENCH_TEMPLATE 已创建 (bench 索引 no_replica/refresh=1s 必需; run 结束由恢复步骤删除)"
  fi
}
