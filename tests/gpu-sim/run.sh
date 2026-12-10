#!/bin/bash
# GPU simulation: run install.sh's GPU path on a host WITHOUT the GPUs, with the GPUs of a fixture set simulated.
#   sudo tests/gpu-sim/run.sh [fixture-dir]      (default fixtures/l4x2 = two NVIDIA L4s, driver 620)
# Phase A "as cloned": the gpu step must resolve every driver package on this kernel (real apt --simulate; nothing is
#   installed) and stop for the reboot (exit 3) before Ollama's installer can run.
# Phase B "after the reboot": the driver is loaded; `install.sh all` runs for REAL with the GPUs visible, so Kokoro
#   gets the CUDA torch, units render USE_GPU / CUDA_VISIBLE_DEVICES, verify and the exporter read the GPUs. The
#   services themselves run in systemd without the shims, so they fall back to CPU and must still answer.
# Then Ollama's own installer is run with the GPUs visible: it must stop at "NVIDIA GPU installed" (no cuda-drivers).
set -uo pipefail
HERE=$(cd "$(dirname "$0")" && pwd); ROOT=$(cd "$HERE/../.." && pwd)
export GPUSIM_FIXTURES=$(cd "${1:-$HERE/fixtures/l4x2}" && pwd) GPUSIM_STATE=/run/owui-gpusim
[ "$(id -u)" = 0 ] || { echo "run as root"; exit 1; }
rm -rf "$GPUSIM_STATE"; mkdir -p "$GPUSIM_STATE"; : > "$GPUSIM_STATE/calls"
export PATH=$HERE/bin:$PATH; cd "$ROOT"; ST=$GPUSIM_STATE; rc_all=0

echo "===== A. as cloned (kernel $(uname -r)): install.sh gpu ollama"
./install.sh gpu ollama 2>&1 | grep -v '^\s*$'; rc=${PIPESTATUS[0]}
[ "$rc" = 3 ] && echo "OK   stopped for the reboot (exit 3)" || { echo "FAIL expected exit 3, got $rc"; rc_all=1; }
grep '^Inst' "$ST/apt-sim.txt" | awk '{print $2}' | sort -u > "$ST/apt-inst.txt"
echo "     apt --simulate resolves $(wc -l < "$ST/apt-inst.txt") packages:"; grep -E 'nvidia|linux-image-[0-9]' "$ST/apt-inst.txt" | sed 's/^/       /'

echo "===== B. after the reboot: install.sh all"
touch "$ST/loaded"
./install.sh all 2>&1 | grep -v '^\s*$'; rc=${PIPESTATUS[0]}
[ "$rc" = 0 ] && echo "OK   install.sh all" || { echo "FAIL install.sh all exit $rc"; rc_all=1; }

echo "===== C. Ollama's own installer with the GPUs visible"
curl -fsSL https://ollama.com/install.sh -o "$ST/ollama-install.sh"
cp /etc/systemd/system/ollama.service "$ST/ollama.service.keep"
out=$(OLLAMA_VERSION=$(awk -F= '/^OLLAMA_VERSION=/{print $2}' toolhost.env) sh "$ST/ollama-install.sh" 2>&1)
cp "$ST/ollama.service.keep" /etc/systemd/system/ollama.service; systemctl daemon-reload; systemctl restart ollama
grep -q "NVIDIA GPU installed" <<< "$out" && ! grep -q cuda-drivers "$ST/apt-requested" \
  && echo "OK   stopped at 'NVIDIA GPU installed', no cuda-drivers" || { echo "FAIL"; tail -5 <<< "$out"; rc_all=1; }

echo "===== D. exporter reads the GPUs"
python3 - <<'PY' || rc_all=1
import sys; sys.path.insert(0, '/opt/gb10-ai-exporter')
import gb10_ai_exporter as e
g = e.get_gpu_metrics(); [print('     ', x.get('name'), x.get('index'), '%.0f MiB' % ((x.get('mem_total') or 0) / 1048576), x.get('temp'), 'C') for x in g]
sys.exit(0 if g else 1)
PY
grep -q UNKNOWN "$ST/calls" && { echo "FAIL nvidia-smi was called in a way the fixtures do not cover:"; grep UNKNOWN "$ST/calls"; rc_all=1; }
echo "===== result: $([ $rc_all = 0 ] && echo PASS || echo FAIL)   (state: $ST; compare with your GPU host: compare.sh <capture-dir>)"
exit $rc_all
