#!/bin/bash
# Compare this tool host with the GPU host it replaces: units, NVIDIA packages, runtime libraries.
#   sudo tests/gpu-sim/compare.sh <capture-dir>     (capture-dir = output of capture.sh on the existing GPU host)
# Expected differences: OLLAMA_HOST (127.0.0.1 here, behind the TLS ingress); IDLE=<OLLAMA_IDLE_UNLOAD_SECONDS> on
# ollama-idle-unload (the script default is 1800). Description= lines are not compared.
R=$(cd "${1:?capture dir}" && pwd); ST=/run/owui-gpusim
norm() { grep -vE '^\s*(#|$|\[|Description=)' | sed -E 's/\s+#.*$//; s/[[:space:]]+$//' | sort; }
for u in ollama kokoro-tts parakeet-stt gb10-ai-exporter ollama-preload ollama-idle-unload; do
  [ -s "$R/unit-$u.txt" ] || { echo "SKIP  $u (not on the reference host)"; continue; }
  d=$(diff <(norm < "$R/unit-$u.txt") <(systemctl cat "$u.service" 2>/dev/null | norm) | grep '^[<>]')
  [ -z "$d" ] && echo "SAME  $u" || { echo "DIFF  $u   (< reference  > this host)"; sed 's/^/        /' <<< "$d"; }
done
k='-[0-9.]+-[0-9]+-generic$'
ref=$(grep -vE -e "$k|firmware-nvidia-graphics" "$R/pkgs.txt" | sort -u)
here=$({ cat "$ST/apt-inst.txt" 2>/dev/null; dpkg-query -W -f='${db:Status-Abbrev} ${Package}\n' '*nvidia*' 2>/dev/null | awk '/^ii/{print $2}'; } | grep nvidia | grep -vE -e "$k|firmware-nvidia-graphics" | sort -u)
d=$(comm -3 <(echo "$ref") <(echo "$here"))
[ -z "$d" ] && echo "SAME  NVIDIA packages ($(wc -l <<< "$ref"))" || { echo "DIFF  NVIDIA packages (col 1 reference only, col 2 this host only)"; sed 's/^/        /' <<< "$d"; }
echo "      kernel modules: reference $(grep -E -e "$k" "$R/pkgs.txt" | grep -oE '[0-9.]+-[0-9]+-generic' | paste -sd' ') / this host $(grep -ohE 'open-[0-9.]+-[0-9]+-generic' "$ST/apt-inst.txt" 2>/dev/null | sed 's/open-//' | paste -sd' ')"
. "$R/runtime.txt" 2>/dev/null
kt=$(sudo -u kokoro /opt/kokoro/app/.venv/bin/python -c 'import torch;print(torch.__version__)' 2>/dev/null)
po=$(/opt/parakeet/venv/bin/pip list 2>/dev/null | awk '/^onnxruntime/{print $1"=="$2}')
ol=$(ollama -v 2>/dev/null | awk '{print $NF}')
for x in "kokoro torch|${kokoro_torch:-}|$kt" "parakeet ort|${parakeet_ort:-}|$po" "ollama|${ollama:-}|$ol"; do
  IFS='|' read -r n a b <<< "$x"; [ "$a" = "$b" ] && echo "SAME  $n $b" || echo "DIFF  $n reference=$a this host=$b"
done
