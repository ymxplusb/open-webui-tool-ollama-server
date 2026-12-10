# Open WebUI tool + Ollama server

One Ubuntu 24.04 VM (built for **2x NVIDIA L4** passed through from VMware ESXi) that runs everything an
[Open WebUI](https://github.com/open-webui/open-webui) deployment calls besides itself:

| Service | What Open WebUI uses it for | URL Open WebUI is given |
|---|---|---|
| **Ollama** | local models | `https://TOOLHOST_FQDN:8443/ollama` |
| **Kokoro-82M** | text-to-speech (OpenAI-compatible) | `https://TOOLHOST_FQDN:8443/kokoro/v1` |
| **Parakeet TDT 0.6B v3** | speech-to-text (OpenAI-compatible) | `https://TOOLHOST_FQDN:8443/parakeet/v1` |
| **Wazuh bridge** | tool server (OpenAPI + MCP) for the Wazuh manager API | `https://TOOLHOST_FQDN:8443/wazuh` |
| **Veeam VBR MCP** | MCP tool server for Veeam Backup & Replication | `https://TOOLHOST_FQDN:8443/veeam/mcp` |
| **ClickHouse MCP** | MCP tool server, read-only SQL on a ClickHouse lake | `https://TOOLHOST_FQDN:8443/clickhouse/mcp` |
| **Video shim** | OpenAI Videos API in front of a ComfyUI LTX video model | `https://TOOLHOST_FQDN:8443/luna-video` |
| **Coding terminal** | Open WebUI terminal (isolated container, no network) | `https://TOOLHOST_FQDN:8443/term/coding` |
| **Antigravity terminal** | Open WebUI terminal with the Google Antigravity CLI | `https://TOOLHOST_FQDN:8443/term/antigravity` |
| **Systems Admin broker** | the "Systems Admin (SSH)" workspace tool, through the Open WebUI ops relay | SSH relay (section 4.3) |
| **GPU / Ollama exporter** | Prometheus metrics, `:9835` | for your monitoring |

Everything listens on `127.0.0.1` behind **one nginx TLS listener** (`:8443`) that only your Open WebUI web hosts may
use. Services run as systemd units, each under its own account; the four that are containers by design (Veeam MCP,
ClickHouse MCP and the two terminals) run in Docker. One variables file and one secrets file drive all of it.

MCP servers that live **inside other products** (GitLab, SonarQube, Grafana, Graylog, OpenProject, Home Assistant,
Cloudflare, ...) are not installed here; see [section 6](#6-mcp-servers-that-live-elsewhere).

## Contents

1. [What you need](#1-what-you-need)
2. [Files to complete before you run anything](#2-files-to-complete-before-you-run-anything)
3. [Install, step by step](#3-install-step-by-step)
4. [Connect Open WebUI](#4-connect-open-webui)
5. [Check it, and day-to-day](#5-check-it-and-day-to-day)
6. [MCP servers that live elsewhere](#6-mcp-servers-that-live-elsewhere)
7. [Certificates: where they go and who trusts what](#7-certificates-where-they-go-and-who-trusts-what)

---

## 1. What you need

| Item | Detail |
|---|---|
| **VM** | Ubuntu Server 24.04, 16 vCPU, 64 GB RAM, 400 GB disk, one NIC with a static IP and a DNS name |
| **GPUs** | 2x NVIDIA L4 (any NVIDIA GPU with a current "server-open" driver works) in **PCI passthrough**. Ollama uses both; Kokoro and Parakeet share one (`SPEECH_GPU_INDEX`). Without a GPU everything still runs on CPU (slowly) |
| **VMware settings for passthrough** | EFI firmware, **all memory reserved**, `pciPassthru.use64bitMMIO=TRUE`, `pciPassthru.64bitMMIOSizeGB=128` (the L4 has a 32 GB BAR), then add both GPUs as PCI devices. The VM is pinned to the host that has the cards |
| **Certificate** | a server certificate for the VM's DNS name from your CA (section 2.3) |
| **Outbound access during install** | Ubuntu archive, `ollama.com`, `github.com`, `pypi.org`, `huggingface.co`, Docker Hub, `ghcr.io`; at run time each tool reaches its own backend (Wazuh, VBR, ClickHouse, ComfyUI) and the Antigravity terminal reaches Google |
| **Accounts on the backends** | a Wazuh API user, a VBR REST user, a read-only ClickHouse user (only for the tools you enable) |
| **Backends must allow this VM** | most backends filter callers by address. Add `TOOLHOST_IP` wherever the old tool host was allowed: the Wazuh manager's firewall for `:55000`, the ClickHouse user's `HOST IP` list (`ALTER USER mcp_ro HOST IP '<old>', '<TOOLHOST_IP>'`) and firewall, VBR's firewall for `:9419`, ComfyUI's host. A refused backend shows as `Wazuh API unavailable` or ClickHouse error 516 |

Building the VM with govc (example; adjust names):

```bash
govc vm.clone -vm Ubuntu_24.04_Server -host <gpu-esxi-host> -ds <datastore> -net '<portgroup>' -c 16 -m 65536 -on=false tools-1
govc vm.disk.change -vm tools-1 -disk.label "Hard disk 1" -size 400G
govc vm.change -vm tools-1 -mem.reservation 65536 -e pciPassthru.use64bitMMIO=TRUE -e pciPassthru.64bitMMIOSizeGB=128
govc device.pci.add -vm tools-1 <gpu-1-pci-id> <gpu-2-pci-id>      # ids: govc host.info -json ... pciPassthruInfo
```

## 2. Files to complete before you run anything

All of them live next to `install.sh`. Nothing else is edited.

| File | Start from | Holds |
|---|---|---|
| `toolhost.env` | `toolhost.env.example` | every setting: names, IPs, which tools are on, backend URLs, versions |
| `toolhost.secrets` | `toolhost.secrets.example` | passwords and bearer tokens. **root-owned, mode 0600** |
| `files/tls.crt`, `files/tls.key`, `files/ca.crt` | your CA | the server certificate + key, and the CA that issued it |
| `files/ops-relay.keys` | (section 4.3) | the Open WebUI webs' relay keys, one per line, optional |
| `files/wazuh-api.crt`, `files/vbr-ca.crt` | optional | the Wazuh API's own certificate / the CA of your VBR server, when not issued by `ca.crt` |

### 2.1 `toolhost.env`

Every line is `KEY=value` (no quotes, no spaces around `=`, comments on their own line). The example file explains
each value. The ones you must change:

| Value | Example | Meaning |
|---|---|---|
| `TOOLHOST_FQDN` | `tools.example.internal` | the DNS name Open WebUI uses; must be in the certificate |
| `TOOLHOST_IP` | `10.0.0.20` | this VM's address (nginx listens here) |
| `OPENWEBUI_URL` | `https://chat.example.internal` | the address users open Open WebUI on (terminal CORS) |
| `WEB_IPS` | `10.0.0.11 10.0.0.12` | **every** Open WebUI web host. Nothing else may call the tools |
| `MONITOR_IPS` | `10.0.0.30` | monitoring that may call `/healthz`, `/ollama/` and `:9835` |
| `ENABLE_*` | `true` / `false` | which tools to install |
| `WAZUH_API_URL`, `VBR_BASE_URL`, `CLICKHOUSE_HOST`, `COMFY_URL` | | the backends of the tools you enabled |
| `OLLAMA_MODELS`, `OLLAMA_PRELOAD` | `gemma4:e4b llama3.2` | models pulled at install / kept warm at boot |

Versions (`OLLAMA_VERSION`, `KOKORO_COMMIT`, `VEEAM_MCP_COMMIT`, `CLICKHOUSE_MCP_VERSION`, `OPEN_TERMINAL_VERSION`,
`AGY_*`, `NVIDIA_DRIVER`) are pinned in the example; change them deliberately.

### 2.2 `toolhost.secrets`

Fill only the lines for the tools you enabled. Tokens you choose yourself (`openssl rand -hex 32`); you will paste the
same value into Open WebUI's connection for that tool.

| Secret | Used by |
|---|---|
| `WAZUH_BRIDGE_TOKEN` (+ optional `WAZUH_EXTRA_TOKEN`), `WAZUH_USERNAME`, `WAZUH_PASSWORD` | Wazuh bridge: bearer it accepts; Wazuh API account |
| `VEEAM_MCP_TOKEN`, `VBR_USERNAME`, `VBR_PASSWORD` | Veeam MCP: bearer it accepts; VBR REST account |
| `CLICKHOUSE_MCP_TOKEN`, `CLICKHOUSE_PASSWORD` | ClickHouse MCP: bearer it accepts; password of `CLICKHOUSE_USER` |
| `LUNA_VIDEO_KEY` | video shim bearer |
| `CODING_TERMINAL_KEY`, `ANTIGRAVITY_TERMINAL_KEY`, `ANTIGRAVITY_KEYRING_PASSPHRASE` | terminal API keys; keyring that stores the Google sign-in |

### 2.3 `files/` - certificates

```bash
# on the tool host: the key never leaves it
sudo openssl req -new -newkey rsa:2048 -nodes -keyout files/tls.key \
  -subj "/CN=tools.example.internal" -addext "subjectAltName=DNS:tools.example.internal,IP:10.0.0.20" -out tools.csr
# have your CA sign tools.csr (server authentication), then:
cp tools.crt files/tls.crt          # the server certificate (append intermediates if your CA uses them)
cp your-root-ca.crt files/ca.crt    # the CA that issued it (PEM)
```

`./install.sh check` refuses to continue unless `tls.crt` covers `TOOLHOST_FQDN`, `tls.key` belongs to it and the
chain verifies against `ca.crt`.

### Checklist

- [ ] VM built, static IP, DNS A (+PTR) record for `TOOLHOST_FQDN`, GPUs visible (`lspci | grep -i nvidia`)
- [ ] `toolhost.env` filled in
- [ ] `toolhost.secrets` filled in, `chown root:root`, `chmod 600`
- [ ] `files/tls.crt`, `files/tls.key`, `files/ca.crt` in place

## 3. Install, step by step

```bash
# 1. get the code onto the VM (as your admin user)
sudo git clone https://github.com/ymxplusb/open-webui-tool-ollama-server.git /opt/owui-toolhost
cd /opt/owui-toolhost
# 2. put your files in place (section 2), then:
sudo cp toolhost.env.example toolhost.env && sudoedit toolhost.env
sudo cp toolhost.secrets.example toolhost.secrets && sudo chmod 600 toolhost.secrets && sudoedit toolhost.secrets
# 3. validate (changes nothing)
sudo ./install.sh check
# 4. install everything (30-60 min; Kokoro and Parakeet download ~10 GB of Python wheels and models)
sudo ./install.sh all
```

`all` runs these steps in order; each one can be run (and re-run) on its own, for example `sudo ./install.sh kokoro`:

| Step | Does |
|---|---|
| `base` | packages, Docker, your CA into the system trust store, the shared terminal group |
| `gpu` | NVIDIA "server-open" driver (`NVIDIA_DRIVER`) when a GPU is present; asks for a **reboot** if the module cannot load yet |
| `ollama` | Ollama `OLLAMA_VERSION`, its settings, pulls `OLLAMA_MODELS`, warm-up at boot, idle unload |
| `ingress` | nginx TLS listener with your certificate, allowlist = `WEB_IPS` |
| `wazuh` `veeam` `clickhouse` `kokoro` `parakeet` `luna` `terminals` `ops` `exporter` | one tool each (skipped when its `ENABLE_*` is false) |
| `firewall` | ufw: SSH (`SSH_ALLOW` + the webs, for the ops relay), `:8443` from `WEB_IPS` + `MONITOR_IPS`, `:9835` from `MONITOR_IPS` |
| `verify` | calls every enabled service **through the TLS ingress with your CA** and prints OK/FAIL |

**Host firewall:** if your Ubuntu image ships with ufw already on (SSH only), the tools are unreachable from Open
WebUI until the `firewall` step has run; `all` runs it before `verify`.

**Wazuh's API certificate:** a stock Wazuh manager presents its own self-signed certificate (CN `wazuh.com`). Save it
as `files/wazuh-api.crt` (`openssl s_client -connect <wazuh>:55000 </dev/null | openssl x509 > files/wazuh-api.crt`,
then compare its fingerprint with the one on the manager) so the bridge pins it.

**The GPU step usually stops for a reboot (exit code 3).** Ubuntu ships the NVIDIA module prebuilt only for recent
kernels, so on a VM cloned from an older template the step installs the current kernel with the matching module and
stops the run. That is deliberate: continuing would let Ollama's own installer find an NVIDIA card with no working
driver and add NVIDIA's `cuda-drivers` on top. `sudo reboot`, then `sudo ./install.sh all` again.

**No GPUs yet?** (still in the server this host replaces) `tests/gpu-sim/` simulates them from a capture of that
server, runs the real GPU path here (driver packages resolved by apt, the reboot stop, CUDA builds, units, exporter)
and compares the result with the old server. See [tests/gpu-sim/README.md](tests/gpu-sim/README.md).

## 4. Connect Open WebUI

In Open WebUI as an admin. Every URL uses `https://TOOLHOST_FQDN:8443`; Open WebUI must trust `files/ca.crt` (with the
[Docker HA installer](https://github.com/ymxplusb/open-webui-docker-ha) that is its `files/ca.crt`).

### 4.1 Models and audio

| Where | Setting |
|---|---|
| Admin > Settings > Connections > Ollama | `https://TOOLHOST_FQDN:8443/ollama` |
| Admin > Settings > Audio | TTS engine OpenAI, URL `.../kokoro/v1`, any key, voice e.g. `af_heart`; STT engine OpenAI, URL `.../parakeet/v1`, any key |
| Admin > Settings > Images / Video | OpenAI-compatible video at `.../luna-video`, key = `LUNA_VIDEO_KEY` |

### 4.2 Tool servers and terminals

| Admin > Settings > External Tools | Type | URL | Auth |
|---|---|---|---|
| Wazuh | OpenAPI | `.../wazuh` | Bearer `WAZUH_BRIDGE_TOKEN` |
| Veeam | MCP (streamable HTTP) | `.../veeam/mcp` | Bearer `VEEAM_MCP_TOKEN` |
| ClickHouse | MCP (streamable HTTP) | `.../clickhouse/mcp` | Bearer `CLICKHOUSE_MCP_TOKEN` |

| Admin > Settings > Terminals | URL | Key |
|---|---|---|
| Coding Workspace | `.../term/coding` (path `/openapi.json`) | `CODING_TERMINAL_KEY` |
| Antigravity Workspace | `.../term/antigravity` | `ANTIGRAVITY_TERMINAL_KEY` |

The Antigravity CLI needs one manual Google sign-in: open the Antigravity terminal in Open WebUI and run
`antigravity-signin`, then follow the link.

### 4.3 Systems Admin (SSH) tool - the ops relay

Each Open WebUI web runs a small relay that turns the tool's local socket into one SSH session to this host
(`owui-ops-relay@TOOLHOST_FQDN`), where a forced command passes it to the broker. On **each web**, make a key and get
its public half; on this host, list them in `files/ops-relay.keys`, one line per web:

```
10.0.0.11 ecdsa-sha2-nistp384 AAAA... web-a
10.0.0.12 ecdsa-sha2-nistp384 AAAA... web-b
```

`sudo ./install.sh ops` turns each line into `restrict,from="<ip>",command="<bridge>" <key>`. The webs point their
relay at `owui-ops-relay@TOOLHOST_FQDN` with this host's SSH host key in their `known_hosts`. The broker answers for
the names in `OPS_LOCAL_NAMES` (status, logs, disk/memory/uptime and a small file workspace on this host) and,
optionally, for a SonarQube and a Graylog host (`OPS_SONAR_TARGET`, `OPS_GRAYLOG_TARGET`): `install.sh ops` prints the
public keys to authorize there under a forced command of your choosing.

## 5. Check it, and day-to-day

```bash
sudo ./install.sh verify      # every enabled service through the TLS ingress
sudo ./install.sh status      # unit states + GPUs
```

| Task | How |
|---|---|
| Change a setting | edit `toolhost.env`, re-run that tool's step (`ingress` for `WEB_IPS`) |
| New Open WebUI web | add its IP to `WEB_IPS` (`ingress`, `firewall`) and its relay key to `files/ops-relay.keys` (`ops`) |
| Renew the certificate | replace `files/tls.crt` + `files/tls.key`, `sudo ./install.sh ingress` |
| Rotate a token | change it in `toolhost.secrets`, re-run that tool's step, update the Open WebUI connection |
| Upgrade Ollama / a tool | change its version in `toolhost.env`, re-run its step |
| Logs | `journalctl -u ollama` (or `kokoro-tts`, `parakeet-stt`, `openwebui-wazuh-bridge`, `veeam-vbr-mcp`, `mcp-clickhouse`, `luna-video-shim`, `openwebui-coding-terminal`, `openwebui-antigravity`, `openwebui-ops-broker`, `gb10-ai-exporter`); nginx: `/var/log/nginx/owui-toolhost.*.log` |
| GPU use | `nvidia-smi`; metrics on `:9835/metrics` |

## 6. MCP servers that live elsewhere

Open WebUI usually also connects to MCP servers that are **part of another product**. They are not installed here;
turn the feature on in that product and add the connection in Open WebUI. **Every one of them must allow all your
Open WebUI web IPs** if it filters by source address.

| MCP | Where it comes from | Open WebUI connection |
|---|---|---|
| GitLab | built into GitLab (`/api/v4/mcp`) | MCP, Bearer = a GitLab personal access token |
| SonarQube | `sonarqube-mcp-server` on the SonarQube host behind its web server (`/mcp`, `/mcp-rw`) | MCP, Bearer = a SonarQube user token |
| Grafana | `mcp-grafana` on the Grafana host behind its web server (`/mcp`, `/mcp-rw`) | MCP, Bearer + Grafana service-account token header |
| Graylog | built into Graylog (`/api/mcp`) | MCP, Authorization header with a Graylog token |
| OpenProject | built into OpenProject (`/mcp`) | MCP, Bearer = API token |
| Home Assistant | "Model Context Protocol Server" integration (`/api/mcp`) | MCP, Bearer = long-lived token |
| Cloudflare Docs / Cloudflare API | `docs.mcp.cloudflare.com/mcp`, `mcp.cloudflare.com/mcp` (SaaS) | MCP; API needs a Cloudflare API token |
| Higgsfield | `mcp.higgsfield.ai/mcp` (SaaS) | MCP, OAuth 2.1 per user |
| Your own applications | whatever MCP endpoint they publish | as that application documents |

Not included on purpose: Kali, Ghidra and JADX bridges (security tooling that belongs on its own VMs).

## 7. Certificates: where they go and who trusts what

| Connection | Server presents | Client trusts it because |
|---|---|---|
| Open WebUI web -> this host `:8443` | `files/tls.crt` (nginx, `/etc/nginx/ssl/toolhost.crt`) | Open WebUI has your CA (`files/ca.crt` of the web installer) |
| this host -> Wazuh API | Wazuh's certificate | `files/wazuh-api.crt` (pinned) or `files/ca.crt` -> `/etc/wazuh-bridge/server.crt` |
| this host -> VBR REST | VBR's certificate | `files/vbr-ca.crt` or `files/ca.crt` -> `/etc/veeam-mcp/ca.pem` (mounted into the container) |
| this host -> ClickHouse HTTPS | ClickHouse's certificate | `files/ca.crt` -> `/usr/local/share/ca-certificates/owui-toolhost-ca.crt` (mounted into the container) |
| anything else on this host -> internal HTTPS | that server's certificate | `files/ca.crt` is in the system trust store (`update-ca-certificates`) |
| everything behind nginx | plain HTTP on `127.0.0.1` only | never leaves the VM |

## License

MIT - see [LICENSE](LICENSE). Kokoro-FastAPI, veeam-mcp-server, mcp-clickhouse, open-terminal, Ollama and the models
are fetched from their own projects at install time under their own licences.
