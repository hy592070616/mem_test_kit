#!/usr/bin/env bash
# deploy/bench/stages/kit.sh - 阶段: kit (变更主机: pip install -e ".[dev]")
# 被 deploy/bench/bootstrap.sh source; 不单独执行。

stage_kit() {
  echo "==== kit: pip install -e '.[dev]' 入 $KIT_VENV ===="
  if [ ! -x "$KIT_VENV/bin/pip" ]; then
    die "kit venv 不存在: $KIT_VENV/bin/pip (python3 -m venv $KIT_VENV 后重跑)"
  fi
  if "$KIT_VENV/bin/pip" show mem-eval-kit >/dev/null 2>&1; then
    local loc
    loc=$("$KIT_VENV/bin/pip" show mem-eval-kit | sed -n 's/^Editable project location: //p')
    if [ "$loc" = "$KIT_ROOT" ]; then
      skip "mem-eval-kit 已安装: $KIT_VENV (editable -> $KIT_ROOT)"
      return
    fi
    note "mem-eval-kit 已装但指向 $loc; 将把 editable 指向本树 $KIT_ROOT"
  fi
  "$KIT_VENV/bin/pip" install -e "$KIT_ROOT[dev]"
  ok "mem-eval-kit 已安装 (editable -> $KIT_ROOT)"
}
