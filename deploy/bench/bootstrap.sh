#!/usr/bin/env bash
# deploy/bench/bootstrap.sh - bench 依赖分阶段引导脚本(幂等) 入口
#
# 阶段: preflight -> models -> runtimes -> stacks -> kit -> verify
# 每阶段幂等: 已存在即跳过; 可单独重跑 (--stage <name>); 失败即停并给出可操作提示。
# 用法: bash deploy/bench/bootstrap.sh [--stage preflight|models|runtimes|stacks|kit|verify|all]
#
# 边界(刻意不做): 不自动清理磁盘; 不自动 git push; 不改动 /opt/bench 与 /opt/agent-memory
# 的既有文件; 绝不覆盖 ES 生产模板 perf_no_replica; 绝不覆盖已存在的 venv。
#
# 关键路径可用环境变量覆盖(用于故障注入 QA), 见文末 README 与 lib/config.sh 默认值。
# 结构: lib/config.sh(配置与 manifest) + lib/common.sh(工具函数) +
#       stages/<stage>.sh(各阶段实现), 均为被本入口 source 的片段, 单个文件 <= 200 行。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KIT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

# shellcheck source=lib/config.sh
. "$SCRIPT_DIR/lib/config.sh"
# shellcheck source=lib/common.sh
. "$SCRIPT_DIR/lib/common.sh"
# shellcheck source=stages/preflight.sh
. "$SCRIPT_DIR/stages/preflight.sh"
# shellcheck source=stages/models.sh
. "$SCRIPT_DIR/stages/models.sh"
# shellcheck source=stages/runtimes.sh
. "$SCRIPT_DIR/stages/runtimes.sh"
# shellcheck source=stages/stacks.sh
. "$SCRIPT_DIR/stages/stacks.sh"
# shellcheck source=stages/kit.sh
. "$SCRIPT_DIR/stages/kit.sh"
# shellcheck source=stages/verify.sh
. "$SCRIPT_DIR/stages/verify.sh"

usage() {
  cat <<'USAGE'
用法: bash deploy/bench/bootstrap.sh [--stage <name>]

阶段(可单独重跑, 全部幂等):
  preflight  只读体检: 主机/内核/Docker/compose/Python/sysctl/nofile/磁盘/网络/关键路径
  models     bge-m3 缺失时经 ModelScope 下载(不下载 bge-reranker-v2-m3)
  runtimes   四个运行时: AM venv / mem0 venv / hy venv / bench-memos-api:2.0.36 镜像
  stacks     三套 compose 栈 + 两个 ES 模板(生产模板绝不覆盖)
  kit        pip install -e ".[dev]" 入 KIT_VENV
  verify     只读验收: venv import / 镜像 / 栈健康 / 模型与语料 sha256 / 网关 / 端口 / 生产模板
  all        按序执行全部阶段

可覆盖环境变量(故障注入 QA): AM_ROOT BENCH_ROOT RUN_ROOT BENCH_MEMOS_DATA_DIR
  MODELS_DIR KIT_VENV CONSTRAINTS ES_URL GATEWAY_URL PIP_INDEX PIP_INDEX_AM MS_VENV
USAGE
}

# ============================================================
# 入口
# ============================================================
main() {
  local stage="${1:-all}"
  case "$stage" in
    --stage)  stage="${2:-}"; shift 2 || true;;
    -h|--help|help) usage; exit 0;;
  esac
  case "$stage" in
    preflight) stage_preflight;;
    models)    stage_models;;
    runtimes)  stage_runtimes;;
    stacks)    stage_stacks;;
    kit)       stage_kit;;
    verify)    stage_verify;;
    all)
      stage_preflight
      stage_models
      stage_runtimes
      stage_stacks
      stage_kit
      stage_verify
      ;;
    *) usage; die "未知 stage: '$stage' (可选: preflight models runtimes stacks kit verify all)";;
  esac
}

main "$@"
