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
# Single clock source: every time read goes through now_s (tests replace `date`).
now_s() { date +%s; }
started_at="$(now_s)"
deadline=0
deadline_left() { echo $((deadline - $(now_s))); }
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
drain_confirmed=0
cleanup() {
    local rc=$?
    if (( drained )); then
        if (( drain_confirmed )); then
            if ! relay_request POST /admin/undrain >/dev/null; then
                logger -t aads-relay-config-apply 'undrain failed; manual recovery required'
                rc=1
            fi
        else
            # Drain was never confirmed (lost response / old relay without the endpoint):
            # best-effort undrain, silent on 404 or connection failure.
            relay_request POST /admin/undrain >/dev/null 2>&1 || true
        fi
    fi
    return "$rc"
}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT
# Mark before sending: even a lost response must trigger undrain cleanup.
drained=1
# Exactly one POST /admin/drain per run: status code and body are taken from it.
drain_body="$(mktemp)"
trap_rm() { rm -f "$drain_body"; }
drain_rc=0
drain_code="$(curl --max-time 3 -sS -o "$drain_body" -w '%{http_code}' -X POST -H "X-Claude-Relay-Secret: $relay_secret" "$base_url/admin/drain")" || drain_rc=$?
drain_payload="$(<"$drain_body")"
trap_rm
if (( drain_rc != 0 )); then
    logger -t aads-relay-config-apply "drain request failed (curl rc=$drain_rc)"
    exit 1
fi
deadline=$(( $(now_s) + max_wait_sec ))

if [[ "$drain_code" == 404 ]]; then
    # Older relay without drain support: restart only after the relay is idle
    # for three consecutive polls. Leases can still be admitted, so this is
    # best-effort, and the restart is never forced.
    drained=0
    leases_active() {
        local left lim body
        left="$(deadline_left)"
        lim=3
        (( left < lim )) && lim=$left
        (( lim >= 1 )) || lim=1
        body="$(curl -m "$lim" -fsS -H "X-Claude-Relay-Secret: $relay_secret" "$base_url/leases" 2>/dev/null)" || return 1
        printf '%s' "$body" | python3 -c 'import json,sys; d=json.load(sys.stdin); n=d["total"]; assert type(n) is int and n == 0' 2>/dev/null
    }
    zeros=0
    while (( zeros < 3 )); do
        if (( $(deadline_left) <= 0 )); then
            logger -t aads-relay-config-apply "idle wait timeout after ${max_wait_sec}s; no restart"
            exit 2
        fi
        if leases_active; then zeros=$((zeros + 1)); else zeros=0; fi
        (( zeros >= 3 )) && break
        left="$(deadline_left)"
        (( left > 0 )) || continue
        delay=$poll_sec
        (( delay <= left )) || delay=$left
        sleep "$delay"
    done
    parse_mono() {
        local v
        v="$(systemctl show -p ActiveEnterTimestampMonotonic claude-relay.service 2>/dev/null)" || return 1
        v="${v#ActiveEnterTimestampMonotonic=}"
        [[ "$v" =~ ^[1-9][0-9]*$ ]] || return 1
        printf '%s' "$v"
    }
    mono_before="$(parse_mono || true)"
    if (( $(deadline_left) <= 0 )); then
        logger -t aads-relay-config-apply "idle wait timeout after ${max_wait_sec}s; no restart"
        exit 2
    fi
    timeout 45 systemctl restart claude-relay.service
    verify_deadline=$(( $(now_s) + 30 ))
    health_ok=0
    while (( $(now_s) < verify_deadline )); do
        if health="$(curl --max-time 3 -fsS -H "X-Claude-Relay-Secret: $relay_secret" "$base_url/health" 2>/dev/null)"; then
            health_ok=1
            if printf '%s' "$health" | python3 -c 'import json,sys; d=json.load(sys.stdin); v=d["process_started_at"]; assert type(v) in (int, float) and v > float(sys.argv[1])' "$started_at" 2>/dev/null; then
                logger -t aads-relay-config-apply 'idle restart verified: new process healthy'
                exit 0
            fi
            break
        fi
        sleep 1
    done
    if (( ! health_ok )); then
        logger -t aads-relay-config-apply 'restart health verification failed'
        exit 1
    fi
    mono_after="$(parse_mono || true)"
    if [[ -n "$mono_before" && -n "$mono_after" ]] && (( mono_after > mono_before )); then
        logger -t aads-relay-config-apply 'idle restart verified by monotonic timestamp'
        exit 0
    fi
    if [[ -z "$mono_before" ]]; then
        logger -t aads-relay-config-apply 'restarted but unverified: no baseline timestamp'
        exit 3
    fi
    logger -t aads-relay-config-apply 'restart not observed: monotonic timestamp did not advance'
    exit 1
fi

if [[ "$drain_code" != 200 ]] || ! printf '%s' "$drain_payload" | python3 -c 'import json,sys; assert json.load(sys.stdin)["draining"] is True' 2>/dev/null; then
    logger -t aads-relay-config-apply "drain rejected (http $drain_code)"
    exit 1
fi
drain_confirmed=1
while (( $(deadline_left) > 0 )); do
    health="$(relay_request GET /health 2>/dev/null || true)"
    if printf '%s' "$health" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["draining"] is True and d["lease_count"] == 0' 2>/dev/null; then
        # No new leases can enter while drain remains active.
        timeout 45 systemctl restart claude-relay.service
        verify_deadline=$(( $(now_s) + 30 ))
        while (( $(now_s) < verify_deadline )); do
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
    remaining="$(deadline_left)"
    (( remaining > 0 )) || break
    delay=$poll_sec
    (( delay <= remaining )) || delay=$remaining
    sleep "$delay"
done
logger -t aads-relay-config-apply "drain timeout after ${max_wait_sec}s; restoring service without restart"
exit 2
