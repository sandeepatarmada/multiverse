#!/bin/bash
set -e
source /mnt/kvm/poc/venv/bin/activate
export HF_HOME=/mnt/kvm/poc/hf_cache
export TIKTOKEN_RS_CACHE_DIR=/mnt/kvm/poc/tiktoken-rs-cache
export CUDA_VISIBLE_DEVICES=2,3
LOG=/mnt/kvm/poc/logs/serve-hypernova.log
echo "[$(date)] Starting Hypernova-60B-2602 on GPUs 2,3 port 8002" | tee -a "$LOG"
exec python -m vllm.entrypoints.openai.api_server \
  --model /mnt/kvm/poc/models/hypernova-60b \
  --port 8002 \
  --host 0.0.0.0 \
  --tensor-parallel-size 2 \
  --gpu-memory-utilization 0.90 \
  --max-model-len 8192 \
  --enable-auto-tool-choice \
  --tool-call-parser openai \
  2>&1 | tee -a "$LOG"
