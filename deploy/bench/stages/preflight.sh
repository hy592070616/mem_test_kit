#!/usr/bin/env bash
# deploy/bench/stages/preflight.sh - 阶段: preflight (只读)
# 被 deploy/bench/bootstrap.sh source; 不单独执行。

stage_preflight() {
  echo "==== preflight: 主机体检(只读) ===="
  echo "-- 主机 --"
  if [ -r /etc/os-release ]; then
    # shellcheck disable=SC1091
    . /etc/os-release
    if [ "${ID:-}" = "ubuntu" ] && [ "${VERSION_ID:-}" = "24.04" ]; then
      ok "OS: ${PRETTY_NAME:-unknown} (期望 Ubuntu 24.04)"
    else
      pf_fail "OS: ${PRETTY_NAME:-unknown} (部署配方按 Ubuntu 24.04 验证, 其他版本未验证)"
    fi
  else
    pf_fail "OS: /etc/os-release 不可读"
  fi
  ok "内核: $(uname -r) / 架构: $(uname -m) / CPU: $(nproc) 核"
  ok "内存: $(free -h | awk '/^Mem:/{print $2}')"

  echo "-- Docker / compose / Python --"
  if command -v docker >/dev/null 2>&1; then
    local dv
    dv=$(docker info --format '{{.ServerVersion}}' 2>/dev/null || echo unknown)
    case "$dv" in
      29.*) ok "Docker server: $dv (期望 29.x)";;
      unknown) pf_fail "Docker: 守护进程不可达 (systemctl status docker)";;
      *) pf_fail "Docker server: $dv (部署配方按 29.x 验证)";;
    esac
    local cv
    cv=$(docker compose version --short 2>/dev/null || echo unknown)
    if [ "$cv" != "unknown" ] && ver_ge "$cv" "2.40"; then
      ok "compose: $cv (期望 >= 2.40)"
    else
      pf_fail "compose: $cv (期望 >= 2.40; apt-get install -y docker-compose-v2)"
    fi
  else
    pf_fail "Docker 未安装 (apt-get install -y docker.io docker-compose-v2)"
  fi
  local pv
  pv=$(python3 -V 2>/dev/null | awk '{print $2}')
  if [ -n "$pv" ] && ver_ge "$pv" "3.11"; then
    ok "python3: $pv (配方按 3.12 验证, 要求 >= 3.11)"
  else
    pf_fail "python3: ${pv:-缺失} (要求 >= 3.11)"
  fi

  echo "-- 系统调优 --"
  local mmc
  mmc=$(cat /proc/sys/vm/max_map_count)
  if [ "$mmc" -ge 262144 ]; then
    ok "vm.max_map_count: $mmc (期望 >= 262144)"
  else
    pf_fail "vm.max_map_count: $mmc (期望 >= 262144; sysctl -w vm.max_map_count=262144 并写入 /etc/sysctl.d/90-agent-memory-perf.conf)"
  fi
  ok "vm.swappiness: $(cat /proc/sys/vm/swappiness) (期望 1) / fs.file-max: $(cat /proc/sys/fs/file-max) (期望 2097152) / net.core.somaxconn: $(cat /proc/sys/net/core/somaxconn) (期望 4096)"
  local nl
  nl=$(ulimit -n)
  if [ "$nl" -ge 131072 ]; then
    ok "nofile (ulimit -n): $nl (期望 >= 131072)"
  else
    pf_fail "nofile: $nl (期望 >= 131072; 写 /etc/security/limits.d/90-agent-memory-perf.conf: '* soft/hard nofile 131072' 后重新登录)"
  fi

  echo "-- 磁盘(只报告, 本脚本绝不自动清理) --"
  local avail_kb
  avail_kb=$(df --output=avail -k / | tail -n1 | tr -d ' ')
  local avail_gb=$((avail_kb / 1048576))
  if [ "$avail_gb" -ge 15 ]; then
    ok "根盘可用: ${avail_gb} GiB (全新部署约需 18-19 GiB)"
  elif [ "$avail_gb" -ge 10 ]; then
    note "根盘可用: ${avail_gb} GiB (够增量部署; 全新完整部署约需 18-19 GiB)"
  else
    note "根盘可用: ${avail_gb} GiB, 低于 memos 栈 10 GiB 硬限 -- stacks 阶段会失败。清理建议(仅建议, 不自动执行): docker system df 查看可回收空间; docker system prune -a --volumes / docker volume prune / apt-get clean / 清理旧 pip 缓存 ~/.cache/pip"
  fi
  ok "docker 空间占用: $(docker system df 2>/dev/null | tail -n +2 | awk '{print $1": "$4" ("$5" 可回收)"}' | tr '\n' '; ' || true)"

  echo "-- 网络可达性 --"
  local code
  code=$(probe_url "https://huggingface.co")
  if [ "$code" != "000" ]; then
    ok "huggingface.co: HTTP $code (官方源可达)"
  else
    note "huggingface.co 不可达(超时) -- 下载 HF 资源必须用镜像: HF_ENDPOINT=https://hf-mirror.com 或 ModelScope www.modelscope.cn"
  fi
  code=$(probe_url "https://registry-1.docker.io/v2/")
  if [ "$code" != "000" ]; then
    ok "registry-1.docker.io: HTTP $code (官方 registry 可达)"
  else
    note "registry-1.docker.io 不可达(超时) -- 拉取 Docker Hub 镜像必须配 registry-mirrors: docker.m.daocloud.io / docker.1ms.run (/etc/docker/daemon.json), 或改用镜像域名前缀"
  fi
  local mirror url
  for mirror in "https://pypi.tuna.tsinghua.edu.cn/simple/" "https://mirrors.aliyun.com/pypi/simple/" "https://www.modelscope.cn" "https://gitcode.com" "https://hf-mirror.com" "https://docker.m.daocloud.io/v2/"; do
    code=$(probe_url "$mirror")
    if [ "$code" != "000" ]; then
      ok "镜像源 $mirror: HTTP $code (可达)"
    else
      pf_fail "镜像源 $mirror 不可达 -- pip/模型/代码下载将失败, 请检查网络或代理"
    fi
  done

  echo "-- 关键路径 --"
  req_dir "agent-memory 源码树" "$AM_ROOT" "runtimes 阶段 AM venv 依赖; git clone --depth 1 --branch mem2.0 https://gitcode.com/openJiuwen/agent-memory.git"
  req_dir "AM compose 栈定义" "$AM_ROOT/evaluation/environment" "stacks 阶段只读引用 docker-compose.yml"
  req_dir "网关目录" "$BENCH_ROOT/gateway" "8100 embedding/chat 网关"
  req_dir "mem0 运行时" "$BENCH_ROOT/mem0" "venv + 适配脚本"
  req_dir "hy_memory 运行时" "$BENCH_ROOT/hy_memory" "venv + 适配脚本"
  req_dir "MemOS 运行时" "$BENCH_ROOT/memos" "buildctx 源码树 + compose"
  req_dir "MemOS buildctx" "$BENCH_ROOT/memos/buildctx" "docker build bench-memos-api:2.0.36 需要 MemOS v2.0.36 源码"
  req_dir "模型根目录" "$MODELS_DIR" "bge-m3 存放处"
  req_dir "kit 虚拟环境" "$KIT_VENV" "kit 阶段安装目标"
  if [ -f "$CONSTRAINTS" ]; then ok "pip 约束: $CONSTRAINTS ($(grep -v '^#' "$CONSTRAINTS" | grep -v '^$' | tr '\n' ' '))"; else pf_fail "pip 约束缺失: $CONSTRAINTS"; fi
  if [ -f "$MODEL_BIN" ]; then ok "模型 bge-m3: $MODELS_DIR/bge-m3 (已存在, models 阶段将跳过)"; else note "模型 bge-m3 缺失: $MODELS_DIR/bge-m3 -- models 阶段会用 ModelScope 下载"; fi
  if [ -f "$CORPUS_PATH" ]; then ok "语料 locomo10.json: $CORPUS_PATH (verify 阶段校验 sha256)"; else note "语料缺失: $CORPUS_PATH -- 向内部负责人索取 tar 包(locomo10.json, sha256 79FA87E9...98FF4)"; fi
  for f in "$BENCH_COMPOSE_DIR/mem0.yml" "$BENCH_COMPOSE_DIR/memos.yml"; do
    if [ -f "$f" ]; then ok "bench compose: $f"; else note "bench compose 缺失: $f (由并行任务提供; stacks 阶段需要)"; fi
  done

  echo "---- preflight 汇总: FAIL=$PREFLIGHT_FAILS ----"
  [ "$PREFLIGHT_FAILS" -eq 0 ]
}
