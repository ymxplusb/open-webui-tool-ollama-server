#!/bin/bash
# gb10-ai-exporter watchdog - run every minute by gb10-ai-exporter-watchdog.timer.
#
# Fetches /metrics the way a scraper does (5 s budget) and also checks the
# exporter's own freshness series, because "systemd says active" is exactly
# what the 2026-10-07 wedge looked like. After FAIL_LIMIT consecutive failures
# it restarts the exporter. Everything it does goes to the journal:
#   journalctl -u gb10-ai-exporter-watchdog
set -uo pipefail

URL="${WATCHDOG_URL:-http://127.0.0.1:9835/metrics}"
FAIL_LIMIT="${WATCHDOG_FAIL_LIMIT:-3}"
STALE_SECONDS="${WATCHDOG_STALE_SECONDS:-120}"
SERVICE="${WATCHDOG_SERVICE:-gb10-ai-exporter.service}"
STATE_DIR="${RUNTIME_DIRECTORY:-/run/gb10-ai-exporter-watchdog}"
STATE="$STATE_DIR/consecutive_failures"

[ -d "$STATE_DIR" ] || mkdir -m 0700 "$STATE_DIR"
fails=0
if [ -f "$STATE" ] && [ ! -L "$STATE" ]; then
    fails=$(cat "$STATE" 2>/dev/null || echo 0)
    [[ "$fails" =~ ^[0-9]+$ ]] || fails=0
fi

save() { local tmp; tmp=$(mktemp "$STATE_DIR/.fails.XXXXXX") && echo "$1" > "$tmp" && mv -f "$tmp" "$STATE"; }

# A unit that is not running is systemd's job (Restart=always), not ours.
if ! systemctl is-active --quiet "$SERVICE"; then
    echo "$SERVICE is not active ($(systemctl is-active "$SERVICE")); leaving it to systemd"
    save 0
    exit 0
fi

reason=""
body=$(curl -sf --max-time 5 "$URL" 2>/dev/null)
rc=$?
if [ $rc -ne 0 ]; then
    reason="scrape failed (curl exit $rc)"
else
    ts=$(awk '/^gb10_exporter_last_collect_timestamp_seconds[{ ]/ {print $NF; exit}' <<<"$body")
    if [ -z "$ts" ]; then
        reason="scrape returned no gb10_exporter_last_collect_timestamp_seconds"
    else
        age=$(awk -v ts="$ts" -v now="$(date +%s)" 'BEGIN { printf "%d", now - ts }')
        if [ "$age" -gt "$STALE_SECONDS" ]; then
            reason="collector stale: last collect ${age}s ago (limit ${STALE_SECONDS}s)"
        fi
    fi
fi

if [ -z "$reason" ]; then
    [ "$fails" -gt 0 ] && echo "recovered after $fails failure(s)"
    save 0
    exit 0
fi

fails=$((fails + 1))
if [ "$fails" -lt "$FAIL_LIMIT" ]; then
    echo "check failed ($fails/$FAIL_LIMIT): $reason"
    save "$fails"
    exit 0
fi

echo "check failed ($fails/$FAIL_LIMIT): $reason - restarting $SERVICE"
save 0
systemctl restart "$SERVICE"
exit 0
