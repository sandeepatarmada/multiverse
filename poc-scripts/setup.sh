#!/bin/bash
# setup.sh — idempotent one-time setup for the poc-benchmark VM and environment.
# Run as ubuntu (passwordless sudo). Safe to re-run.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
POC=/mnt/kvm/poc

log() { echo "[setup] $*"; }
die() { echo "[setup] ERROR: $*" >&2; exit 1; }

# ── 1. Prereqs ────────────────────────────────────────────────────────────────
log "Checking prerequisites..."
for cmd in virsh qemu-system-x86_64 qemu-img; do
  command -v "$cmd" &>/dev/null || die "$cmd not found"
done
[[ -e /dev/kvm ]] || die "/dev/kvm not present — is KVM enabled?"
[[ -d /sys/module/vfio_pci ]] || sudo modprobe vfio-pci || die "vfio-pci module not loadable"

# ── 2. Directory layout ───────────────────────────────────────────────────────
log "Creating directory layout..."
sudo mkdir -p "$POC"/{models,logs,scripts,results,hf_cache,.pip_cache,.uv_cache,tmp}
sudo chown -R ubuntu:ubuntu "$POC"

# ── 3. GPU VFIO binding ───────────────────────────────────────────────────────
GPU_BSDF=(0000:4e:00.0 0000:5f:00.0 0000:cb:00.0 0000:db:00.0)
log "Checking GPU VFIO binding..."
all_bound=true
for bdf in "${GPU_BSDF[@]}"; do
  drv=$(readlink /sys/bus/pci/devices/$bdf/driver 2>/dev/null | xargs basename 2>/dev/null || echo none)
  if [[ "$drv" != "vfio-pci" ]]; then
    log "  Binding $bdf (currently: $drv) to vfio-pci..."
    echo "$bdf" | sudo tee /sys/bus/pci/drivers/${drv}/unbind &>/dev/null || true
    echo "10de $(cat /sys/bus/pci/devices/$bdf/device | cut -c3-)" \
      | sudo tee /sys/bus/pci/drivers/vfio-pci/new_id &>/dev/null || true
    echo "$bdf" | sudo tee /sys/bus/pci/drivers/vfio-pci/bind &>/dev/null || \
      die "Failed to bind $bdf to vfio-pci"
    all_bound=false
  fi
done
$all_bound && log "  All 4 GPUs already bound to vfio-pci." || log "  GPU binding complete."

# ── 4. libvirt default network ────────────────────────────────────────────────
log "Ensuring libvirt default network is active..."
if ! virsh net-list --all | grep -q "default.*active"; then
  virsh net-start default 2>/dev/null || true
  virsh net-autostart default 2>/dev/null || true
fi
virsh net-list | grep -q "default.*active" || die "libvirt default network not active"

# ── 5. Register libvirt domain ────────────────────────────────────────────────
log "Registering libvirt domain 'poc-benchmark'..."
XML="$SCRIPT_DIR/poc-benchmark.xml"
[[ -f "$XML" ]] || die "$XML not found"

if virsh domstate poc-benchmark &>/dev/null; then
  if virsh domstate poc-benchmark | grep -q "running"; then
    log "  Domain already running — skipping redefine."
  else
    log "  Redefining domain (was: $(virsh domstate poc-benchmark))..."
    virsh undefine poc-benchmark --nvram 2>/dev/null || virsh undefine poc-benchmark 2>/dev/null || true
    virsh define "$XML"
  fi
else
  log "  Defining domain for first time..."
  virsh define "$XML"
fi

# ── 6. NFS export ────────────────────────────────────────────────────────────
log "Ensuring NFS export of $POC..."
NFS_LINE="$POC 192.168.122.0/24(rw,sync,no_subtree_check,no_root_squash)"
if ! grep -qF "$POC" /etc/exports; then
  echo "$NFS_LINE" | sudo tee -a /etc/exports
  sudo exportfs -ra
  log "  NFS export added."
else
  log "  NFS export already present."
fi
sudo systemctl is-active --quiet nfs-kernel-server || sudo systemctl start nfs-kernel-server

# ── 7. SeaBIOS check ─────────────────────────────────────────────────────────
[[ -f /usr/share/seabios/bios-256k.bin ]] || \
  die "SeaBIOS not found at /usr/share/seabios/bios-256k.bin — run: sudo apt-get install seabios"

log "Setup complete. Run './poc.sh start' to boot the VM."
