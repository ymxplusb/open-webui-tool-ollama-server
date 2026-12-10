#!/bin/bash
# Run on the EXISTING GPU host you are replacing. Writes ./capture-<host>/: nvidia-smi + lspci output (the fixture
# set for run.sh) and its units + NVIDIA packages (the reference for compare.sh). Read-only.
set -euo pipefail
D=${1:-capture-$(hostname -s)}; mkdir -p "$D"; cd "$D"
lspci -nn | grep -i nvidia > lspci-nn.txt; lspci | grep -i nvidia > lspci.txt; lspci -d 10de: > lspci-d10de.txt
nvidia-smi > smi.txt; nvidia-smi -L > smi-L.txt
nvidia-smi --query-gpu=name,driver_version --format=csv,noheader > smi-q-name-driver.txt
nvidia-smi --query-gpu=name,uuid,temperature.gpu,power.draw,utilization.gpu,utilization.memory,clocks.current.graphics,clocks.current.sm,pstate,memory.used,memory.total,index --format=csv,noheader,nounits > smi-q-exporter.txt
nvidia-smi pmon -c 1 > smi-pmon.txt || true
for u in ollama kokoro-tts parakeet-stt gb10-ai-exporter ollama-preload ollama-idle-unload; do
  systemctl cat "$u.service" 2>/dev/null | grep -v '^#' > "unit-$u.txt" || true; done
dpkg-query -W -f='${db:Status-Abbrev} ${Package}\n' '*nvidia*' | awk '/^ii/{print $2}' | sort > pkgs.txt
{ echo "kokoro_torch=$(sudo -u kokoro /opt/kokoro/app/.venv/bin/python -c 'import torch;print(torch.__version__)' 2>/dev/null)"
  echo "parakeet_ort=$(/opt/parakeet/venv/bin/pip list 2>/dev/null | awk '/^onnxruntime/{print $1"=="$2}')"
  echo "ollama=$(ollama -v 2>/dev/null | awk '{print $NF}')"; } > runtime.txt
echo "captured to $PWD"
