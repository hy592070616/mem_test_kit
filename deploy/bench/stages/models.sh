#!/usr/bin/env bash
# deploy/bench/stages/models.sh - 阶段: models (变更主机: 仅在缺失时下载)
# 被 deploy/bench/bootstrap.sh source; 不单独执行。

stage_models() {
  echo "==== models: bge-m3 (缺失才下载; 不下载 bge-reranker-v2-m3) ===="
  if [ -f "$MODELS_DIR/bge-m3/config.json" ] && [ -f "$MODEL_BIN" ]; then
    skip "bge-m3 已存在: $MODELS_DIR/bge-m3 (复用现有目录)"
    return
  fi
  echo "bge-m3 缺失, 经 ModelScope 下载(约 4.3 GiB)..."
  if [ ! -x "$MS_VENV/bin/python" ]; then
    python3 -m venv "$MS_VENV"
    "$MS_VENV/bin/pip" install --no-cache-dir -i "$PIP_INDEX_AM" modelscope
  fi
  mkdir -p "$MODELS_DIR/bge-m3"
  "$MS_VENV/bin/python" - <<PY
from modelscope import snapshot_download
snapshot_download('BAAI/bge-m3', local_dir='$MODELS_DIR/bge-m3',
    allow_patterns=['*.json', '*.bin', '*.safetensors', '*.model', '*.txt', '*.pt', '1_Pooling/*'])
PY
  ok "bge-m3 下载完成: $MODELS_DIR/bge-m3"
  note "按计划本脚本不下载 bge-reranker-v2-m3 (bench 单臂默认精排关闭; 如需请另行向内部索取)"
}
