#!/bin/sh
# Restart fseventsd after TWO consecutive readings above LIMIT bytes (default 1 GiB)
# for the SAME fseventsd PID. Measures physical footprint via /usr/bin/footprint.
set -u
LIMIT=${1:-1073741824}
LOG=${FSEVENTSD_RECYCLE_LOG:-/var/log/fseventsd-recycle.log}
STRIKES_FILE=${FSEVENTSD_STRIKES_FILE:-/var/run/macos-agent-server-fseventsd.strikes}
LOG_MAX_BYTES=1048576
TMP=$(mktemp /tmp/fseventsd-recycle.XXXXXX) || exit 1
LOG_TMP=""
trap 'rm -f "$TMP" "$LOG_TMP"' EXIT

# Keep root log bounded without requiring a separate newsyslog rule.
# Create temp file in the log's own directory (e.g. root-owned /var/log), never in world-writable /tmp.
if [ -f "$LOG" ] && [ ! -L "$LOG" ]; then
    size=$(wc -c < "$LOG" 2>/dev/null || echo 0)
    if [ "${size:-0}" -gt "$LOG_MAX_BYTES" ]; then
        LOG_TMP=$(mktemp "${LOG}.trim.XXXXXX" 2>/dev/null) || LOG_TMP=""
        if [ -n "$LOG_TMP" ]; then
            tail -n 2000 "$LOG" > "$LOG_TMP" 2>/dev/null && mv "$LOG_TMP" "$LOG" 2>/dev/null || rm -f "$LOG_TMP"
            LOG_TMP=""
        fi
    fi
fi

pid=$(pgrep -x fseventsd) || {
    echo "$(date '+%FT%T') fseventsd not running" >> "$LOG"
    rm -f "$STRIKES_FILE"
    exit 0
}
if ! /usr/bin/footprint -p "$pid" -j "$TMP" >/dev/null 2>&1; then
    echo "$(date '+%FT%T') ERROR: footprint failed for pid=$pid" >> "$LOG"
    rm -f "$STRIKES_FILE"
    exit 1
fi
fp=$(/usr/bin/plutil -extract processes.0.footprint raw -o - "$TMP" 2>/dev/null) || {
    echo "$(date '+%FT%T') ERROR: plutil failed to parse footprint for pid=$pid" >> "$LOG"
    rm -f "$STRIKES_FILE"
    exit 1
}

case "$fp" in
    ''|*[!0-9]*)
        echo "$(date '+%FT%T') ERROR: non-numeric footprint '$fp' for pid=$pid" >> "$LOG"
        rm -f "$STRIKES_FILE"
        exit 1
        ;;
esac

if [ "$fp" -lt "$LIMIT" ]; then
    rm -f "$STRIKES_FILE"
    exit 0
fi

strikes=0
if [ -f "$STRIKES_FILE" ]; then
    prev=$(cat "$STRIKES_FILE" 2>/dev/null || echo "")
    prev_pid=${prev%%:*}
    prev_cnt=${prev#*:}
    if [ "$prev_pid" = "$pid" ]; then
        case "$prev_cnt" in
            ''|*[!0-9]*) strikes=0 ;;
            *) strikes=$prev_cnt ;;
        esac
    fi
fi
strikes=$((strikes + 1))

if [ "$strikes" -lt 2 ]; then
    echo "${pid}:${strikes}" > "$STRIKES_FILE"
    echo "$(date '+%FT%T') WARNING: pid=$pid footprint=$((fp / 1048576))MB >= $((LIMIT / 1048576))MB (strike $strikes/2, waiting for confirmation)" >> "$LOG"
    exit 0
fi

rm -f "$STRIKES_FILE"
/usr/bin/killall fseventsd
new=
for _ in $(seq 1 180); do
    cur=$(pgrep -x fseventsd) && [ "$cur" != "$pid" ] && { new=$cur; break; }
    sleep 1
done
echo "$(date '+%FT%T') restarted pid=$pid footprint=$((fp / 1048576))MB new_pid=${new:-none}" >> "$LOG"
