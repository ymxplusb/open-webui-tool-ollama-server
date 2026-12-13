#!/usr/bin/python3 -I
# /usr/local/libexec/owui-ops-bridge.py on the tool host. sshd ForceCommand for user owui-ops-relay.
# Pipes this SSH session (stdin/stdout) to the Open WebUI ops-broker unix socket and nothing else.
# The client cannot choose the target: the path is fixed here and SSH_ORIGINAL_COMMAND is ignored.
# Broker protocol : one JSON line in (<= 128 KiB), one JSON line out (<= 128 KiB), then close.
import os, socket, sys

SOCK = "/srv/owui-ops-relay/run/broker.sock"
MAX_REQ = 131073                        # exec scripts up to 60 KB
MAX_RESP = 131072 + 1024

def main():
    req = sys.stdin.buffer.readline(MAX_REQ)
    if not req:
        return 0
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(80)                       # exec runs up to 60 s; the broker stops the request at its limit
    s.connect(SOCK)
    s.sendall(req)
    s.shutdown(socket.SHUT_WR)
    got = 0
    out = sys.stdout.buffer
    while got < MAX_RESP:
        chunk = s.recv(65536)
        if not chunk:
            break
        out.write(chunk); got += len(chunk)
    out.flush()
    s.close()
    return 0

if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:                 # report a broker-side failure the way the Tool expects (JSON)
        sys.stdout.write('{"error": "relay: %s"}\n' % type(e).__name__)
        sys.exit(1)
