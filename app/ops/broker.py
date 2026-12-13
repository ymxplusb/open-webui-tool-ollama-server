import base64
import json
import os
from pathlib import Path
import re
import socket
import socketserver
import stat
import subprocess
import tempfile

WORK = Path("/srv/openwebui-workspace")
KEYS = Path("/var/lib/openwebui-ops-broker")
SOCKET = "/var/lib/open-webui/ops-socket/broker.sock"
# /etc/openwebui-ops/broker.json (written by install.sh from toolhost.env): the names the Tool may use for this host,
# and the optional SonarQube / Graylog diagnostic targets (user@host; empty = not offered).
CONF = json.loads(Path("/etc/openwebui-ops/broker.json").read_text())
LOCAL_HOSTS = set(CONF["local_names"])
SONAR_HOSTS = set(CONF.get("sonar_names", [])) if CONF.get("sonar_target") else set()
GRAYLOG_HOSTS = set(CONF.get("graylog_names", [])) if CONF.get("graylog_target") else set()
MAX_SIZE = 16 * 1024 * 1024
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
COMMON = ["-oBatchMode=yes", "-oIdentitiesOnly=yes", "-oStrictHostKeyChecking=yes",
          "-oHostKeyAlgorithms=ssh-ed25519",
          "-oConnectTimeout=5", "-oGlobalKnownHostsFile=/dev/null", "-oClearAllForwardings=yes"]

# OP #2516: "exec" runs a command or script on a fixed set of hosts as the owui-exec account (sudo on Linux,
# local Administrator on Windows). The script travels on stdin, never on the command line. Every call is audited.
# Targets come from /etc/openwebui-ops/broker.json, never from this file:
#   "exec_targets": {"<name>": ["<address>", "linux"|"windows"]}, "exec_aliases": {"<other name>": "<name>"}
# Each target needs the key KEYS/exec-<name>, its pinned host key in KEYS/exec-<name>-known-hosts and an owui-exec
# account (Linux: NOPASSWD sudo, systemd 235 or newer). No "exec_targets" = the exec action is not offered.
EXEC_TARGETS = {str(k).lower(): (v[0], v[1]) for k, v in (CONF.get("exec_targets") or {}).items()}
EXEC_ALIASES = {str(k).lower(): str(v).lower() for k, v in (CONF.get("exec_aliases") or {}).items()}
EXEC_REMOTE = {
    # OP #2546: each request runs in its own transient systemd unit. RuntimeMaxSec stops every process of the request
    # (background jobs, sudo children, setsid) when the limit passes, also when the SSH session or the broker is gone.
    # Only that unit's control group is stopped; other requests and other jobs on the host are not touched.
    "linux": "sudo -n systemd-run --quiet --collect --pipe --wait --unit=%(unit)s --uid=owui-exec "
             "-p RuntimeMaxSec=%(max)d -p TimeoutStopSec=3 -p KillMode=control-group -p WorkingDirectory=~ /bin/bash -s",
    "windows": 'powershell -NoProfile -NonInteractive -Command "$s=[Console]::In.ReadToEnd(); '
               'try { Invoke-Expression $s; if ($LASTEXITCODE) { exit $LASTEXITCODE } } '
               'catch { Write-Error $_; exit 1 }"',
}
EXEC_MAX_SCRIPT = 60000
EXEC_MAX_OUT = 40000
AUDIT = KEYS / "exec-audit.jsonl"

def execute(req):
    import time
    import uuid
    name = str(req.get("host", "")).strip().lower()
    name = EXEC_ALIASES.get(name, name)
    if not EXEC_TARGETS:
        raise ValueError("Remote exec is not configured on this tool host")
    if name not in EXEC_TARGETS:
        raise ValueError("exec hosts: " + ", ".join(sorted(EXEC_TARGETS)))
    script = req["command"]
    if not isinstance(script, str) or not script.strip() or len(script.encode()) > EXEC_MAX_SCRIPT:
        raise ValueError("command must be non-empty text up to %d bytes" % EXEC_MAX_SCRIPT)
    limit = min(max(int(req.get("timeout", 30)), 1), 60)
    address, kind = EXEC_TARGETS[name]
    unit = "owui-exec-" + uuid.uuid4().hex[:12]
    remote = EXEC_REMOTE[kind] % {"unit": unit, "max": limit + 2} if kind == "linux" else EXEC_REMOTE[kind]
    argv = ["/usr/bin/ssh", "-T", "-F", "/dev/null", "-p", "22", *COMMON, host_key_file("exec-%s-known-hosts" % name),
            "-i", str(KEYS / ("exec-" + name)), "owui-exec@" + address, remote]
    started = time.time()
    entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)), "user": str(req.get("user", ""))[:128],
             "host": name, "command": script}
    if kind == "linux":
        entry["unit"] = unit
    try:
        result = subprocess.run(argv, input=script.replace("\r\n", "\n") if kind == "linux" else script,
                                capture_output=True, timeout=limit + 12, text=True, errors="replace")
        code, out, err = result.returncode, result.stdout, result.stderr
        if kind == "linux" and code and time.time() - started >= limit + 2:
            code, err = 124, (err + "\ntimed out after %d s; every process of this request was stopped" % limit).strip()
    except subprocess.TimeoutExpired as error:
        code, out, err = 124, (error.stdout or ""), "timed out after %d s" % limit
        if isinstance(out, bytes):
            out = out.decode(errors="replace")
    entry.update(exit_code=code, seconds=round(time.time() - started, 2), stdout_bytes=len(out), stderr_bytes=len(err))
    fd = os.open(AUDIT, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a") as log:
        log.write(json.dumps(entry) + "\n")
    print("exec host=%s user=%s exit=%s seconds=%s bytes=%d" % (name, entry["user"], code, entry["seconds"],
          len(script)), flush=True)
    return {"host": name, "exit_code": code,
            "stdout": out[-EXEC_MAX_OUT:], "stderr": err[-EXEC_MAX_OUT // 4:],
            "truncated": len(out) > EXEC_MAX_OUT or len(err) > EXEC_MAX_OUT // 4}

def run(argv):
    result = subprocess.run(argv, capture_output=True, timeout=40, text=True)
    if result.returncode:
        raise ValueError((result.stderr.strip() or result.stdout.strip() or "SSH operation failed")[:700])
    return result.stdout

def host_key_file(name):
    return "-oUserKnownHostsFile=" + str(KEYS / name)

def sonarqube(req):
    if req["action"] not in {"list", "status", "logs", "diagnostic"}:
        raise ValueError("SonarQube supports read-only diagnostics and log directory listing")
    payload = base64.urlsafe_b64encode(json.dumps(req).encode()).decode()
    return json.loads(run(["/usr/bin/ssh", "-n", "-F", "/dev/null", "-p", "22", *COMMON,
                           host_key_file("sonarqube-known-hosts"), "-i", str(KEYS / "sonarqube-diagnostics"),
                           CONF["sonar_target"], payload]))

def graylog(req):
    action = req["action"]
    if action in {"list", "read_remote_text"}:
        path = req["path"].encode("utf-8")
        if not path or len(path) > 1024:
            raise ValueError("Expected a path up to 1024 bytes")
        encoded = base64.urlsafe_b64encode(path).decode("ascii")
        operation = "browse" if action == "list" else "read-text"
        command = f"{operation} {encoded}"
    elif action == "diagnostic" and req["check"] in {"health", "uptime"}:
        command = req["check"]
    elif action == "status" and req["service"] in {"graylog", "graylog-server", "graylog-server.service"}:
        command = "status"
    elif action == "logs" and req["service"] in {"graylog", "graylog-server", "graylog-server.service"}:
        lines = min(max(int(req["lines"]), 1), 100)
        command = f"logs {lines}"
    elif action == "application_logs":
        lines = min(max(int(req["lines"]), 1), 100)
        command = f"app-logs {lines}"
    else:
        raise ValueError("Graylog supports read-only status, logs, journal, health, uptime, directory listings, and approved text reads")
    output = run(["/usr/bin/ssh", "-n", "-F", "/dev/null", "-p", "22", *COMMON,
                  host_key_file("graylog-known-hosts"), "-i", str(KEYS / "graylog-diagnostics"),
                  CONF["graylog_target"], command])
    if action in {"list", "read_remote_text"} or command == "health":
        return json.loads(output)
    return {"exit_code": 0, "output": output}

def copy(source, destination):
    return run(["/usr/bin/prlimit", "--fsize=" + str(MAX_SIZE), "--", "/usr/bin/scp",
                "-P", "22270", *COMMON, host_key_file("known_hosts"), "-i", str(KEYS / "transfer"), str(source), str(destination)])

def read_text(name):
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError("Use a single workspace filename")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        with os.fdopen(os.open(WORK / "incoming" / name, flags), "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise ValueError("Expected a regular file")
            data = file.read(16385)
        if len(data) > 16384:
            raise ValueError("Text preview is limited to files of 16 KiB")
        text = data.decode("utf-8")
        if "\x00" in text:
            raise ValueError("Expected a UTF-8 text file")
        return {"filename": name, "text": text}
    except UnicodeDecodeError as error:
        raise ValueError("Expected a UTF-8 text file") from error

def transfer(action, name):
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError("Use a single filename of up to 128 letters, numbers, dots, underscores, or hyphens")
    remote = "owui-ops-file@127.0.0.1:/staging/" + name
    if action == "push":
        with tempfile.TemporaryDirectory(dir=KEYS) as tmp:
            upload = Path(tmp) / name
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(WORK / "incoming" / name, flags), "rb") as source:
                attrs = os.fstat(source.fileno())
                if not stat.S_ISREG(attrs.st_mode) or attrs.st_size > MAX_SIZE:
                    raise ValueError("Expected a regular file of at most 16 MiB")
                with upload.open("wb") as dest:
                    data = source.read(MAX_SIZE + 1)
                    if len(data) > MAX_SIZE:
                        raise ValueError("File exceeded 16 MiB")
                    dest.write(data)
            copy(upload, remote)
        return {"uploaded": name, "remote_path": "/staging/" + name}
    dest = WORK / "outgoing" / name
    if dest.exists() or dest.is_symlink():
        raise ValueError("A file with that name already exists in outgoing")
    fd, temporary = tempfile.mkstemp(prefix=".download-", dir=dest.parent)
    os.close(fd)
    try:
        copy(remote, temporary)
        os.chmod(temporary, 0o644)
        os.link(temporary, dest)
    finally:
        os.unlink(temporary)
    return {"downloaded": name, "workspace_path": str(dest)}

def dispatch(req):
    if req.get("action") == "exec":
        return execute(req)
    host = req.get("host")
    if host in SONAR_HOSTS:
        return sonarqube(req)
    if host in GRAYLOG_HOSTS:
        return graylog(req)
    if host not in LOCAL_HOSTS:
        raise ValueError("Approved hosts: " + ", ".join(sorted(LOCAL_HOSTS | SONAR_HOSTS | GRAYLOG_HOSTS)))
    action = req["action"]
    if action == "read_text":
        return read_text(req["filename"])
    if action in {"push", "pull"}:
        return transfer(action, req["filename"])
    if action not in {"list", "status", "logs", "diagnostic"}:
        raise ValueError("Unsupported action")
    payload = base64.urlsafe_b64encode(json.dumps(req).encode()).decode()
    return json.loads(run(["/usr/bin/ssh", "-n", "-F", "/dev/null", "-p", "22270", *COMMON,
                           host_key_file("known_hosts"),
                           "-i", str(KEYS / "diagnostic"), "owui-ops-diag@127.0.0.1", payload]))

class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(5)
        try:
            line = self.rfile.readline(131073)
            if len(line) > 131072:
                raise ValueError("Request too long")
            reply = dispatch(json.loads(line))
        except (KeyError, TypeError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            reply = {"error": str(error)}
        self.wfile.write((json.dumps(reply) + "\n").encode())

server = socketserver.UnixStreamServer(SOCKET, Handler, bind_and_activate=False)
server.socket.close()
server.socket = socket.socket(fileno=3)
server.serve_forever()

