#!/usr/bin/env bash
# install.sh - the Open WebUI tool host: Ollama (NVIDIA GPUs) + the tool servers, terminals and Systems Admin broker
# that Open WebUI calls, behind one TLS ingress (nginx :8443). Ubuntu 24.04 VM. Run as root from this directory.
#
#   sudo ./install.sh check            validate toolhost.env, toolhost.secrets and files/ (changes nothing)
#   sudo ./install.sh all              every step below, in order (safe to re-run)
#   sudo ./install.sh <step> [...]     one or more steps:
#        base gpu ollama ingress wazuh veeam clickhouse kokoro parakeet luna terminals ops exporter firewall verify
#   sudo ./install.sh status           what runs, what answers
#
# Inputs, next to this script: toolhost.env (settings), toolhost.secrets (0600), files/ (tls.crt, tls.key, ca.crt).
# Services keep the paths, users and unit names of the original by-hand build, so its runbooks still apply.
# Full walk-through: README.md
set -Eeuo pipefail
umask 022
DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ENVF=$DIR/toolhost.env SECF=$DIR/toolhost.secrets FILES=$DIR/files
RENDER="python3 $DIR/lib/render.py"
STEPS="base gpu ollama ingress wazuh veeam clickhouse kokoro parakeet luna terminals ops exporter firewall verify"

log()  { printf '%s [toolhost] %s\n' "$(date -u +%H:%M:%SZ)" "$*" >&2; }
die()  { log "ERROR: $*"; exit 1; }
step() { log "==== $*"; }
on()   { [ "${!1:-false}" = true ]; }

# KEY=value lines, parsed (never sourced); the value is everything after the first '=', taken literally
load_kv() {
  local f=$1 kind=$2 line key val n=0
  [ -r "$f" ] || die "cannot read $f (copy ${f##*/}.example)"
  if [ "$kind" = secrets ]; then
    [ "$(stat -c %u "$f")" = 0 ] || die "$f must be owned by root"
    case "$(stat -c %a "$f")" in 600|400) ;; *) die "$f must be mode 0600 (chmod 600 $f)";; esac
  fi
  while IFS= read -r line || [ -n "$line" ]; do
    line=${line%$'\r'}
    case "$line" in ''|'#'*) continue;; esac
    [[ "$line" == *=* ]] || die "$f: not KEY=value: '${line:0:30}'"
    key=${line%%=*}; val=${line#*=}
    [[ "$key" =~ ^[A-Z][A-Z0-9_]*$ ]] || die "$f: bad name '${key:0:40}'"
    printf -v "$key" '%s' "$val"; export "${key?}"; n=$((n+1))
  done < "$f"
  log "loaded $n values from ${f##*/}"
}
need()   { local v; for v in "$@"; do [ -n "${!v:-}" ] || die "missing value $v (toolhost.env / toolhost.secrets)"; done; }
secret() { local v; for v in "$@"; do [ -n "${!v:-}" ] || die "missing secret $v in toolhost.secrets"; done; }
# write FILE MODE OWNER:GROUP from stdin, atomically (a secret never appears on a command line)
put() { local f=$1 mode=$2 own=$3 t; t=$(mktemp "$(dirname "$f")/.put.XXXXXX"); cat > "$t"; chmod "$mode" "$t"; chown "$own" "$t"; mv -f "$t" "$f"; }
render() { $RENDER "$1" "$2"; }
unit() { # NAME... - render templates/systemd/NAME into /etc/systemd/system
  local u; for u in "$@"; do render "$DIR/templates/systemd/$u" "/etc/systemd/system/$u"; done
  systemctl daemon-reload
}
sysuser() { id -u "$1" >/dev/null 2>&1 || useradd --system --home-dir "${2:-/nonexistent}" --shell /usr/sbin/nologin "$1"; }
code_of() { curl -s -o /dev/null -w '%{http_code}' --max-time "${2:-10}" "$1" 2>/dev/null || true; }
ingress() { # PATH -> HTTP code through the real TLS ingress, with the real certificate and CA
  curl -s -o /dev/null -w '%{http_code}' --max-time 20 --cacert "$FILES/ca.crt" \
       --resolve "$TOOLHOST_FQDN:$INGRESS_PORT:$TOOLHOST_IP" "https://$TOOLHOST_FQDN:$INGRESS_PORT$1" 2>/dev/null || true
}
wait_http() { local url=$1 n=${2:-60} i; for ((i=0;i<n;i++)); do [ "$(code_of "$url" 3)" != 000 ] && return 0; sleep 2; done; return 1; }
git_at() { # URL DIR COMMIT - a checkout of exactly COMMIT
  local url=$1 dir=$2 commit=$3
  if [ ! -d "$dir/.git" ]; then git clone -q "$url" "$dir"; fi
  git -c safe.directory='*' -C "$dir" fetch -q --tags origin
  git -c safe.directory='*' -C "$dir" checkout -q --force "$commit"
  [ "$(git -c safe.directory='*' -C "$dir" rev-parse HEAD)" = "$(git -c safe.directory='*' -C "$dir" rev-parse "$commit^{commit}")" ] || die "$dir is not at $commit"
}

# ------------------------------------------------------------------------------------------------ inputs
inputs() {
  [ "$(id -u)" = 0 ] || die "run as root: sudo $0 $*"
  grep -q 'VERSION_ID="24.04"' /etc/os-release || die "Ubuntu 24.04 required"
  load_kv "$ENVF" env
  load_kv "$SECF" secrets
  need TOOLHOST_FQDN TOOLHOST_IP INGRESS_PORT OPENWEBUI_URL WEB_IPS GPU_MODE OLLAMA_VERSION OLLAMA_CONTEXT_LENGTH \
       OLLAMA_KEEP_ALIVE OLLAMA_IDLE_UNLOAD_SECONDS FIREWALL SSH_ALLOW
  export MONITOR_IPS=${MONITOR_IPS:-} OLLAMA_PRELOAD=${OLLAMA_PRELOAD:-} OLLAMA_MODELS=${OLLAMA_MODELS:-}
  local ip; for ip in $TOOLHOST_IP $WEB_IPS $MONITOR_IPS; do
    [[ "$ip" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || die "'$ip' is not an IPv4 address"; done
  ip -4 -o addr show | awk '{print $4}' | cut -d/ -f1 | grep -qx "$TOOLHOST_IP" || die "this host does not have TOOLHOST_IP $TOOLHOST_IP"
  case "$GPU_MODE" in auto|nvidia|none) ;; *) die "GPU_MODE must be auto, nvidia or none";; esac
  case "$FIREWALL" in ufw|none) ;; *) die "FIREWALL must be ufw or none";; esac
  local f; for f in tls.crt tls.key ca.crt; do [ -s "$FILES/$f" ] || die "files/$f missing (README section 2.3)"; done
  openssl x509 -in "$FILES/tls.crt" -noout -checkhost "$TOOLHOST_FQDN" | grep -q 'does match' || die "files/tls.crt does not cover $TOOLHOST_FQDN"
  [ "$(openssl x509 -in "$FILES/tls.crt" -noout -pubkey | sha256sum)" = "$(openssl pkey -in "$FILES/tls.key" -pubout | sha256sum)" ] \
    || die "files/tls.key does not belong to files/tls.crt"
  openssl verify -CAfile "$FILES/ca.crt" -untrusted "$FILES/tls.crt" "$FILES/tls.crt" >/dev/null 2>&1 \
    || die "files/tls.crt does not chain to files/ca.crt (put the issuing root CA in ca.crt)"
  for f in wazuh-api.crt vbr-ca.crt; do
    [ -e "$FILES/$f" ] || continue
    openssl x509 -in "$FILES/$f" -noout 2>/dev/null || die "files/$f is not a PEM certificate (delete it to use files/ca.crt instead)"
  done
  # defaults for anything left out, so templates always render
  local t; for t in ENABLE_KOKORO ENABLE_PARAKEET ENABLE_WAZUH ENABLE_VEEAM ENABLE_CLICKHOUSE ENABLE_LUNA_VIDEO \
                    ENABLE_CODING_TERMINAL ENABLE_ANTIGRAVITY ENABLE_OPS_BROKER ENABLE_EXPORTER; do
    export "$t=${!t:-false}"; case "${!t}" in true|false) ;; *) die "$t must be true or false";; esac; done
  export SPEECH_GPU_INDEX=${SPEECH_GPU_INDEX:-0} OPS_REMOTE_IPS=""
  on ENABLE_WAZUH && { need WAZUH_API_URL; secret WAZUH_BRIDGE_TOKEN WAZUH_USERNAME WAZUH_PASSWORD; }
  on ENABLE_VEEAM && { need VEEAM_MCP_COMMIT VBR_BASE_URL VBR_API_VERSION; secret VEEAM_MCP_TOKEN VBR_USERNAME VBR_PASSWORD
                      [[ "$VEEAM_MCP_TOKEN" =~ ^[A-Za-z0-9_.-]+$ ]] || die "VEEAM_MCP_TOKEN: letters, digits, _ . - only"; }
  on ENABLE_CLICKHOUSE && { need CLICKHOUSE_MCP_VERSION CLICKHOUSE_HOST CLICKHOUSE_PORT CLICKHOUSE_USER; secret CLICKHOUSE_MCP_TOKEN CLICKHOUSE_PASSWORD; }
  on ENABLE_LUNA_VIDEO && { need COMFY_URL; secret LUNA_VIDEO_KEY; }
  on ENABLE_KOKORO && need KOKORO_COMMIT
  on ENABLE_CODING_TERMINAL && { need OPEN_TERMINAL_VERSION TERMINAL_BASE_IMAGE; secret CODING_TERMINAL_KEY; }
  on ENABLE_ANTIGRAVITY && { on ENABLE_CODING_TERMINAL || die "ENABLE_ANTIGRAVITY needs ENABLE_CODING_TERMINAL (its image builds on it)"
                             need AGY_VERSION AGY_URL AGY_SHA512; secret ANTIGRAVITY_TERMINAL_KEY ANTIGRAVITY_KEYRING_PASSPHRASE; }
  if on ENABLE_OPS_BROKER; then
    need OPS_LOCAL_NAMES
    local tgt; for tgt in "${OPS_SONAR_TARGET:-}" "${OPS_GRAYLOG_TARGET:-}"; do
      [ -z "$tgt" ] && continue
      [[ "$tgt" =~ ^[a-z_][a-z0-9_.-]*@[A-Za-z0-9.-]+$ ]] || die "OPS_*_TARGET '$tgt' must be user@host"
      local h=${tgt#*@} a; a=$(getent ahostsv4 "$h" | awk 'NR==1{print $1}'); [ -n "$a" ] || die "cannot resolve $h"
      OPS_REMOTE_IPS="$OPS_REMOTE_IPS $a"
    done
    export OPS_REMOTE_IPS
  fi
  KOKORO_USE_GPU=false; gpu_present && KOKORO_USE_GPU=true; export KOKORO_USE_GPU
}
gpu_present() { lspci -nn 2>/dev/null | grep -qi 'nvidia'; }

# ------------------------------------------------------------------------------------------------ steps
s_base() {
  step "base: packages, internal CA, Docker"
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -q
  apt-get install -y -q --no-install-recommends ca-certificates curl jq git openssl python3 python3-venv python3-pip \
    nginx docker.io docker-buildx openssh-server ufw zstd pciutils ffmpeg espeak-ng libsndfile1 \
    build-essential cmake python3-dev >/dev/null
  install -m 0644 "$FILES/ca.crt" /usr/local/share/ca-certificates/owui-toolhost-ca.crt
  update-ca-certificates >/dev/null
  systemctl enable --now docker >/dev/null 2>&1
  # host-wide, non-secret values the small helper scripts read (ollama-preload, ollama-idle-unload)
  { echo "# written by install.sh from toolhost.env"
    echo "OLLAMA_PRELOAD=$OLLAMA_PRELOAD"; echo "OLLAMA_CONTEXT_LENGTH=$OLLAMA_CONTEXT_LENGTH"; } | put /etc/default/owui-toolhost 0644 root:root
  # the uid/gid every terminal container runs as; the Antigravity egress socket is shared through this group
  getent group owui-container-runtime >/dev/null || groupadd --system --gid 10001 owui-container-runtime
  log "base done: CA installed as /usr/local/share/ca-certificates/owui-toolhost-ca.crt"
}

s_gpu() {
  step "gpu: NVIDIA driver ($GPU_MODE)"
  if [ "$GPU_MODE" = none ] || { [ "$GPU_MODE" = auto ] && ! gpu_present; }; then
    log "no NVIDIA GPU in use (GPU_MODE=$GPU_MODE, present=$(gpu_present && echo yes || echo no)) - Ollama, Kokoro and Parakeet run on CPU"
    return 0
  fi
  gpu_present || die "GPU_MODE=nvidia but lspci shows no NVIDIA device (passthrough configured on the VM?)"
  need NVIDIA_DRIVER
  if nvidia-smi >/dev/null 2>&1; then
    log "driver already loaded: $(nvidia-smi --query-gpu=name,driver_version --format=csv,noheader | paste -sd'; ')"; return 0
  fi
  # Ubuntu ships prebuilt (signed) modules only for recent kernels. linux-generic + the -generic module meta keep the
  # kernel and the module in step; the module for the RUNNING kernel is added only when the archive still has it
  # (a VM cloned from an older template usually runs a kernel it no longer does).
  local pk=("nvidia-headless-no-dkms-${NVIDIA_DRIVER}-server-open" "nvidia-utils-${NVIDIA_DRIVER}-server"
            "linux-generic" "linux-modules-nvidia-${NVIDIA_DRIVER}-server-open-generic")
  local running="linux-modules-nvidia-${NVIDIA_DRIVER}-server-open-$(uname -r)"
  apt-cache show "$running" >/dev/null 2>&1 && pk+=("$running")
  DEBIAN_FRONTEND=noninteractive apt-get install -y -q "${pk[@]}" >/dev/null || die "NVIDIA driver packages did not install"
  systemctl enable nvidia-persistenced >/dev/null 2>&1 || true
  if modprobe nvidia 2>/dev/null && nvidia-smi >/dev/null 2>&1; then log "driver loaded: $(nvidia-smi -L | paste -sd'; ')"; return 0; fi
  # Stop here: continuing would let Ollama's installer see an NVIDIA card without a working driver and add NVIDIA's
  # cuda-drivers stack on top of this one.
  log "driver ${NVIDIA_DRIVER} installed for kernel $(ls /lib/modules | sort -V | tail -1) (running $(uname -r))"
  log "REBOOT, then run: sudo ./install.sh all   (steps already done are skipped or re-applied safely)"
  exit 3
}

s_ollama() {
  step "ollama $OLLAMA_VERSION"
  if [ "$(ollama -v 2>/dev/null | awk '{print $NF}')" != "$OLLAMA_VERSION" ]; then
    local s; s=$(mktemp); curl -fsSL https://ollama.com/install.sh -o "$s"
    OLLAMA_VERSION="$OLLAMA_VERSION" sh "$s" >/dev/null; rm -f "$s"
  fi
  rm -rf /etc/systemd/system/ollama.service.d    # one unit, rendered from toolhost.env
  install -m 0755 "$DIR/app/ollama/ollama-preload" "$DIR/app/ollama/ollama-idle-unload" /usr/local/sbin/
  unit ollama.service ollama-preload.service ollama-idle-unload.service ollama-idle-unload.timer
  systemctl enable ollama ollama-preload ollama-idle-unload.timer >/dev/null 2>&1
  systemctl restart ollama
  wait_http http://127.0.0.1:11434/api/version 60 || die "ollama did not answer on 127.0.0.1:11434"
  local m; for m in $OLLAMA_MODELS; do log "pull $m"; ollama pull "$m" >/dev/null 2>&1 || die "ollama pull $m failed"; done
  systemctl start ollama-idle-unload.timer
  systemctl restart ollama-preload &
  log "ollama done: $(ollama -v | awk '{print $NF}'), models: $(ollama list | awk 'NR>1{print $1}' | paste -sd' ')"
}

s_ingress() {
  step "ingress: nginx https://$TOOLHOST_FQDN:$INGRESS_PORT"
  install -d -m 0755 /etc/nginx/ssl
  install -m 0644 "$FILES/tls.crt" /etc/nginx/ssl/toolhost.crt
  install -m 0600 "$FILES/tls.key" /etc/nginx/ssl/toolhost.key
  render "$DIR/templates/nginx/toolhost.conf" /etc/nginx/sites-available/owui-toolhost
  ln -sf ../sites-available/owui-toolhost /etc/nginx/sites-enabled/owui-toolhost
  rm -f /etc/nginx/sites-enabled/default
  nginx -t 2>/dev/null || { nginx -t; die "nginx rejected the rendered config"; }
  systemctl enable nginx >/dev/null 2>&1; systemctl reload-or-restart nginx
  [ "$(ingress /healthz)" = 200 ] || die "https://$TOOLHOST_FQDN:$INGRESS_PORT/healthz did not answer 200 with files/ca.crt"
  log "ingress done: certificate verified against files/ca.crt"
}

s_wazuh() {
  on ENABLE_WAZUH || { log "wazuh: disabled"; return 0; }
  step "wazuh bridge -> $WAZUH_API_URL"
  sysuser wazuh-bridge
  install -d -m 0755 /opt/open-webui; install -m 0644 "$DIR/app/wazuh/wazuh-bridge.py" /opt/open-webui/wazuh-bridge.py
  install -d -m 0750 -g wazuh-bridge /etc/wazuh-bridge
  # the Wazuh API's own certificate (pinned) if you have it, else your CA
  install -m 0644 "$( [ -s "$FILES/wazuh-api.crt" ] && echo "$FILES/wazuh-api.crt" || echo "$FILES/ca.crt")" /etc/wazuh-bridge/server.crt
  python3 -c 'import json,os
print(json.dumps({"api_url": os.environ["WAZUH_API_URL"], "check_hostname": os.environ.get("WAZUH_TLS_CHECK_HOSTNAME","false")=="true",
  "username": os.environ["WAZUH_USERNAME"], "password": os.environ["WAZUH_PASSWORD"],
  "bridge_token": os.environ["WAZUH_BRIDGE_TOKEN"], "extra_token": os.environ.get("WAZUH_EXTRA_TOKEN","")}))' \
    | put /etc/wazuh-bridge/config.json 0640 root:wazuh-bridge
  unit openwebui-wazuh-bridge.service; systemctl enable openwebui-wazuh-bridge >/dev/null 2>&1; systemctl restart openwebui-wazuh-bridge
  wait_http http://127.0.0.1:8765/ 15 || die "wazuh bridge did not start (journalctl -u openwebui-wazuh-bridge)"
  log "wazuh done"
}

s_veeam() {
  on ENABLE_VEEAM || { log "veeam: disabled"; return 0; }
  step "veeam vbr-mcp ${VEEAM_MCP_COMMIT:0:7} -> $VBR_BASE_URL"
  git_at https://github.com/veeam-ai/veeam-mcp-server.git /opt/veeam-mcp/source "$VEEAM_MCP_COMMIT"
  # the Dockerfile is ours (app/veeam/Dockerfile); the build context is the upstream project root
  docker build -q -f "$DIR/app/veeam/Dockerfile" -t "local/veeam-vbr-mcp:$VEEAM_MCP_COMMIT" /opt/veeam-mcp/source/servers/vbr-mcp >/dev/null
  install -d -m 0755 /etc/veeam-mcp
  install -m 0644 "$( [ -s "$FILES/vbr-ca.crt" ] && echo "$FILES/vbr-ca.crt" || echo "$FILES/ca.crt")" /etc/veeam-mcp/ca.pem
  install -m 0644 "$DIR/app/veeam/$( [ "${VEEAM_MODE:-full}" = readonly ] && echo serve-readonly.py || echo serve.py)" /etc/veeam-mcp/serve.py
  { echo "VBR_BASE_URL=$VBR_BASE_URL"; echo "VBR_USERNAME=$VBR_USERNAME"; echo "VBR_PASSWORD=$VBR_PASSWORD"
    echo "VBR_VERIFY_TLS=${VBR_VERIFY_TLS:-true}"; echo "VBR_API_VERSION=$VBR_API_VERSION"; echo "SSL_CERT_FILE=/etc/veeam-mcp/ca.pem"
    echo "MCP_ENABLED=true"; printf 'MCP_TOKENS={"%s": "open-webui"}\n' "$VEEAM_MCP_TOKEN"; } | put /etc/veeam-mcp/runtime.env 0600 root:root
  docker rm -f veeam-vbr-mcp >/dev/null 2>&1 || true
  unit veeam-vbr-mcp.service; systemctl enable veeam-vbr-mcp >/dev/null 2>&1; systemctl restart veeam-vbr-mcp
  wait_http http://127.0.0.1:8794/mcp 30 || die "veeam-vbr-mcp did not answer (journalctl -u veeam-vbr-mcp)"
  log "veeam done"
}

s_clickhouse() {
  on ENABLE_CLICKHOUSE || { log "clickhouse: disabled"; return 0; }
  step "mcp-clickhouse v$CLICKHOUSE_MCP_VERSION -> $CLICKHOUSE_HOST:$CLICKHOUSE_PORT"
  git_at https://github.com/ClickHouse/mcp-clickhouse.git /opt/mcp-clickhouse/src "v$CLICKHOUSE_MCP_VERSION"
  docker build -q -t "local/mcp-clickhouse:$CLICKHOUSE_MCP_VERSION" /opt/mcp-clickhouse/src >/dev/null
  install -d -m 0755 /etc/mcp-clickhouse
  { echo "CLICKHOUSE_PASSWORD=$CLICKHOUSE_PASSWORD"; echo "CLICKHOUSE_MCP_AUTH_TOKEN=$CLICKHOUSE_MCP_TOKEN"; } \
    | put /etc/mcp-clickhouse/lake-mcp.env 0600 root:root
  unit mcp-clickhouse.service; systemctl enable mcp-clickhouse >/dev/null 2>&1; systemctl restart mcp-clickhouse
  wait_http http://127.0.0.1:8000/mcp 30 || die "mcp-clickhouse did not answer (journalctl -u mcp-clickhouse)"
  log "clickhouse done"
}

s_kokoro() {
  on ENABLE_KOKORO || { log "kokoro: disabled"; return 0; }
  step "kokoro TTS ${KOKORO_COMMIT:0:7} (GPU=$KOKORO_USE_GPU)"
  sysuser kokoro /opt/kokoro; install -d -m 0750 -o kokoro -g kokoro /opt/kokoro
  git_at https://github.com/remsky/Kokoro-FastAPI.git /opt/kokoro/app "$KOKORO_COMMIT"
  chown -R kokoro:kokoro /opt/kokoro
  local extra=cpu; [ "$KOKORO_USE_GPU" = true ] && extra=gpu
  sudo -u kokoro -H bash -ec "
    cd /opt/kokoro
    [ -x uvenv/bin/uv ] || { python3 -m venv uvenv; uvenv/bin/pip install -q uv; }
    cd app
    [ -x .venv/bin/python ] || ../uvenv/bin/uv venv -q --python /usr/bin/python3.12 .venv
    ../uvenv/bin/uv pip install -q --python .venv/bin/python -e '.[$extra]'
    [ -s api/src/models/v1_0/kokoro-v1_0.pth ] || .venv/bin/python docker/scripts/download_model.py --output api/src/models/v1_0"
  unit kokoro-tts.service; systemctl enable kokoro-tts >/dev/null 2>&1; systemctl restart kokoro-tts
  wait_http http://127.0.0.1:8880/v1/models 90 || die "kokoro did not answer (journalctl -u kokoro-tts)"
  log "kokoro done"
}

s_parakeet() {
  on ENABLE_PARAKEET || { log "parakeet: disabled"; return 0; }
  step "parakeet STT"
  sysuser parakeet /opt/parakeet; install -d -m 0750 -o parakeet -g parakeet /opt/parakeet
  install -m 0644 -o parakeet -g parakeet "$DIR"/app/parakeet/{parakeet_stt.py,requirements.in,requirements.lock,fetch_parakeet_model.py,model.sha256} /opt/parakeet/
  sudo -u parakeet -H bash -ec "
    cd /opt/parakeet
    [ -x venv/bin/python ] || python3 -m venv venv
    venv/bin/pip install -q --require-hashes -r requirements.lock
    venv/bin/python fetch_parakeet_model.py >/dev/null
    cd model && sha256sum -c --quiet ../model.sha256"
  unit parakeet-stt.service; systemctl enable parakeet-stt >/dev/null 2>&1; systemctl restart parakeet-stt
  wait_http http://127.0.0.1:8881/v1/models 90 || die "parakeet did not answer (journalctl -u parakeet-stt)"
  log "parakeet done"
}

s_luna() {
  on ENABLE_LUNA_VIDEO || { log "luna video shim: disabled"; return 0; }
  step "video shim -> $COMFY_URL"
  sysuser luna-video
  install -d -m 0755 /opt/luna-video; install -m 0644 "$DIR"/app/luna-video/* /opt/luna-video/
  install -d -m 0750 -g luna-video /etc/luna-video
  printf '%s\n' "$LUNA_VIDEO_KEY" | put /etc/luna-video/key 0640 root:luna-video
  { echo "COMFY_URL=$COMFY_URL"; echo "MODEL_ID=${LUNA_MODEL_ID:-ltx-2.5-luna}"; echo "WF_DIR=/opt/luna-video"
    echo "KEY_FILE=/etc/luna-video/key"; echo "PORT=8795"; echo "WAKE_MACS=${LUNA_WAKE_MACS:-}"; echo "WAKE_IPS=${LUNA_WAKE_IPS:-}"
    echo "MAX_SECONDS=${LUNA_MAX_SECONDS:-10}"; echo "DEFAULT_SIZE=${LUNA_DEFAULT_SIZE:-1280x704}"; } | put /etc/luna-video/env 0640 root:luna-video
  unit luna-video-shim.service; systemctl enable luna-video-shim >/dev/null 2>&1; systemctl restart luna-video-shim
  wait_http http://127.0.0.1:8795/ 15 || die "video shim did not answer (journalctl -u luna-video-shim)"
  log "luna video shim done"
}

s_terminals() {
  if on ENABLE_CODING_TERMINAL; then
    step "coding terminal (open-terminal $OPEN_TERMINAL_VERSION)"
    local ctx; ctx=$(mktemp -d); cp "$DIR"/app/terminals/coding/* "$ctx/"
    sed -i "s/open-terminal==[0-9.]*/open-terminal==$OPEN_TERMINAL_VERSION/" "$ctx/Dockerfile"
    docker build -q --build-arg "BASE_IMAGE=$TERMINAL_BASE_IMAGE" -t "openwebui-coding-terminal:$OPEN_TERMINAL_VERSION" "$ctx" >/dev/null; rm -rf "$ctx"
    install -d -m 0755 /etc/openwebui-coding-terminal
    printf '%s' "$CODING_TERMINAL_KEY" | put /etc/openwebui-coding-terminal/api-key 0440 root:10001
    unit openwebui-coding-terminal.service openwebui-coding-terminal-proxy.service openwebui-coding-terminal-proxy.socket
    systemctl enable openwebui-coding-terminal openwebui-coding-terminal-proxy.socket >/dev/null 2>&1
    systemctl restart openwebui-coding-terminal openwebui-coding-terminal-proxy.socket
    log "coding terminal done"
  else log "coding terminal: disabled"; fi
  if on ENABLE_ANTIGRAVITY; then
    step "antigravity terminal (agy $AGY_VERSION)"
    local ctx; ctx=$(mktemp -d); cp -a "$DIR"/app/terminals/antigravity/. "$ctx/"
    sed -i "s/^FROM openwebui-coding-terminal:.*/FROM openwebui-coding-terminal:$OPEN_TERMINAL_VERSION/" "$ctx/Dockerfile"
    curl -fsSL "$AGY_URL" -o "$ctx/agy.tgz"
    echo "$AGY_SHA512  $ctx/agy.tgz" | sha512sum -c --quiet || die "Antigravity CLI download does not match AGY_SHA512"
    # the archive holds one executable, "antigravity" (older releases: "agy"); the image installs it as /usr/local/bin/agy
    mkdir "$ctx/x"; tar -xzf "$ctx/agy.tgz" -C "$ctx/x"; rm -f "$ctx/agy.tgz"; local b
    b=$(find "$ctx/x" -maxdepth 3 -type f \( -name antigravity -o -name agy \) -perm -u+x | head -1)
    [ -n "$b" ] || die "no antigravity/agy executable in the Antigravity CLI archive"; mv "$b" "$ctx/agy"; rm -rf "$ctx/x"
    docker build -q -t "openwebui-antigravity:$AGY_VERSION" "$ctx" >/dev/null; rm -rf "$ctx"
    install -d -m 0755 /opt/openwebui-antigravity /etc/openwebui-antigravity
    install -m 0644 "$DIR/app/terminals/antigravity/google-proxy.py" /opt/openwebui-antigravity/google-proxy.py
    printf '%s' "$ANTIGRAVITY_TERMINAL_KEY" | put /etc/openwebui-antigravity/api-key 0440 root:10001
    printf '%s' "$ANTIGRAVITY_KEYRING_PASSPHRASE" | put /etc/openwebui-antigravity/keyring-passphrase 0440 root:10001
    unit openwebui-antigravity-egress.service openwebui-antigravity-egress.socket openwebui-antigravity.service \
         openwebui-antigravity-proxy.service openwebui-antigravity-proxy.socket
    systemctl enable openwebui-antigravity-egress.socket openwebui-antigravity openwebui-antigravity-proxy.socket >/dev/null 2>&1
    systemctl restart openwebui-antigravity-egress.socket openwebui-antigravity openwebui-antigravity-proxy.socket
    log "antigravity done - Google sign-in is manual, once (README section 5)"
  else log "antigravity terminal: disabled"; fi
}

s_ops() {
  on ENABLE_OPS_BROKER || { log "ops broker: disabled"; return 0; }
  step "Systems Admin broker + private sshd + relay endpoint"
  sysuser owui-ops-broker /var/lib/openwebui-ops-broker; sysuser owui-ops-file /
  # sshd runs ForceCommand through the login shell: the diagnostics account needs a real one (no password, key only)
  id -u owui-ops-diag >/dev/null 2>&1 || useradd --system --home-dir / --shell /bin/sh owui-ops-diag
  id -u owui-ops-relay >/dev/null 2>&1 || useradd --system --home-dir /nonexistent --shell /bin/sh owui-ops-relay
  install -d -m 0750 -o owui-ops-broker -g owui-ops-broker /var/lib/openwebui-ops-broker
  install -d -m 0755 /usr/local/libexec /srv/openwebui-workspace /etc/openwebui-ops /etc/ssh/openwebui-ops /etc/ssh/authorized_keys.d /opt/openwebui-ops
  install -d -m 0775 -o root -g owui-ops-broker /srv/openwebui-workspace/incoming /srv/openwebui-workspace/outgoing
  install -d -m 0755 /srv/openwebui-ops-remote; install -d -m 0770 -o owui-ops-file -g owui-ops-file /srv/openwebui-ops-remote/staging
  install -d -m 0750 -o root -g owui-ops-relay /srv/owui-ops-relay /srv/owui-ops-relay/run
  install -m 0644 "$DIR/app/ops/broker.py" "$DIR/app/ops/diagnostics.py" /opt/openwebui-ops/
  install -m 0755 "$DIR/app/ops/owui-ops-bridge.py" /usr/local/libexec/owui-ops-bridge.py
  # broker keys (generated here, never leave the host) and the local sshd's host key
  local k; for k in diagnostic transfer; do
    [ -s "/var/lib/openwebui-ops-broker/$k" ] || ssh-keygen -q -t ed25519 -N '' -C "openwebui-ops-$k" -f "/var/lib/openwebui-ops-broker/$k"; done
  [ -n "${OPS_SONAR_TARGET:-}" ]   && { [ -s /var/lib/openwebui-ops-broker/sonarqube-diagnostics ] || ssh-keygen -q -t ed25519 -N '' -C openwebui-ops-sonarqube -f /var/lib/openwebui-ops-broker/sonarqube-diagnostics; }
  [ -n "${OPS_GRAYLOG_TARGET:-}" ] && { [ -s /var/lib/openwebui-ops-broker/graylog-diagnostics ] || ssh-keygen -q -t ed25519 -N '' -C openwebui-ops-graylog -f /var/lib/openwebui-ops-broker/graylog-diagnostics; }
  [ -s /etc/ssh/ssh_host_ed25519_key ] || ssh-keygen -A
  printf '[127.0.0.1]:22270 %s\n' "$(cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub)" | put /var/lib/openwebui-ops-broker/known_hosts 0644 owui-ops-broker:owui-ops-broker
  [ -n "${OPS_SONAR_TARGET:-}" ]   && ssh-keyscan -t ed25519 "${OPS_SONAR_TARGET#*@}" 2>/dev/null | put /var/lib/openwebui-ops-broker/sonarqube-known-hosts 0644 owui-ops-broker:owui-ops-broker
  [ -n "${OPS_GRAYLOG_TARGET:-}" ] && ssh-keyscan -t ed25519 "${OPS_GRAYLOG_TARGET#*@}" 2>/dev/null | put /var/lib/openwebui-ops-broker/graylog-known-hosts 0644 owui-ops-broker:owui-ops-broker
  chown owui-ops-broker:owui-ops-broker /var/lib/openwebui-ops-broker/*
  chmod 0600 /var/lib/openwebui-ops-broker/diagnostic /var/lib/openwebui-ops-broker/transfer
  printf 'restrict %s\n' "$(cut -d' ' -f1,2 /var/lib/openwebui-ops-broker/diagnostic.pub) openwebui-ops-diagnostic" | put /etc/ssh/openwebui-ops/owui-ops-diag 0644 root:root
  printf 'restrict %s\n' "$(cut -d' ' -f1,2 /var/lib/openwebui-ops-broker/transfer.pub) openwebui-ops-transfer" | put /etc/ssh/openwebui-ops/owui-ops-file 0644 root:root
  cat > /etc/ssh/openwebui-ops/sshd_config <<'EOF'
Port 22270
ListenAddress 127.0.0.1
AddressFamily inet
PidFile /run/openwebui-ops-sshd.pid
HostKey /etc/ssh/ssh_host_ed25519_key
AuthorizedKeysFile /etc/ssh/openwebui-ops/%u
AllowUsers owui-ops-diag owui-ops-file
AuthenticationMethods publickey
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
PermitUserEnvironment no
PermitTTY no
DisableForwarding yes
UsePAM yes
Subsystem sftp internal-sftp
Match User owui-ops-diag
    ForceCommand /usr/bin/python3 /opt/openwebui-ops/diagnostics.py
Match User owui-ops-file
    ChrootDirectory /srv/openwebui-ops-remote
    ForceCommand internal-sftp -d /staging
EOF
  python3 -c 'import json,os
w=lambda k: os.environ.get(k,"").split()
print(json.dumps({"local_names": w("OPS_LOCAL_NAMES") + [os.environ["TOOLHOST_FQDN"], os.environ["TOOLHOST_IP"]],
  "sonar_target": os.environ.get("OPS_SONAR_TARGET",""), "sonar_names": w("OPS_SONAR_NAMES") + [os.environ.get("OPS_SONAR_TARGET","").partition("@")[2]],
  "graylog_target": os.environ.get("OPS_GRAYLOG_TARGET",""), "graylog_names": w("OPS_GRAYLOG_NAMES") + [os.environ.get("OPS_GRAYLOG_TARGET","").partition("@")[2]]}, indent=1))' \
    | put /etc/openwebui-ops/broker.json 0644 root:root
  # relay endpoint: each Open WebUI web's relay key may run ONE thing, the bridge to the broker socket
  cat > /etc/ssh/sshd_config.d/61-owui-ops-relay.conf <<'EOF'
# Open WebUI ops relay: no forwarding of any kind; the session's stdio is piped to the broker socket by ForceCommand.
Match User owui-ops-relay
    AuthorizedKeysFile /etc/ssh/authorized_keys.d/%u
    AuthenticationMethods publickey
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    PermitTTY no
    DisableForwarding yes
    PermitTunnel no
    PermitUserRC no
    ForceCommand /usr/bin/python3 -I /usr/local/libexec/owui-ops-bridge.py
EOF
  if [ -s "$FILES/ops-relay.keys" ]; then
    local ip type key rest
    while read -r ip type key rest || [ -n "$ip" ]; do
      case "$ip" in ''|'#'*) continue;; esac
      [[ "$ip" =~ ^[0-9.]+$ && "$type" =~ ^(ecdsa-sha2-nistp(256|384|521)|ssh-ed25519|ssh-rsa)$ && "$key" =~ ^[A-Za-z0-9+/=]+$ ]] \
        || die "files/ops-relay.keys: each line is '<web ip> <key type> <base64 key> [comment]'"
      printf 'restrict,from="%s",command="/usr/bin/python3 -I /usr/local/libexec/owui-ops-bridge.py" %s %s owui-ops-relay@%s\n' "$ip" "$type" "$key" "$ip"
    done < "$FILES/ops-relay.keys" | put /etc/ssh/authorized_keys.d/owui-ops-relay 0644 root:root
  else
    log "files/ops-relay.keys missing: no Open WebUI web can reach the broker yet (README section 4.3)"
  fi
  sshd -t && systemctl reload ssh
  unit openwebui-ops-sshd.service openwebui-ops-broker.service openwebui-ops-broker.socket
  systemctl enable openwebui-ops-sshd openwebui-ops-broker.socket >/dev/null 2>&1
  systemctl restart openwebui-ops-sshd openwebui-ops-broker.socket
  local o; o=$(printf '{"action":"diagnostic","host":"%s","check":"uptime"}\n' "${OPS_LOCAL_NAMES%% *}" \
      | sudo -u owui-ops-relay python3 -I /usr/local/libexec/owui-ops-bridge.py)
  grep -q '"exit_code": 0' <<< "$o" || die "broker self-test failed: $o"
  log "ops broker done (self-test through the relay bridge: uptime OK)"
  [ -n "${OPS_SONAR_TARGET:-}" ] && log "authorize on ${OPS_SONAR_TARGET#*@} for ${OPS_SONAR_TARGET%@*}: $(cat /var/lib/openwebui-ops-broker/sonarqube-diagnostics.pub)"
  [ -n "${OPS_GRAYLOG_TARGET:-}" ] && log "authorize on ${OPS_GRAYLOG_TARGET#*@} for ${OPS_GRAYLOG_TARGET%@*}: $(cat /var/lib/openwebui-ops-broker/graylog-diagnostics.pub)"
  return 0
}

s_exporter() {
  on ENABLE_EXPORTER || { log "exporter: disabled"; return 0; }
  step "GPU / Ollama exporter :9835"
  install -d -m 0755 /opt/gb10-ai-exporter
  install -m 0755 "$DIR/app/exporter/gb10_ai_exporter.py" "$DIR/app/exporter/gb10-ai-exporter-watchdog.sh" /opt/gb10-ai-exporter/
  printf '# written by install.sh\nEXPORTER_OLLAMA_UNIT=ollama.service\n' | put /etc/default/gb10-ai-exporter 0644 root:root
  unit gb10-ai-exporter.service gb10-ai-exporter-watchdog.service gb10-ai-exporter-watchdog.timer
  systemctl enable gb10-ai-exporter gb10-ai-exporter-watchdog.timer >/dev/null 2>&1
  systemctl restart gb10-ai-exporter gb10-ai-exporter-watchdog.timer
  wait_http http://127.0.0.1:9835/metrics 45 || die "exporter did not answer on :9835"
  log "exporter done"
}

s_firewall() {
  [ "$FIREWALL" = ufw ] || { log "firewall: left alone (FIREWALL=none)"; return 0; }
  step "firewall (ufw)"
  ufw --force reset >/dev/null
  ufw default deny incoming >/dev/null; ufw default allow outgoing >/dev/null
  local ip
  if [ "$SSH_ALLOW" = any ]; then ufw allow 22/tcp >/dev/null; else for ip in $SSH_ALLOW; do ufw allow from "$ip" to any port 22 proto tcp >/dev/null; done; fi
  for ip in $WEB_IPS; do ufw allow from "$ip" to any port 22 proto tcp comment 'ops relay' >/dev/null; done
  for ip in $WEB_IPS $MONITOR_IPS; do ufw allow from "$ip" to "$TOOLHOST_IP" port "$INGRESS_PORT" proto tcp >/dev/null; done
  if on ENABLE_EXPORTER; then for ip in $MONITOR_IPS; do ufw allow from "$ip" to any port 9835 proto tcp >/dev/null; done; fi
  ufw --force enable >/dev/null
  log "firewall done: $(ufw status | grep -c ALLOW) allow rules"
}

s_verify() {
  step "verify through https://$TOOLHOST_FQDN:$INGRESS_PORT (real certificate, files/ca.crt)"
  local bad=0
  chk() { local name=$1 path=$2 want=$3 got; got=$(ingress "$path")
          if grep -qw "$got" <<< "$want"; then printf '    OK   %-22s %s -> %s\n' "$name" "$path" "$got" >&2
          else printf '    FAIL %-22s %s -> %s (want %s)\n' "$name" "$path" "$got" "$want" >&2; bad=1; fi; }
  chk healthz /healthz 200
  chk ollama /ollama/api/version 200
  on ENABLE_WAZUH       && chk "wazuh (no bearer)" /wazuh/openapi.json "200 401"
  if on ENABLE_WAZUH; then   # one authenticated call: proves the bearer, the Wazuh account, the pinned cert and its firewall
    local w; w=$(curl -s --max-time 30 --cacert "$FILES/ca.crt" --resolve "$TOOLHOST_FQDN:$INGRESS_PORT:$TOOLHOST_IP" \
                -H @<(printf 'Authorization: Bearer %s\n' "$WAZUH_BRIDGE_TOKEN") "https://$TOOLHOST_FQDN:$INGRESS_PORT/wazuh/agents/status" || true)
    if grep -q '"connection"' <<< "$w"; then printf '    OK   %-22s %s\n' "wazuh backend" "agents/status answered" >&2
    else printf '    FAIL %-22s %s\n' "wazuh backend" "${w:0:120} (Wazuh API firewall must allow TOOLHOST_IP; cert in files/wazuh-api.crt)" >&2; bad=1; fi
  fi
  on ENABLE_VEEAM       && chk "veeam (no bearer)" /veeam/mcp 401
  on ENABLE_CLICKHOUSE  && chk "clickhouse (no bearer)" /clickhouse/mcp 401
  on ENABLE_KOKORO      && chk kokoro /kokoro/v1/models 200
  on ENABLE_PARAKEET    && chk parakeet /parakeet/v1/models 200
  on ENABLE_LUNA_VIDEO  && chk "video (no bearer)" /luna-video/v1/models "401"
  on ENABLE_CODING_TERMINAL && chk "coding (no key)" /term/coding/openapi.json "200 401 403"
  on ENABLE_ANTIGRAVITY && chk "antigravity (no key)" /term/antigravity/openapi.json "200 401 403"
  on ENABLE_EXPORTER    && { [ "$(code_of http://127.0.0.1:9835/metrics)" = 200 ] && log "exporter :9835 OK" || { log "exporter :9835 FAIL"; bad=1; }; }
  if gpu_present && nvidia-smi >/dev/null 2>&1; then log "GPUs: $(nvidia-smi -L | paste -sd'; ')"; else log "GPUs: none in use (CPU)"; fi
  [ $bad = 0 ] || die "verify found failures (above)"
  log "verify: every enabled service answers through the TLS ingress"
}

status() {
  local u
  for u in ollama nginx openwebui-wazuh-bridge veeam-vbr-mcp mcp-clickhouse kokoro-tts parakeet-stt luna-video-shim \
           openwebui-coding-terminal openwebui-antigravity openwebui-ops-sshd openwebui-ops-broker.socket gb10-ai-exporter; do
    systemctl list-unit-files "$u*" >/dev/null 2>&1 && printf '    %-32s %s\n' "$u" "$(systemctl is-active "$u" 2>/dev/null)" >&2
  done
  nvidia-smi -L 2>/dev/null | sed 's/^/    /' >&2 || true
}

cmd=${1:-}; [ $# -gt 0 ] && shift
case "$cmd" in
  check)  inputs; log "inputs OK" ;;
  all)    inputs; for s in $STEPS; do "s_$s"; done; log "ALL DONE" ;;
  status) status ;;
  ''|-h|--help|help) sed -n '2,13p' "$0" ;;
  *)      inputs; for s in "$cmd" "$@"; do grep -qw "$s" <<< "$STEPS" || die "unknown step '$s' (./install.sh help)"; "s_$s"; done ;;
esac
