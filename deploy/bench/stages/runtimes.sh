#!/usr/bin/env bash
# deploy/bench/stages/runtimes.sh - 阶段: runtimes (变更主机: 四个 venv/镜像, 已存在即跳过)
# 被 deploy/bench/bootstrap.sh source; 不单独执行。

stage_runtimes() {
  echo "==== runtimes: 四个运行时(幂等, 绝不覆盖已有 venv) ===="

  echo "-- [1/4] Agent Memory venv ($AM_ROOT/.venv) --"
  if [ -x "$AM_ROOT/.venv/bin/python" ]; then
    skip "AM venv 已存在: $AM_ROOT/.venv (绝不覆盖; 如需重建请手动删除后重跑)"
  elif [ -d "$AM_ROOT" ]; then
    export PIP_INDEX_URL="$PIP_INDEX_AM"
    python3 -m venv "$AM_ROOT/.venv"
    "$AM_ROOT/.venv/bin/pip" install -U pip setuptools wheel
    "$AM_ROOT/.venv/bin/pip" install "https://mirrors.aliyun.com/pytorch-wheels/cpu/torch-2.8.0%2Bcpu-cp312-cp312-manylinux_2_28_x86_64.whl"
    "$AM_ROOT/.venv/bin/pip" install -c "$CONSTRAINTS" -e "$AM_ROOT[deploy,embed]"
    "$AM_ROOT/.venv/bin/pip" install -c "$CONSTRAINTS" -r "$AM_ROOT/evaluation/environment/requirements.txt"
    ok "AM venv 就绪"
  else
    die "AM 源码树缺失: $AM_ROOT -- git clone --depth 1 --branch mem2.0 https://gitcode.com/openJiuwen/agent-memory.git $AM_ROOT"
  fi

  echo "-- [2/4] mem0 venv ($BENCH_ROOT/mem0/venv) --"
  if [ -x "$BENCH_ROOT/mem0/venv/bin/python" ] && "$BENCH_ROOT/mem0/venv/bin/python" -c 'import mem0, qdrant_client' 2>/dev/null; then
    skip "mem0 venv 已存在且关键包可导入"
  elif [ ! -d "$BENCH_ROOT/mem0" ]; then
    die "目录缺失: $BENCH_ROOT/mem0 (含适配脚本与 venv 目标)"
  elif [ -d "$BENCH_ROOT/mem0/venv" ]; then
    die "mem0 venv 存在但 import mem0/qdrant_client 失败 -- 请检查 $BENCH_ROOT/mem0/venv (本脚本绝不覆盖已有 venv); 手动修复: 按其 requirements.txt 注释中的 --no-deps 配方补装"
  else
    python3 -m venv --system-site-packages "$BENCH_ROOT/mem0/venv"
    local P0="$BENCH_ROOT/mem0/venv/bin/pip"
    # --no-deps + 显式依赖: qdrant-client 的 grpcio-tools 与 mem0ai 的 protobuf<7 冲突, 见其 requirements.txt 注释
    "$P0" install --no-cache-dir -i "$PIP_INDEX" --no-deps 'mem0ai==2.2.1' 'qdrant-client==1.12.2'
    "$P0" install --no-cache-dir -i "$PIP_INDEX" \
      'protobuf==6.33.6' 'grpcio==1.85.3' 'openai>=1.90.0' 'httpx>=0.28.0' \
      'posthog>=7.14.0' 'pydantic>=2.7.3' 'sqlalchemy>=2.0.31' 'numpy' \
      'portalocker' 'urllib3' 'typing-extensions' 'pytz'
    ok "mem0 venv 就绪"
  fi

  echo "-- [3/4] hy_memory venv ($BENCH_ROOT/hy_memory/venv) --"
  if [ -x "$BENCH_ROOT/hy_memory/venv/bin/python" ] && "$BENCH_ROOT/hy_memory/venv/bin/python" -c 'import hy_memory' 2>/dev/null; then
    skip "hy venv 已存在且 hy_memory 可导入"
  elif [ ! -d "$BENCH_ROOT/hy_memory" ]; then
    die "目录缺失: $BENCH_ROOT/hy_memory (含适配脚本与 venv 目标)"
  elif [ -d "$BENCH_ROOT/hy_memory/venv" ]; then
    die "hy venv 存在但 import hy_memory 失败 -- 本脚本绝不覆盖已有 venv; 手动修复: pip install 'hy-memory==2.0.17' (严禁用其 159-pin requirements.txt, 详见 /opt/bench/hy_memory/deploy-notes.md)"
  else
    python3 -m venv --system-site-packages "$BENCH_ROOT/hy_memory/venv"
    "$BENCH_ROOT/hy_memory/venv/bin/pip" install --no-cache-dir -i "$PIP_INDEX" 'hy-memory==2.0.17'
    ok "hy venv 就绪"
  fi

  echo "-- [4/4] MemOS API 镜像 ($MEMOS_IMAGE) --"
  if docker image inspect "$MEMOS_IMAGE" >/dev/null 2>&1; then
    skip "镜像已存在: $MEMOS_IMAGE (compose 也会在缺失时自建)"
  elif [ ! -f "$BENCH_ROOT/memos/buildctx/Dockerfile" ]; then
    die "MemOS buildctx 缺失: $BENCH_ROOT/memos/buildctx/Dockerfile -- 需要 MemOS v2.0.36 源码树(见 deploy/bench/README.md)"
  else
    docker build -t "$MEMOS_IMAGE" "$BENCH_ROOT/memos/buildctx"
    ok "镜像构建完成: $MEMOS_IMAGE"
  fi
}
