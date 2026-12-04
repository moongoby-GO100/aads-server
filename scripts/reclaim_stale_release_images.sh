#!/usr/bin/env bash

# Used by both the daily cleanup and the disk guard's release-only pass.
protected_release_sql() {
    cat <<'SQL'
        WITH recent_success AS (
            SELECT release_sha FROM deploy_runs
            WHERE project='AADS' AND status='success'
            ORDER BY updated_at DESC LIMIT 3
        )
        SELECT DISTINCT release_sha FROM deploy_runs
        WHERE project='AADS' AND release_sha IS NOT NULL AND (
            status IN ('queued','running','verifying','syncing_standby','success_partial')
            OR (status='blocked' AND updated_at>NOW()-INTERVAL '24 hours')
        )
        UNION SELECT release_sha FROM recent_success
SQL
}

release_reclaim_ledger() {
    # Read the deployment state and protected SHAs from the same DB snapshot.
    timeout 20 docker exec aads-postgres psql -X -U aads -d aads -qAt -v ON_ERROR_STOP=1 -c "
        WITH protected_releases AS ($(protected_release_sql))
        SELECT CASE WHEN EXISTS (
            SELECT 1 FROM deploy_runs
            WHERE status IN ('queued','awaiting_approval','running','verifying','syncing_standby')
        ) THEN 'deploy:busy' ELSE 'deploy:idle' END
        UNION ALL
        SELECT 'release:' || release_sha FROM protected_releases WHERE release_sha IS NOT NULL
        ORDER BY 1;
    " 2>/dev/null
}

release_deploy_idle() {
    local rc=0
    # Anchor the script argument so a shell command string mentioning deploy.sh doesn't match.
    pgrep -f '^([^ ]*/)?(deploy\.sh|(ba|da)?sh( +-[^ ]+)* +([^ ]*/)?deploy\.sh)( |$)' >/dev/null || rc=$?
    case "$rc" in
        1) return 0 ;;
        0) echo '[RECLAIM] deploy.sh process running; deferred' ;;
        *) echo '[RECLAIM] deployment process lookup failed; deferred' ;;
    esac
    return 1
}

release_image_inventory() {
    local listing repo tag id metadata created digests
    local -A created_by_id=() digests_by_id=()
    listing="$(timeout 20 docker image ls --no-trunc --format '{{.Repository}}|{{.Tag}}|{{.ID}}')" || return 1
    while IFS='|' read -r repo tag id; do
        case "$repo" in aads-server|aads-dashboard) ;; *) continue ;; esac
        [[ -n "$tag" && "$tag" != '<none>' ]] || continue
        [[ -n "$id" ]] || return 1
        if [[ -z "${created_by_id[$id]:-}" ]]; then
            metadata="$(timeout 20 docker image inspect --format '{{.Created}}|{{len .RepoDigests}}' "$id")" || return 1
            IFS='|' read -r created digests <<<"$metadata"
            [[ -n "$created" && "$digests" =~ ^[0-9]+$ ]] || return 1
            created_by_id[$id]="$(date -u -d "$created" +%Y%m%d%H%M%S%N)" || return 1
            digests_by_id[$id]="$digests"
        fi
        printf '%s|%s|%s|%s|%s\n' "$repo" "${created_by_id[$id]}" "$tag" "$id" "${digests_by_id[$id]}"
    done <<<"$listing"
}

reclaim_stale_release_images() (
    set -o pipefail
    local threshold="${AADS_STALE_IMAGE_RECLAIM_THRESHOLD:-74}"
    local before used ledger row inventory containers references
    local repo created tag id digests running ref metadata
    local -a container_ids=()
    local -A keep=() live=() active_created=() pending=() rollback=() protected_tags=()

    [[ "$threshold" =~ ^[0-9]{1,3}$ ]] || return 0
    before="$(df -P /)" || return 1
    used="$(awk 'NR==2 {sub(/%$/, "", $5); print $5}' <<<"$before")"
    [[ "$used" =~ ^[0-9]+$ ]] && [ "$used" -ge "$threshold" ] || return 0

    # Hold the blue/green and warm-deps lock through the last image removal.
    exec 8>"${AADS_DEPLOY_FLOCKFILE:-/tmp/aads-deploy.flock}" || return 1
    if ! flock -n 8; then
        echo '[RECLAIM] deployment/dependency build active; deferred'
        return 0
    fi
    release_deploy_idle || return 0
    if ! ledger="$(release_reclaim_ledger)"; then
        echo '[RECLAIM] release ledger unavailable; deferred'
        return 0
    fi
    case "${ledger%%$'\n'*}" in
        deploy:idle) ;;
        deploy:busy) echo '[RECLAIM] deploy_runs has active deployments; deferred'; return 0 ;;
        *) echo '[RECLAIM] unexpected release ledger response; deferred'; return 0 ;;
    esac
    while IFS= read -r row; do
        case "$row" in
            deploy:idle) ;;
            release:?*) protected_tags[${row#release:}]=1 ;;
            *) echo '[RECLAIM] unexpected release ledger response; deferred'; return 0 ;;
        esac
    done <<<"$ledger"

    if ! inventory="$(release_image_inventory | LC_ALL=C sort -t '|' -k1,1 -k2,2r)"; then
        echo '[RECLAIM] image inventory unavailable; deferred'
        return 0
    fi
    if ! containers="$(timeout 20 docker ps -aq)"; then
        echo '[RECLAIM] container list unavailable; deferred'
        return 0
    fi
    if [[ -n "$containers" ]]; then
        mapfile -t container_ids <<<"$containers"
        if ! references="$(timeout 20 docker inspect --format '{{.Image}}|{{.State.Running}}' "${container_ids[@]}")"; then
            echo '[RECLAIM] container images unavailable; deferred'
            return 0
        fi
        while IFS='|' read -r id running; do
            if [[ -z "$id" || ( "$running" != true && "$running" != false ) ]]; then
                echo '[RECLAIM] unexpected container image response; deferred'
                return 0
            fi
            keep[$id]=1
            [[ "$running" == true ]] && live[$id]=1
        done <<<"$references"
    fi

    # The sorted inventory makes the newest running image each repository's rollback anchor.
    # Keep all aliases of a protected image ID.
    while IFS='|' read -r repo created tag id digests; do
        [[ -n "$repo" ]] || continue
        if [[ "$digests" == 0 || -n "${protected_tags[$tag]:-}" ]]; then
            keep[$id]=1
        fi
        if [[ -n "${live[$id]:-}" ]]; then
            [[ -n "${active_created[$repo]:-}" ]] || active_created[$repo]="$created"
        elif [[ -z "${pending[$repo]:-}" ]]; then
            pending[$repo]=1
            keep[$id]=1
        fi
        if [[ -n "${active_created[$repo]:-}" && "$created" < "${active_created[$repo]}" && -z "${rollback[$repo]:-}" ]]; then
            rollback[$repo]=1
            keep[$id]=1
        fi
    done <<<"$inventory"

    printf '[RECLAIM] before (df -P /)\n%s\n' "$before"
    while IFS='|' read -r repo created tag id digests; do
        [[ -n "$repo" && -z "${keep[$id]:-}" ]] || continue
        release_deploy_idle || break
        ref="$repo:$tag"
        metadata="$(timeout 20 docker image inspect --format '{{.Id}}|{{len .RepoDigests}}' "$ref")" || continue
        [[ "$metadata" == "$id|$digests" ]] || continue
        if timeout 20 docker rmi --no-prune "$ref"; then
            echo "[RECLAIM] reclaimed release image tag: $ref"
        fi
    done <<<"$inventory"
    echo '[RECLAIM] after (df -P /)'
    df -P /
)

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    reclaim_stale_release_images
fi
