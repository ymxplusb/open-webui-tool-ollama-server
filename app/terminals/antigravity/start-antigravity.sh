#!/bin/bash
set -euo pipefail
export XDG_RUNTIME_DIR=/tmp/antigravity-runtime
install -d -m 0700 "$XDG_RUNTIME_DIR"
gnome-keyring-daemon --unlock --components=secrets < /run/keyring-passphrase >/dev/null
socat TCP-LISTEN:3128,bind=127.0.0.1,fork,reuseaddr UNIX-CONNECT:/run/antigravity-outbound/proxy.sock &
export HTTPS_PROXY=http://127.0.0.1:3128 HTTP_PROXY=http://127.0.0.1:3128
export https_proxy="$HTTPS_PROXY" http_proxy="$HTTP_PROXY"
export NO_PROXY=localhost,127.0.0.1,::1 no_proxy=localhost,127.0.0.1,::1
exec /bin/bash /usr/local/bin/start-coding-terminal
