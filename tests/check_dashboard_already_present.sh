#!/usr/bin/env bash
# Dashboard already-present guard: mocked DB, Docker and commit graph; no services needed.
set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCRIPT="$ROOT/scripts/pipeline-runner.sh"
extract_fn() { awk -v n="$1" '$0 ~ "^"n"\\(\\) \\{" {f=1} f {print} f && /^}$/ {exit}' "$SCRIPT"; }
eval "$(extract_fn dashboard_live_route)"
eval "$(extract_fn dashboard_approved_sha_is_live)"
eval "$(extract_fn approved_sha_is_live)"
eval "$(extract_fn already_present_decision)"
eval "$(extract_fn is_deploy_only_instruction)"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export AADS_DASHBOARD_NGINX_UPSTREAM="$tmp/upstream"
printf 'upstream aads_dashboard {\n server 127.0.0.1:3100 max_fails=3 fail_timeout=30s;\n server 127.0.0.1:3101 max_fails=3 fail_timeout=30s backup;\n}\n' > "$AADS_DASHBOARD_NGINX_UPSTREAM"
fake_row='af05d35|t'; image='aads-dashboard:af05d35'; db_ok=1; docker_ok=1
db_exec() { [[ "$db_ok" == 1 ]] || return 1; printf '%s\n' "$fake_row"; }
timeout() { shift; "$@"; }
docker() { [[ "$docker_ok" == 1 ]] || return 1; printf 'true|%s\n' "$image"; }
record_runner_event() { printf '%s\n' "$9" >> "$tmp/events"; }
git() {
    shift 2
    if [[ "$1" == rev-parse ]]; then
        case "$3" in 923f0f4\^\{commit\}) echo 923f0f4;; af05d35\^\{commit\}) echo af05d35;; *) return 1;; esac
    elif [[ "$1" == merge-base ]]; then
        [[ "$3" == "$4" || ( "$3" == 923f0f4 && "$4" == af05d35 ) ]]
    else return 2; fi
}
check() {
    local name="$1" approved="$2" expected="$3" live=no rc=0 actual
    approved_sha_is_live /tmp/work "$approved" /root/aads/aads-dashboard job-1 && live=yes || rc=$?
    [[ "$rc" == 2 ]] && live=unknown
    actual=$(already_present_decision $'DEPLOY_ONLY: true\nTASK_ID: X' "$live")
    if [[ "$actual" != "$expected" ]]; then echo "FAIL $name: $actual != $expected"; exit 1; fi
    echo "PASS $name: $actual"
}
check ancestor 923f0f4 done
check equal af05d35 done
fake_row='923f0f4|t'; image='aads-dashboard:923f0f4'
check behind af05d35 proceed
db_ok=0
check db_unavailable 923f0f4 fail
db_ok=1; docker_ok=0
check docker_unavailable 923f0f4 fail
docker_ok=1; fake_row='|t'; image='aads-dashboard:af05d35'
check failed_only_container_fallback 923f0f4 done
[[ -f "$tmp/events" ]] && grep -q 'running_container_failed_runs_only' "$tmp/events" || { echo 'FAIL fallback evidence'; exit 1; }
fake_row='923f0f4|t'
check success_container_mismatch 923f0f4 fail
fake_row='|f'
check no_deploy_evidence 923f0f4 fail
printf 'upstream aads_dashboard {\n server 127.0.0.1:3100 max_fails=3 fail_timeout=30s backup;\n server 127.0.0.1:3101 max_fails=3 fail_timeout=30s;\n}\n' > "$AADS_DASHBOARD_NGINX_UPSTREAM"
fake_row='af05d35|t'
[[ "$(dashboard_live_route)" == 3101 ]] || { echo 'FAIL green route'; exit 1; }
check green_slot 923f0f4 done
printf 'PASS fallback evidence\n'
