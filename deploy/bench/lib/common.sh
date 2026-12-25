#!/usr/bin/env bash
# deploy/bench/lib/common.sh - 输出助手与通用校验工具
# 被 deploy/bench/bootstrap.sh source; 不单独执行。

# ---- 输出助手 ----
ok()   { echo "[ OK ] $*"; }
skip() { echo "[SKIP] $*"; }
note() { echo "[NOTE] $*"; }
die()  { echo "[FAIL] $*" >&2; exit 1; }

PREFLIGHT_FAILS=0
VERIFY_FAILS=0
pf_fail()   { echo "[FAIL] $*"; PREFLIGHT_FAILS=$((PREFLIGHT_FAILS + 1)); }
v_fail()    { echo "[FAIL] $*"; VERIFY_FAILS=$((VERIFY_FAILS + 1)); }

# ---- 通用工具 ----
ver_ge() { # ver_ge A B -> A >= B
  [ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -n1)" = "$2" ]
}

probe_url() { # 打印 HTTP code, 不可达为 000
  curl -s -o /dev/null -m "${PROBE_TIMEOUT:-10}" -w '%{http_code}' "$1" 2>/dev/null || true
}

check_import() { # check_import <标签> <venv_python> <模块>
  local py="$2"
  if [ ! -x "$py" ]; then
    v_fail "$1: venv python 不存在: $py (bash deploy/bench/bootstrap.sh --stage runtimes)"
    return
  fi
  if "$py" -c "import $3" 2>/dev/null; then
    ok "$1: import $3 ($py)"
  else
    v_fail "$1: import $3 失败 (venv: $py), 关键报错:"
    "$py" -c "import $3" 2>&1 | tail -n 3 || true
  fi
}

check_container() { # check_container <标签> <容器名>
  local st h
  if ! docker inspect "$2" >/dev/null 2>&1; then
    note "容器 $2 未创建 ($1 未启动; bash deploy/bench/bootstrap.sh --stage stacks 可启动)"
    return
  fi
  st=$(docker inspect -f '{{.State.Status}}' "$2" 2>/dev/null)
  if [ "$st" != "running" ]; then
    v_fail "容器 $2: 状态 $st (非 running)"
    return
  fi
  h=$(docker inspect -f '{{.State.Health.Status}}' "$2" 2>/dev/null || echo "")
  case "$h" in
    healthy|"") ok "容器 $2: running${h:+/$h}";;
    *) v_fail "容器 $2: running/$h (健康检查未过, docker logs $2)";;
  esac
}

check_sha256() { # check_sha256 <标签> <文件> <期望sha256> <缺失提示>
  local actual
  if [ ! -f "$2" ]; then
    v_fail "$1: 文件缺失: $2 ($4)"
    return
  fi
  actual=$(sha256sum "$2" 2>/dev/null | awk '{print $1}')
  if [ "$3" = "$actual" ]; then
    ok "$1: sha256 匹配 ($actual)"
  else
    v_fail "$1: sha256 不匹配: 实测 $actual, 期望 $3 (文件: $2)"
  fi
}

report_port() {
  if ss -tln 2>/dev/null | grep -qE "[:.]$1[[:space:]]"; then
    ok "端口 $1: 已监听"
  else
    note "端口 $1: 空闲(对应栈/服务未启动时属预期)"
  fi
}

req_dir() { # req_dir <标签> <路径> <用途提示>
  if [ -d "$2" ]; then ok "路径 $1: $2"; else pf_fail "路径缺失 $1: $2 ($3)"; fi
}
