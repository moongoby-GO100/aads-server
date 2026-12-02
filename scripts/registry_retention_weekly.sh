#!/bin/bash
# 42 레지스트리 주간 정리 묶음 (registry-retention-weekly).
#
# 116 에서 실행한다. 한 번에 다음을 한다.
#   ① 보호 목록 생성 (scripts/registry_protect_list.py — 116 실행 슬롯 + 최근 성공 배포)
#   ② 42 /etc/aads/registry-protected.txt 로 반영하고 sha256 이 같은지 확인
#   ③ 42 에서 registry_retention.py --apply --gc
#
# 왜 묶는가: 보호 목록은 실행 직전에 만들어야 한다. 배포할 때마다 실행 슬롯 digest 가
# 바뀌므로 42 cron 이 고정 목록으로 돌면 지금 실행 중인 이미지를 지울 수 있다.
# 2026-12-02 수동 1회 실행에서도 14:50 시험 실행과 17:42 실제 실행 사이에 삭제 후보가
# 77→79 로 바뀌었다.
#
# 배포가 진행 중이면 건너뛴다(①과 ③ 직전 두 번 확인). 판정 근거 셋 중 하나라도 걸리면 건너뜀:
#   - API 배포 잠금 /tmp/aads-deploy.flock 이 잡혀 있음
#   - deploy.sh 또는 42 원격 docker(docker -H ssh://) 프로세스가 있음
#   - deploy_runs 에 queued/running/verifying/syncing_standby 행이 있음
# 정리 중 레지스트리가 잠깐 멈추면 그 사이 시작한 원격 빌드는 push 에 실패하고
# deploy.sh 가 116 로컬 빌드로 폴백한다(배포 자체는 계속된다).
#
# 종료코드: 0 정리 완료 / 1 실패(판정 불가 포함) / 3 건너뜀(배포 진행 중·이미 실행 중)
# cron 등록은 이 스크립트가 하지 않는다(별도 승인).
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOST="${AADS_REGISTRY_HOST:-mesh-42}"
PROTECT_GEN="${AADS_REGISTRY_PROTECT_GEN:-$REPO_ROOT/scripts/registry_protect_list.py}"
REMOTE_PROTECT="${AADS_REGISTRY_REMOTE_PROTECT:-/etc/aads/registry-protected.txt}"
REMOTE_SCRIPT="${AADS_REGISTRY_REMOTE_SCRIPT:-/opt/aads/registry_retention.py}"
RUN_TIMEOUT="${AADS_REGISTRY_RUN_TIMEOUT:-10800}"
GC_TIMEOUT="${AADS_REGISTRY_GC_TIMEOUT:-7200}"
LOCK="${AADS_REGISTRY_WEEKLY_LOCK:-/var/lock/aads-registry-weekly.lock}"
DEPLOY_FLOCK="${AADS_DEPLOY_FLOCKFILE:-/tmp/aads-deploy.flock}"
PROBE="${AADS_REGISTRY_PROBE:-http://127.0.0.1:5000/v2/}"
LOG_DIR="${AADS_REGISTRY_LOG_DIR:-/root/aads/logs/registry-weekly}"
SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=30 -o ServerAliveCountMax=4)

log() { printf '%s registry-weekly %s\n' "$(TZ=Asia/Seoul date '+%F %T KST')" "$*"; }
fail() { log "FAIL $*"; exit 1; }
skip() { log "SKIP $*"; exit 3; }

# 배포 진행 여부. 0=진행 중, 1=없음, 2=판정 불가.
deploy_busy() {
    local rows
    exec 9>>"$DEPLOY_FLOCK" || return 2
    if ! flock -n 9; then exec 9>&-; BUSY_REASON="deploy flock held"; return 0; fi
    flock -u 9; exec 9>&-
    command -v pgrep >/dev/null 2>&1 || { BUSY_REASON="pgrep missing"; return 2; }
    if pgrep -f '(^|[/ ])deploy\.sh( |$)' >/dev/null 2>&1; then
        BUSY_REASON="deploy.sh process running"; return 0
    fi
    if pgrep -f 'docker -H ssh://' >/dev/null 2>&1; then
        BUSY_REASON="remote docker client running"; return 0
    fi
    if ! rows="$(timeout 20 docker exec aads-postgres psql -U aads -d aads -qAt -v ON_ERROR_STOP=1 -c \
        "SELECT count(*) FROM deploy_runs WHERE status IN ('queued','running','verifying','syncing_standby')" 2>/dev/null)"; then
        BUSY_REASON="deploy_runs query failed"; return 2
    fi
    rows="${rows//[[:space:]]/}"
    [[ "$rows" =~ ^[0-9]+$ ]] || { BUSY_REASON="deploy_runs unexpected output"; return 2; }
    if (( rows > 0 )); then BUSY_REASON="deploy_runs active=${rows}"; return 0; fi
    return 1
}

check_idle() {
    BUSY_REASON=""
    deploy_busy
    case $? in
        0) skip "deploy in progress ($1): ${BUSY_REASON}" ;;
        1) return 0 ;;
        *) fail "cannot determine deploy state ($1): ${BUSY_REASON}" ;;
    esac
}

exec 8>>"$LOCK" || fail "cannot open lock $LOCK"
flock -n 8 || skip "another registry-weekly run holds $LOCK"

check_idle "before"

WORK="$(mktemp -d /tmp/registry-weekly.XXXXXX)" || fail "mktemp failed"
trap 'rm -rf "$WORK"' EXIT

# ① 보호 목록 생성 — 실패하면 아무것도 바꾸지 않는다.
if ! timeout 120 python3 -I "$PROTECT_GEN" --output "$WORK/protected.txt"; then
    fail "protect list generation failed"
fi
local_sha="$(sha256sum "$WORK/protected.txt" | cut -d' ' -f1)"
entries="$(grep -cv '^#' "$WORK/protected.txt" || true)"
log "protect list generated entries=${entries} sha256=${local_sha}"

# ② 42 반영 — 직전 판 하나만 .prev 로 남기고 원자적으로 교체, sha256 비교.
remote_sha="$(timeout 60 ssh "${SSH_OPTS[@]}" "$HOST" \
    "set -e; umask 077; f='$REMOTE_PROTECT'; [ -f \"\$f\" ] && cp -p \"\$f\" \"\$f.prev\"; cat > \"\$f.new\"; chmod 600 \"\$f.new\"; mv \"\$f.new\" \"\$f\"; sha256sum \"\$f\"" \
    < "$WORK/protected.txt" | cut -d' ' -f1)" || fail "copy to ${HOST} failed"
[[ "$remote_sha" == "$local_sha" ]] || fail "sha256 mismatch local=${local_sha} remote=${remote_sha:-none}"
log "protect list installed on ${HOST} sha256 match"

# ③ 실행 직전 재확인 후 apply+gc. ssh 가 끊기면 원격은 SIGHUP 으로 안전 중단·복구한다.
check_idle "before-apply"
mkdir -p "$LOG_DIR" || fail "cannot create $LOG_DIR"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
out="$LOG_DIR/$stamp.out"; err="$LOG_DIR/$stamp.err"
log "apply start host=${HOST} log=${out}"
timeout -s TERM $((RUN_TIMEOUT + 300)) ssh "${SSH_OPTS[@]}" "$HOST" \
    "timeout -s TERM $RUN_TIMEOUT python3 $REMOTE_SCRIPT --apply --gc --gc-timeout $GC_TIMEOUT --protect-file $REMOTE_PROTECT" \
    >"$out" 2>"$err"
rc=$?
deleted="$(grep -c '"action": "deleted"' "$out" || true)"
children="$(grep -c '"action": "deleted-child"' "$out" || true)"
ls -1t "$LOG_DIR"/*.out 2>/dev/null | tail -n +13 | while read -r old; do rm -f "$old" "${old%.out}.err"; done
if (( rc != 0 )); then
    tail -n 5 "$err" | sed 's/^/  stderr: /'
    fail "apply rc=${rc} deleted=${deleted} children=${children}"
fi

# 사후 확인 — 레지스트리가 다시 응답하는가(116 터널 경유).
timeout 20 curl -fsS -m 10 -o /dev/null "$PROBE" || fail "registry probe failed after apply: ${PROBE}"
log "DONE deleted=${deleted} children=${children}"
exit 0
