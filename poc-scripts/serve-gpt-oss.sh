#!/bin/bash
set -e
source /mnt/kvm/poc/venv/bin/activate
export HF_HOME=/mnt/kvm/poc/hf_cache
export TIKTOKEN_RS_CACHE_DIR=/mnt/kvm/poc/tiktoken-rs-cache
export CUDA_VISIBLE_DEVICES=0,1
LOG=/mnt/kvm/poc/logs/serve-gpt-oss.log
echo "[$(date)] Starting gpt-oss-120b on GPUs 0,1 port 8001" | tee -a "$LOG"
exec python -m vllm.entrypoints.openai.api_server \
  --model /mnt/kvm/poc/models/gpt-oss-120b \
  --port 8001 \
  --host 0.0.0.0 \
  --tensor-parallel-size 2 \
  --gpu-memory-utilization 0.82 \
  --max-model-len 8192 \
  --enforce-eager \
  --enable-auto-tool-choice \
  --tool-call-parser openai \
  2>&1 | tee -a "$LOG"
