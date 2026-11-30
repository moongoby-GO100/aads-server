#!/usr/bin/env bash
set -euo pipefail

max_wait_sec="${1:-600}"
poll_sec="${AADS_RELAY_IDLE_POLL_SEC:-5}"
for value in "$max_wait_sec" "$poll_sec"; do
    [[ "$value" =~ ^[1-9][0-9]{0,5}$ ]] || exit 1
done
# Bound the entire operation, including restart and cleanup. Never kill the relay
# on a drain timeout: only the orchestration script is bounded by this wrapper.
if [[ "${_AADS_RELAY_RESTART_BOUNDED:-}" != 1 ]]; then
    exec timeout --signal=TERM "$((max_wait_sec + 120))" env _AADS_RELAY_RESTART_BOUNDED=1 bash "$0" "$max_wait_sec"
fi
exec 9>"${AADS_RELAY_RESTART_LOCK:-/tmp/aads-relay-restart.lock}"
flock -n 9 || exit 1
started_at="$(date +%s)"
secret_file="${CLAUDE_RELAY_SHARED_SECRET_FILE:-$(dirname "$0")/claude_relay_secret.txt}"
relay_secret="${CLAUDE_RELAY_SHARED_SECRET:-}"
if [[ -z "$relay_secret" && -r "$secret_file" ]]; then
    relay_secret="$(<"$secret_file")"
fi
[[ -n "$relay_secret" ]] || exit 1
base_url="${CLAUDE_RELAY_URL:-http://127.0.0.1:8199}"
relay_request() {
    curl --max-time 3 -fsS -X "$1" -H "X-Claude-Relay-Secret: $relay_secret" "$base_url$2"
}
drained=0
cleanup() {
    local rc=$?
    if (( drained )); then
        if ! relay_request POST /admin/undrain >/dev/null; then
            logger -t aads-relay-config-apply 'undrain failed; manual recovery required'
            rc=1
        fi
    fi
    return "$rc"
}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT
# Mark before sending: even a lost response must trigger undrain cleanup.
drained=1
relay_request POST /admin/drain | python3 -c 'import json,sys; assert json.load(sys.stdin)["draining"] is True'
deadline=$((SECONDS + max_wait_sec))
while (( SECONDS < deadline )); do
    health="$(relay_request GET /health 2>/dev/null || true)"
    if printf '%s' "$health" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["draining"] is True and d["lease_count"] == 0' 2>/dev/null; then
        # No new leases can enter while drain remains active.
        timeout 45 systemctl restart claude-relay.service
        verify_deadline=$((SECONDS + 30))
        while (( SECONDS < verify_deadline )); do
            health="$(relay_request GET /health 2>/dev/null || true)"
            if printf '%s' "$health" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["status"] == "ok" and d["draining"] is False and d["process_started_at"] > float(sys.argv[1])' "$started_at" 2>/dev/null; then
                drained=0
                logger -t aads-relay-config-apply 'drained restart verified: new process healthy'
                exit 0
            fi
            sleep 1
        done
        logger -t aads-relay-config-apply 'restart health verification failed'
        exit 1
    fi
    remaining=$((deadline - SECONDS))
    (( remaining > 0 )) || break
    delay=$poll_sec
    (( delay <= remaining )) || delay=$remaining
    sleep "$delay"
done
logger -t aads-relay-config-apply "drain timeout after ${max_wait_sec}s; restoring service without restart"
exit 2
