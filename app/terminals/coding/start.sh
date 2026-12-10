#!/bin/bash
set -euo pipefail
socat UNIX-LISTEN:/run/terminal-bridge/terminal.sock,fork,mode=0660 TCP:127.0.0.1:8000 &
exec open-terminal run --host 127.0.0.1 --port 8000 --cwd /home/coder/workspace --isolated
