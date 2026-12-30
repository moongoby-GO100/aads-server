#!/usr/bin/env bash
# Recheck metadata only; credential contents never enter this wrapper.
set -u

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
lease_push="${CLAUDE_LEASE_PUSH_SCRIPT:-$script_dir/claude-lease-push.sh}"
slot_push="${SLOT_LEASE_PUSH_SCRIPT:-$script_dir/slot_lease_push.sh}"
slot_root="${CLAUDE_RELAY_SLOT_HOME_ROOT:-/root/.claude-relay-slots}"
slots="${CLAUDE_LEASE_SLOTS:-1 2 3 4 5}"

fingerprints() {
    local slot path fingerprint
    for slot in $slots; do
        path="$slot_root/slot${slot}/.claude/.credentials.json"
        if fingerprint="$(stat -L -c '%i %y %s' -- "$path" 2>/dev/null)"; then
            printf '%s: %s\n' "$slot" "$fingerprint"
        else
            printf '%s: missing\n' "$slot"
        fi
    done
}

start=$(date +%s)
for ((run = 1; run <= 3; run++)); do
    before=$(fingerprints)
    if "$lease_push"; then
        :
    else
        rc=$?
        printf '[lease-push-service] first push failed: rc=%s\n' "$rc" >&2
    fi
    if "$slot_push"; then
        rc=0
    else
        rc=$?
    fi
    after=$(fingerprints)
    # A change between this final check and exit is covered by the ten-minute timer.
    [[ "$before" != "$after" ]] || break
    now=$(date +%s)
    if (( run >= 3 || now - start >= 90 )); then
        printf '[lease-push-service] retry limit reached; next timer will send changes\n' >&2
        break
    fi
    printf '[lease-push-service] credentials changed; repeating push\n' >&2
done
exit "$rc"
