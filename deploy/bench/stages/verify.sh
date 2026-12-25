#!/usr/bin/env bash
# deploy/bench/stages/verify.sh - 阶段: verify (只读)
# 被 deploy/bench/bootstrap.sh source; 不单独执行。

stage_verify() {
  echo "==== verify: 依赖与栈验收(只读) ===="

  echo "-- 四个 venv 关键 import --"
  check_import "AM venv"    "$AM_ROOT/.venv/bin/python"          "jiuwen_memory"
  check_import "AM venv"    "$AM_ROOT/.venv/bin/python"          "torch"
  check_import "AM venv"    "$AM_ROOT/.venv/bin/python"          "elasticsearch"
  check_import "AM venv"    "$AM_ROOT/.venv/bin/python"          "FlagEmbedding"
  check_import "mem0 venv"  "$BENCH_ROOT/mem0/venv/bin/python"   "mem0"
  check_import "mem0 venv"  "$BENCH_ROOT/mem0/venv/bin/python"   "qdrant_client"
  check_import "hy venv"    "$BENCH_ROOT/hy_memory/venv/bin/python" "hy_memory"
  check_import "memos venv" "$BENCH_ROOT/memos/venv/bin/python"  "requests"

  echo "-- docker 镜像 (9 个) --"
  local img
  for img in "${IMAGES[@]}"; do
    if docker image inspect "$img" >/dev/null 2>&1; then
      ok "镜像: $img"
    else
      v_fail "镜像缺失: $img (拉取需 registry-mirrors 或镜像域名, 见 README)"
    fi
  done

  echo "-- 三套栈状态 --"
  local c
  for c in redis elasticsearch etcd minio milvus; do
    check_container "AM 栈" "agent-memory-evaluation-$c-1"
  done
  check_container "mem0 栈" "memkit-bench-mem0-qdrant"
  check_container "memos 栈" "memkit-bench-memos-api"
  check_container "memos 栈" "memkit-bench-memos-neo4j"
  check_container "memos 栈" "memkit-bench-memos-qdrant"

  echo "-- 模型 / 语料 sha256 --"
  check_sha256 "bge-m3 pytorch_model.bin" "$MODEL_BIN" "$MODEL_SHA256" "缺失时 bash deploy/bench/bootstrap.sh --stage models"
  check_sha256 "语料 locomo10.json" "$CORPUS_PATH" "$CORPUS_SHA256" "缺失则向内部负责人索取 tar 包 (locomo10.json), 解压到 $AM_ROOT/evaluation/datasets/locomo/"

  echo "-- 网关 / 端口 --"
  local code
  code=$(probe_url "$GATEWAY_URL/health")
  case "$code" in
    200)  ok "网关 /health: HTTP 200 ($GATEWAY_URL)";;
    000)  note "网关未运行 ($GATEWAY_URL 无响应; 启动: $BENCH_ROOT/gateway/start.sh) -- bench run 前必须启动";;
    *)    v_fail "网关 /health: HTTP $code (异常; 检查 $BENCH_ROOT/gateway)";;
  esac
  report_port 6379   # AM redis
  report_port 9200   # AM elasticsearch
  report_port 19530  # AM milvus
  report_port 8100   # 网关
  report_port 6333   # memkit-bench-mem0 qdrant
  report_port 6335   # memkit-bench-memos qdrant
  report_port 8000   # memkit-bench-memos api
  report_port 7688   # memkit-bench-memos neo4j
  report_port 8744   # workbench

  echo "-- ES 生产模板 (bench 模板 run 期间才存在, 此处不断言) --"
  if curl -sf -m 5 "$ES_URL/_template/$ES_PROD_TEMPLATE" >/dev/null 2>&1; then
    ok "生产模板 $ES_PROD_TEMPLATE 存在"
  else
    v_fail "生产模板 $ES_PROD_TEMPLATE 不存在 (bash deploy/bench/bootstrap.sh --stage stacks)"
  fi

  echo "---- verify 汇总: FAIL=$VERIFY_FAILS (NOTE 项为环境状态提示, 不计失败) ----"
  [ "$VERIFY_FAILS" -eq 0 ]
}
