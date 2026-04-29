#!/bin/bash
# poc.sh — main CLI for the Hypernova vs GPT-OSS benchmark environment.
#
# Usage:
#   ./poc.sh setup              # one-time: register VM in libvirt, verify VFIO
#   ./poc.sh start              # boot VM + mount NFS + start both model servers
#   ./poc.sh stop               # stop model servers + shut down VM
#   ./poc.sh status             # show VM state, server health, GPU memory
#   ./poc.sh bench              # run benchmark once (servers must be up)
#   ./poc.sh bench --runs 3     # run benchmark 3 times, timestamped outputs
#   ./poc.sh bench --runs 3 --models hypernova  # one model only
#   ./poc.sh full               # start + bench + stop (single run)
#   ./poc.sh full --runs 3      # start + bench×3 + stop
#
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
POC=/mnt/kvm/poc
VM_NAME=poc-benchmark
VM_KEY="${HOME}/.ssh/id_rsa"
VENV="$POC/venv"
LOGS="$POC/logs"
RESULTS="$POC/results"

# ── helpers ──────────────────────────────────────────────────────────────────
log()  { echo "[poc] $(date +%H:%M:%S) $*"; }
die()  { echo "[poc] ERROR: $*" >&2; exit 1; }

vm_ip() {
  # Primary: virsh domifaddr (reads ARP table, works even after DHCP lease expires)
  local ip
  ip=$(virsh domifaddr "$VM_NAME" 2>/dev/null \
    | awk '/vnet/ && /ipv4/ {split($4,a,"/"); print a[1]; exit}')
  # Fallback: ARP table lookup by MAC
  [[ -z "$ip" ]] && ip=$(arp -n 2>/dev/null \
    | awk '/52:54:00:3e:20:bb/ {print $1; exit}')
  echo "$ip"
}

vssh() {
  local ip; ip=$(vm_ip)
  [[ -n "$ip" ]] || die "Cannot resolve VM IP (is VM running?)"
  ssh -o StrictHostKeyChecking=no -o ConnectTimeout=10 -i "$VM_KEY" ubuntu@"$ip" "$@"
}

vm_state()   { virsh domstate "$VM_NAME" 2>/dev/null | tr -d ' \n' || echo unknown; }
vm_running() { [[ "$(vm_state)" == "running" ]]; }

wait_vm_ssh() {
  local max=${1:-120}
  log "Waiting for VM SSH (up to ${max}s)..."
  for i in $(seq 1 "$max"); do
    vssh "echo ok" &>/dev/null && return 0
    sleep 2
  done
  die "VM did not become SSH-reachable in ${max}s"
}

wait_port() {
  local port=$1 label=$2 max=${3:-300}
  log "Waiting for $label on port $port..."
  for i in $(seq 1 "$max"); do
    vssh "curl -sf http://localhost:${port}/health" &>/dev/null && \
      { log "  $label ready (${i}s)"; return 0; }
    sleep 2
  done
  die "$label not ready after ${max}s"
}

# ── commands ─────────────────────────────────────────────────────────────────
cmd_setup() {
  bash "$SCRIPT_DIR/setup.sh"
}

cmd_start() {
  # 1. Boot VM
  if vm_running; then
    log "VM already running."
  else
    log "Starting VM '$VM_NAME' via virsh..."
    virsh start "$VM_NAME"
  fi

  wait_vm_ssh 180

  # 2. Mount NFS in VM
  log "Mounting NFS in VM..."
  NFS_HOST=$(virsh net-info default 2>/dev/null | awk '/Bridge:/{print $2}' \
    | xargs -I{} ip addr show {} 2>/dev/null | awk '/inet /{split($2,a,"/"); print a[1]; exit}')
  NFS_HOST="${NFS_HOST:-192.168.122.1}"
  vssh "mountpoint -q $POC 2>/dev/null || sudo mount -t nfs ${NFS_HOST}:$POC $POC"

  # 3. Start model servers
  log "Starting gpt-oss-120b server (port 8001)..."
  vssh "tmux kill-session -t serve_gpt 2>/dev/null; true"
  vssh "> $LOGS/serve-gpt-oss.log"
  vssh "tmux new-session -d -s serve_gpt 'bash $POC/scripts/serve-gpt-oss.sh'"

  log "Starting hypernova-60b server (port 8002)..."
  vssh "tmux kill-session -t serve_hyp 2>/dev/null; true"
  vssh "> $LOGS/serve-hypernova.log"
  vssh "tmux new-session -d -s serve_hyp 'bash $POC/scripts/serve-hypernova.sh'"

  wait_port 8001 "gpt-oss-120b" 600
  wait_port 8002 "hypernova-60b" 600

  log "Both servers ready. Run './poc.sh bench' to benchmark."
}

cmd_stop() {
  log "Stopping model servers..."
  local ip; ip=$(vm_ip)
  if [[ -n "$ip" ]]; then
    ssh -o StrictHostKeyChecking=no -o ConnectTimeout=5 -i "$VM_KEY" ubuntu@"$ip" \
      "tmux kill-session -t serve_gpt 2>/dev/null; \
       tmux kill-session -t serve_hyp 2>/dev/null; \
       pkill -f 'vllm.entrypoints.openai.api_server' 2>/dev/null; true" \
      2>/dev/null || log "  VM not reachable via SSH — skipping graceful server stop."
  else
    log "  VM IP not found — skipping graceful server stop."
  fi

  log "Shutting down VM..."
  if vm_running; then
    virsh shutdown "$VM_NAME" || virsh destroy "$VM_NAME"
    for i in $(seq 1 30); do
      [[ "$(vm_state)" != "running" ]] && { log "VM stopped."; return 0; }
      sleep 2
    done
    virsh destroy "$VM_NAME" 2>/dev/null || true
  else
    log "VM already stopped (state: $(vm_state))."
  fi
}

cmd_status() {
  echo "=== VM ==="
  echo "  State : $(vm_state)"
  if vm_running; then
    echo "  Uptime: $(vssh 'uptime -p' 2>/dev/null || echo n/a)"
  fi

  echo ""
  echo "=== Model servers ==="
  for port in 8001 8002; do
    label=$([ "$port" = "8001" ] && echo "gpt-oss-120b" || echo "hypernova-60b")
    if vssh "curl -sf http://localhost:${port}/health" &>/dev/null 2>&1; then
      echo "  port $port ($label): UP"
    else
      echo "  port $port ($label): DOWN"
    fi
  done

  echo ""
  echo "=== GPU memory ==="
  vssh "nvidia-smi --query-gpu=index,memory.used,memory.free --format=csv,noheader 2>/dev/null" || \
    echo "  (VM not reachable)"

  echo ""
  echo "=== Results ==="
  find "$RESULTS" -name "benchmark_results.json" -printf "%T@ %p\n" 2>/dev/null \
    | sort -rn | head -5 | awk '{print $2}' || echo "  (none)"
}

cmd_bench() {
  # Parse flags: --runs N, --models all|gpt-oss-120b|hypernova-60b
  local runs=1
  local models=all
  while [[ $# -gt 0 ]]; do
    case $1 in
      --runs)    runs=$2;   shift 2 ;;
      --models)  models=$2; shift 2 ;;
      *) die "Unknown bench flag: $1" ;;
    esac
  done

  # Verify servers are up (skip check for single-model runs)
  if [[ "$models" == "all" || "$models" == "gpt-oss-120b" ]]; then
    vssh "curl -sf http://localhost:8001/health" &>/dev/null || die "gpt-oss not up on port 8001. Run './poc.sh start' first."
  fi
  if [[ "$models" == "all" || "$models" == "hypernova-60b" ]]; then
    vssh "curl -sf http://localhost:8002/health" &>/dev/null || die "hypernova not up on port 8002. Run './poc.sh start' first."
  fi

  for run in $(seq 1 "$runs"); do
    local ts
    ts=$(date +%Y-%m-%dT%H-%M-%S)
    local out_dir="$RESULTS/${ts}"
    log "=== Benchmark run $run/$runs → $out_dir ==="

    vssh "mkdir -p $out_dir"

    # Run inside tmux so it survives SSH disconnects; tail -f to stream output
    local sess="bench_${ts//[:-]/_}"
    vssh "tmux new-session -d -s $sess \
      'source $VENV/bin/activate && \
       export HF_HOME=$POC/hf_cache && \
       python3 $POC/scripts/benchmark.py \
         --models $models \
         --output $out_dir/benchmark_results.json \
         2>&1 | tee $out_dir/benchmark.log; \
       touch $out_dir/DONE'"

    log "  Benchmark running in tmux session: $sess"
    log "  Streaming output (Ctrl-C safe — benchmark continues in VM)..."

    # Stream log until DONE marker appears
    vssh "until [ -f $out_dir/DONE ]; do sleep 2; done" &
    local wait_pid=$!
    vssh "tail -f $out_dir/benchmark.log 2>/dev/null" &
    local tail_pid=$!
    wait $wait_pid
    kill $tail_pid 2>/dev/null || true

    # GPU snapshot
    vssh "nvidia-smi --query-gpu=index,name,memory.used,memory.free,utilization.gpu \
      --format=csv,noheader 2>/dev/null" > "$out_dir/gpu_metrics.csv" 2>/dev/null || true

    vssh "tmux kill-session -t $sess 2>/dev/null; true"
    log "Run $run complete → $out_dir"
  done
  log "All $runs run(s) done. Results in $RESULTS/"
}

cmd_full() {
  cmd_start
  cmd_bench "$@"
  cmd_stop
}

# ── dispatch ─────────────────────────────────────────────────────────────────
CMD=${1:-help}
shift || true

case "$CMD" in
  setup)  cmd_setup ;;
  start)  cmd_start ;;
  stop)   cmd_stop ;;
  status) cmd_status ;;
  bench)  cmd_bench "$@" ;;
  full)   cmd_full "$@" ;;
  help|--help|-h)
    grep '^#   ' "$0" | sed 's/^#   /  /'
    ;;
  *) die "Unknown command: $CMD. Run './poc.sh help'" ;;
esac
