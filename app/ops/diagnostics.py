import base64
import itertools
import json
import os
from pathlib import Path
import subprocess

ROOTS = (Path("/srv/openwebui-workspace"), Path("/var/log"))
SERVICES = {"ollama", "nginx", "ssh", "kokoro-tts", "parakeet-stt", "luna-video-shim", "openwebui-wazuh-bridge",
            "veeam-vbr-mcp", "mcp-clickhouse", "openwebui-coding-terminal", "openwebui-antigravity"}
DIAGNOSTICS = {
    "uptime": ["/usr/bin/uptime"],
    "disk": ["/usr/bin/df", "-h", "/", "/srv/openwebui-workspace"],
    "memory": ["/usr/bin/free", "-h"],
    "processes": ["/usr/bin/ps", "-eo", "pid,user,comm,%cpu,%mem", "--sort=-%cpu"],
}

def output(command):
    result = subprocess.run(command, capture_output=True, timeout=10)
    return {"exit_code": result.returncode, "output": (result.stdout + result.stderr).decode(errors="replace")[:12000]}

def run(req):
    action = req["action"]
    if action == "list":
        path = Path(req["path"]).resolve(strict=True)
        if not any(path.is_relative_to(root) for root in ROOTS):
            raise ValueError("Directory must be under /srv/openwebui-workspace or /var/log")
        with os.scandir(path) as entries:
            return {"path": str(path), "entries": [
                {"name": e.name, "directory": e.is_dir(follow_symlinks=False), "symlink": e.is_symlink()}
                for e in itertools.islice(entries, 100)
            ]}
    if action == "diagnostic" and req["check"] in DIAGNOSTICS:
        return output(DIAGNOSTICS[req["check"]])
    if action in {"status", "logs"} and req["service"] in SERVICES:
        unit = req["service"] + ".service"
        if action == "status":
            return output(["/usr/bin/systemctl", "show", "--property=ActiveState,SubState,MainPID,ExecMainStatus", unit])
        lines = min(max(int(req["lines"]), 1), 100)
        return output(["/usr/bin/journalctl", "--no-pager", "--since=-24h", "-o", "short-iso", "-u", unit, "-n", str(lines)])
    raise ValueError("Unsupported diagnostic or service")

try:
    raw = os.environ.get("SSH_ORIGINAL_COMMAND", "")
    if len(raw) > 4096:
        raise ValueError("Request too long")
    reply = run(json.loads(base64.b64decode(raw, altchars=b"-_", validate=True)))
except (KeyError, OSError, ValueError, subprocess.TimeoutExpired) as error:
    reply = {"error": str(error)}
print(json.dumps(reply))

