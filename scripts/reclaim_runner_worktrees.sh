#!/usr/bin/env bash
# Reclaim expired, registered runner worktrees after preserving local work.
# 시간 기준(RUNNER_WT_RETENTION_HOURS, 하한 24h)은 '최소 보존 기간'을 보장하는 하한이다.
# 수량 상한(RUNNER_WT_MAX_KEEP)은 회전이 24h 보다 빨라 시간 기준이 못 지우는 잉여분을 자르는 상한이다.
#
# 즉시 회수 모드(RUNNER_WT_ONLY_JOB=<job_id> RUNNER_WT_ONLY_STATUS=<종료 상태>):
#   러너가 job 을 끝낸 직후 그 job 의 worktree 하나만 대상으로 한다. 시간·수량 기준을 건너뛰는 대신
#   "깨끗한 것"만 지운다 — 미커밋/ignored 변경, origin/main 에 없는 커밋, 열린 프로세스 중 하나라도
#   있으면 보존하고(기존 24h·patch 보존 정책으로 넘긴다) 아무것도 아카이브하지 않는다.
#   단, 재생성 가능한 ignored 캐시(__pycache__, .ruff_cache, .pytest_cache, .mypy_cache, .next, node_modules, *.pyc,
#   tsconfig.tsbuildinfo)만 남은 경우는 깨끗한 것으로 본다.
#   종료 상태(done|error|cancelled|rejected_done|failed)가 아니면(awaiting_approval 등) 손대지 않는다.
#   예외(RUNNER_WT_IMMEDIATE_ARCHIVE_DIRTY, 기본 1): 작업을 끝내지 못한 종료(error|cancelled|failed)는
#   미커밋·미추적·미병합 작업을 archive_dir 에 먼저 보존(번들 + 미추적 파일 내용까지 담은 패치, 검증 후 이동)하고 지운다.
#   2026-11-12 contabo14: error/cancelled 는 거의 항상 미커밋 변경이 있어 즉시 회수가 '깨끗하지 않음' 으로 보존했고,
#   폴더(260~290MB)가 24h 시간 기준까지 남았다. done/rejected_done 은 종전대로 깨끗한 것만 지운다.
#   폴더에 .preserve 파일이 있으면 어떤 모드에서도 지우지 않는다.
#   [최소 24시간 보존] error/cancelled/failed/rejected* 는 어떤 경로(시간 기준·수량 상한·즉시 회수)에서도
#   '완료 시각 + retention(하한 24h)' 이 지나기 전에는 지우지 않는다. 파일 mtime 은 근거가 아니다(완료 이후에도 갱신됨).
#   완료 시각을 모르면(완료 시각 없는 출처·빈 값·미래 값·즉시 실패 모드에서 RUNNER_WT_ONLY_COMPLETED_AT 미전달) 보존한다.
#   즉시 done 은 신선한 상태 파일의 done + 완료 최소 60분 경과 후 clean-only 검사를 적용한다.
#   전체 모드 done 은 DB done + phase done + 완료 3600초 경과 + origin/main 포함 + clean + 미사용을 모두 확인할 때만 회수한다.
# 주기 회수는 RECLAIM_V2_ENABLE_FILE이 있을 때만 실행한다. 파일이 없으면 후보 판정만 한다.
# RUNNER_WT_MAX_REMOVE_PER_SWEEP은 재시도와 수량 상한을 포함한 회차별 삭제 한도다(기본 20, 0=무제한).
set -euo pipefail

# Explicit timer budget overrides the environment; the runner still supplies 80s.
while (( $# )); do
    case "$1" in
        --budget-sec)
            [[ $# -ge 2 && "$2" =~ ^[0-9]+$ ]] || exit 2
            export RUNNER_WT_TOTAL_BUDGET="$2"; shift 2 ;;
        *) echo "[reclaim-wt] unknown argument: $1" >&2; exit 2 ;;
    esac
done
verdict_ttl="${RECLAIM_VERDICT_TTL_MIN:-360}"
dirty_grace="${RECLAIM_DIRTY_GRACE_HOURS:-72}"
[[ "$verdict_ttl" =~ ^[0-9]+$ && "$dirty_grace" =~ ^[0-9]+$ ]] || exit 2
verdict_dir="${RECLAIM_STATE_DIR:-/var/lib/aads-runner}/reclaim-verdicts"
skipped_cached=0
# Cache entries only suppress inspection. Failure never authorizes removal.
_verdict_key() {
    command -v sha256sum >/dev/null 2>&1 && command -v cut >/dev/null 2>&1 || return 1
    printf '%s' "$1" | sha256sum | cut -d ' ' -f1
}
_verdict_cached() {
    local key stamp verdict
    key="$(_verdict_key "$1")" || return 1
    [[ "$key" =~ ^[a-f0-9]{64}$ ]] || return 1
    read -r stamp verdict 2>/dev/null < "$verdict_dir/$key" || return 1
    [[ "$stamp" =~ ^[0-9]{1,11}$ && "$verdict" =~ ^(unclean|unknown_repo|archive_failed|ignored_noncache)$ ]] || return 1
    (( now >= 10#$stamp && now - 10#$stamp < verdict_ttl * 60 ))
}
_verdict_save() {
    [[ "${DRY_RUN:-0}" != 1 && -z "$only_job" && "$judge_only" == 0 ]] || return 0
    if _budget_exhausted; then return 0; fi
    local key tmp
    key="$(_verdict_key "$1")" || return 0
    [[ "$key" =~ ^[a-f0-9]{64}$ ]] || return 0
    mkdir -p -- "$verdict_dir" 2>/dev/null || return 0
    tmp="$(mktemp "$verdict_dir/.verdict.XXXXXX" 2>/dev/null)" || return 0
    if printf '%s %s\n' "$now" "$2" > "$tmp"; then
        mv -f -- "$tmp" "$verdict_dir/$key" 2>/dev/null || true
    fi
    rm -f -- "$tmp"
}

repo="${RUNNER_WT_REPO:-/root/aads/aads-server}"
retention="${RUNNER_WT_RETENTION_HOURS:-24}"
reclaimed=0 freed=0 archived=0 skipped_active=0 skipped_recent=0 skipped_unknown=0 skipped_unknown_repo=0 skipped_archive_failed=0
reclaimed_over_cap=0 preserved_unclean=0 preserved_marker=0
pinned=0 skipped_pin_failed=0
only_job="${RUNNER_WT_ONLY_JOB:-}"
inspected=0 candidates=0 judge_only=0
max_remove="${RUNNER_WT_MAX_REMOVE_PER_SWEEP:-20}"
if [[ -z "$only_job" ]]; then
    [[ -f "${RECLAIM_V2_ENABLE_FILE:-/var/lib/aads-runner/reclaim-v2.enabled}" ]] || judge_only=1
    if [[ ! "$max_remove" =~ ^[0-9]{1,9}$ ]]; then
        echo "[reclaim-wt] invalid RUNNER_WT_MAX_REMOVE_PER_SWEEP: $max_remove" >&2
        exit 2
    fi
    max_remove=$((10#$max_remove))
fi
_sweep_cap_reached() { (( max_remove > 0 && reclaimed >= max_remove )); }
only_status="${RUNNER_WT_ONLY_STATUS:-}"
only_phase="${RUNNER_WT_ONLY_PHASE-__unset__}"
only_detail="${RUNNER_WT_ONLY_ERROR_DETAIL:-}"
only_is_rework="${RUNNER_WT_ONLY_IS_REWORK:-0}"
only_completed="${RUNNER_WT_ONLY_COMPLETED_AT:-}"
allow_dirty_archive=0
# 호출자가 넘긴(또는 표식에서 읽은) only_status/only_phase/only_detail/only_is_rework 로 즉시 아카이브 허용 여부를 정한다.
_compute_allow_dirty() {
    allow_dirty_archive=0
    if [[ "${RUNNER_WT_IMMEDIATE_ARCHIVE_DIRTY:-1}" == 1 ]]; then
        case "$only_status" in error|cancelled|failed) allow_dirty_archive=1 ;; esac
    fi
    # 산출물 재사용이 예정된 phase 는 즉시 아카이브·삭제하지 않는다(종전: 깨끗하면 삭제, 아니면 24h 시간 기준까지 보존).
    #  - review_failed: 러너가 "ARTIFACT_MAX_AGE_HOURS 시간 보존 후 자동 회수" 라고 안내한다(오판 가능성).
    #  - push_stale_base / deploy_isolated_*: pipeline_auto_rework.AUTO_REWORK_FAILURE_PHASES — 자동 재작업이 부모 산출물을 쓴다.
    #  - review_hold*: 검수 판정·재검수 대기(review-hold-sweeper). 상태는 review_hold 라 이미 비종료지만 error 로 끝난 변종도 포함.
    #  - is_rework_candidate: pipeline_auto_rework.is_request_changes_failure 와 동치인 SQL 판정 결과(stale_base 등 포함)가 1이면 재작업 대상.
    #  - fail-closed: phase 를 알 수 없으면(미전달 __unset__, 조회 실패 __unknown__) 삭제를 허용하지 않는다.
    case "$only_phase" in
        __unset__|__unknown__|review_failed|review_hold|review_hold_*|push_stale_base|deploy_isolated_push_state|deploy_isolated_stale_approval|ai_review)
            allow_dirty_archive=0 ;;
        error)
            case "$only_detail" in
                deploy_isolated_stale_approval*) allow_dirty_archive=0 ;;
                deploy_isolated_push_state*)
                    if [[ "$only_detail" == *stale_base* && "$only_detail" != *fetch_fail* ]]; then allow_dirty_archive=0; fi ;;
            esac ;;
    esac
    if [[ "$only_is_rework" == "1" || "$only_is_rework" == "t" || "$only_is_rework" == "true" ]]; then
        allow_dirty_archive=0
    fi
}
_compute_allow_dirty
archive_max_mb="${RUNNER_WT_ARCHIVE_MAX_PATCH_MB:-50}"
if [[ ! "$archive_max_mb" =~ ^[0-9]+$ ]]; then
    echo "[reclaim-wt] invalid RUNNER_WT_ARCHIVE_MAX_PATCH_MB: $archive_max_mb" >&2
    exit 2
fi
if [[ -n "$only_completed" && ! "$only_completed" =~ ^[0-9]{1,11}$ ]]; then
    only_completed=""   # 형식 불명 → 시간 불명으로 취급(보존)
fi
if [[ -n "$only_job" && ! "$only_job" =~ ^runner-[0-9a-zA-Z_-]+$ ]]; then
    echo "[reclaim-wt] invalid RUNNER_WT_ONLY_JOB: $only_job" >&2
    exit 2
fi
if [[ ! "$retention" =~ ^[0-9]+$ ]]; then
    echo "[reclaim-wt] invalid RUNNER_WT_RETENTION_HOURS: $retention" >&2
    exit 2
fi
(( retention < 24 )) && retention=24
unknown_retention="${RUNNER_WT_UNKNOWN_RETENTION_HOURS:-168}"
if [[ ! "$unknown_retention" =~ ^[0-9]+$ ]]; then
    echo "[reclaim-wt] invalid RUNNER_WT_UNKNOWN_RETENTION_HOURS: $unknown_retention" >&2
    exit 2
fi

# 단일 실행 잠금 (AADS-RECLAIM-SINGLE-INSTANCE-LOCK-R4). 주기 회수·즉시 회수·재시도 표식이 같은 폴더를 동시에 지우지 못하게 한다.
#   주기 모드: flock -n — 이미 잡혀 있으면 skipped_locked 로 아무것도 지우지 않고 rc=0.
#   즉시 모드: flock -w RUNNER_WT_LOCK_WAIT_SEC(기본 5) — 못 잡으면 폴더를 보존하고 result=preserved reason=locked.
#   fail-closed: flock 명령 부재(reason=lock_unavailable)·잠금 디렉터리 없음·파일 생성/획득 실패(reason=lock_failed)는 아무것도 지우지 않는다.
#   잠금 디렉터리가 없어도 /tmp 로 대체하지 않는다(/tmp 는 다른 사용자가 같은 이름을 선점할 수 있다).
#   fd 는 이 프로세스가 끝나면(timeout 으로 죽는 경우 포함) 커널이 닫아 잠금이 풀린다. 백그라운드 자식은 두지 않는다(R-BG).
#   bash 의 {fd} 는 exec 시 자식에게 상속된다 — 아래 timeout 래퍼가 잠금 fd 를 닫고 실행해, 데몬화하는 자식(git gc --auto 등)이 잠금을 쥐고 남지 못하게 한다.
#   시간 예산(SECONDS)은 잠금 획득 후부터 센다.
lock_file="${RUNNER_WT_LOCK_FILE:-/run/lock/aads-reclaim-runner-worktrees.lock}"
lock_wait="${RUNNER_WT_LOCK_WAIT_SEC:-5}"
if [[ ! "$lock_wait" =~ ^[0-9]{1,4}$ ]]; then
    echo "[reclaim-wt] invalid RUNNER_WT_LOCK_WAIT_SEC: $lock_wait" >&2
    exit 2
fi
lock_state=ok lock_fd="" lock_dir="."
[[ "$lock_file" != */* ]] || lock_dir="${lock_file%/*}"
[[ -n "$lock_dir" ]] || lock_dir=/
if ! command -v flock >/dev/null 2>&1; then
    lock_state=lock_unavailable
elif [[ ! -d "$lock_dir" ]] || ! { exec {lock_fd}>>"$lock_file"; } 2>/dev/null; then
    lock_state=lock_failed
else
    lock_rc=0
    if [[ -n "$only_job" ]]; then
        flock -E 200 -w "$lock_wait" "$lock_fd" || lock_rc=$?
    else
        flock -E 200 -n "$lock_fd" || lock_rc=$?
    fi
    case "$lock_rc" in
        0) ;;
        200) lock_state=locked ;;
        *) lock_state=lock_failed ;;
    esac
    if [[ "$lock_state" == ok ]]; then
        timeout() { command timeout "$@" {lock_fd}>&-; }
        SECONDS=0
    else
        exec {lock_fd}>&-
        lock_fd=""
    fi
fi
if [[ -z "$only_job" && "$lock_state" != ok ]]; then
    if [[ "$lock_state" == locked ]]; then
        echo "[reclaim-wt] skipped_locked lock=$lock_file"
        exit 0
    fi
    echo "[reclaim-wt] preserved_all reason=$lock_state lock=$lock_file (nothing removed)" >&2
    exit 1
fi

# The hourly cron does not inherit the runner service's EnvironmentFile.
# Read only this numeric setting, without sourcing credentials or shell code.
runner_env="${RUNNER_WT_ENV_FILE:-/root/.config/aads-runner.env}"
configured_age="${ARTIFACT_MAX_AGE_HOURS:-}"
if [[ -f "$runner_env" ]]; then
    file_age="$(sed -nE "s/^[[:space:]]*(export[[:space:]]+)?ARTIFACT_MAX_AGE_HOURS=['\"]?([0-9]+)['\"]?[[:space:]]*(#.*)?$/\2/p" "$runner_env" | tail -1)"
    if [[ "$file_age" =~ ^[0-9]+$ ]]; then
        (( file_age > retention )) && retention="$file_age"
    fi
fi
if [[ "$configured_age" =~ ^[0-9]+$ ]] && (( configured_age > retention )); then
    retention="$configured_age"
fi
# 0 disables the count cap (age-only behavior). Environment wins over the env file.
max_keep_env="${RUNNER_WT_MAX_KEEP-}"
if [[ -n "$max_keep_env" && ! "$max_keep_env" =~ ^[0-9]+$ ]]; then
    echo "[reclaim-wt] invalid RUNNER_WT_MAX_KEEP: $max_keep_env" >&2
    exit 2
fi
max_keep=12
if [[ -f "$runner_env" ]]; then
    file_keep="$(sed -nE "s/^[[:space:]]*(export[[:space:]]+)?RUNNER_WT_MAX_KEEP=['\"]?([0-9]+)['\"]?[[:space:]]*(#.*)?$/\2/p" "$runner_env" | tail -1)"
    [[ "$file_keep" =~ ^[0-9]+$ ]] && max_keep=$((10#$file_keep))
fi
[[ -n "$max_keep_env" ]] && max_keep=$((10#$max_keep_env))
archive_dir="${RUNNER_WT_ARCHIVE_DIR:-/root/aads/aads-server/.runner_archive}"
archive_max_age="${RUNNER_WT_ARCHIVE_MAX_AGE_DAYS:-14}"
if [[ ! "$archive_max_age" =~ ^[0-9]+$ ]] || (( archive_max_age < 1 )); then
    echo "[reclaim-wt] invalid RUNNER_WT_ARCHIVE_MAX_AGE_DAYS: $archive_max_age" >&2
    exit 2
fi
repo_real="$(cd "$repo" && pwd -P 2>/dev/null)" || repo_real=""
compose_real=""
deploy_real=""
if [[ -d "${COMPOSE_DIR:-}" ]]; then compose_real="$(cd "$COMPOSE_DIR" && pwd -P)"; fi
if [[ -d "${AADS_DEPLOY_WORKTREE:-}" ]]; then deploy_real="$(cd "$AADS_DEPLOY_WORKTREE" && pwd -P)"; fi

if command -v lsof >/dev/null 2>&1; then
    process_probe=lsof
elif command -v fuser >/dev/null 2>&1; then
    process_probe=fuser
else
    process_probe=none
    echo "[reclaim-wt] warning: lsof/fuser unavailable; process check unavailable, preserving candidates" >&2
fi

# 단일 실행 전체 시간 예산(RUNNER_WT_TOTAL_BUDGET, 초, 기본 270, 0=무제한). Git 호출(_wt_git)뿐 아니라
# DB 조회·프로세스 검사(python/lsof/find/fuser 반복)·find/du·아카이브 반복·scratch 청소 모두 이 한 예산을 쓴다.
#   _budget_cap <기본초> [최소 잔여초]: TERM 시한을 min(기본초, 남은 예산 - 종료유예) 으로 _cap_secs 에 담는다.
#     모든 외부 검사는 `timeout -k "$_kill_grace" "$_cap_secs"` 로 돈다 — TERM 을 무시하는 프로세스도 KILL 로 끝낸다.
#     종료 유예(_kill_grace, 1초)는 같은 잔여 예산에 포함되므로 TERM 시한 + 유예가 전체 예산을 넘지 않는다.
#     종료유예를 뺀 잔여 예산이 최소치(기본 1초) 미만이면 budget_expired=1 로 표시하고 실패(1)를 돌려준다.
#     _cap_secs 는 성공(0) 시 항상 1 이상이다 — timeout 0(무제한)으로 떨어지지 않는다. 총 예산 0 만 기존대로 무제한이다.
#   timeout 124(TERM 시한)만 제한 재시도한다. 137(KILL)·143(TERM 신호 종료)은 재시도 없이 즉시 실패(_wt_reason=killed)한다.
#   어느 쪽이든 "검사 불완전" 이며 후보는 보존한다(삭제하지 않는다).
#   만료되면 진행 중 후보와 남은 후보를 모두 보존하고 정상 종료(exit 0)한다. 검증 안 된 worktree 는 지우지 않는다.
budget_expired=0 _cap_secs=0 _kill_grace=1 _no_db_warned=0
_budget_cap() {
    local want="$1" minimum="${2:-1}" total="${RUNNER_WT_TOTAL_BUDGET:-270}" left
    [[ "$total" =~ ^[0-9]+$ ]] || total=270
    _cap_secs="$want"
    (( total > 0 )) || return 0
    left=$(( total - SECONDS - _kill_grace ))
    if (( left < minimum )); then
        budget_expired=1 _cap_secs=0
        return 1
    fi
    (( want > left )) && _cap_secs="$left"
    return 0
}
_budget_exhausted() {
    (( budget_expired )) && return 0
    ! _budget_cap 1
}

# Query once for the whole run. Unknown job status is preserved by default.
declare -A job_status=() job_phase=() job_completed=() job_rework=() job_ambiguous=()
declare -A job_commit=()
db_rows=""
db_ready=0
status_source=none
# Completed jobs move to pipeline_jobs_archive after a few hours; archived rows
# keep their original status in row_data. Prefer a live row if both exist.
sql="SELECT job_id || '|' || status || '|' || COALESCE(phase, '') || '|' || COALESCE(EXTRACT(EPOCH FROM completed_at)::bigint::text, '') || '|' || CASE WHEN COALESCE(error_detail, '') = '' THEN '' ELSE 'protected' END || '|' || COALESCE(commit_hash, '') FROM pipeline_jobs WHERE job_id LIKE 'runner-%'
UNION ALL
SELECT a.job_id || '|' || (a.row_data->>'status') || '|' || COALESCE(a.row_data->>'phase', '') || '|' || COALESCE(EXTRACT(EPOCH FROM (a.row_data->>'completed_at')::timestamptz)::bigint::text, '') || '|' || CASE WHEN COALESCE(a.row_data->>'error_detail', '') = '' THEN '' ELSE 'protected' END || '|' || COALESCE(a.row_data->>'commit_hash', '') FROM pipeline_jobs_archive a
WHERE a.job_id LIKE 'runner-%'
AND NOT EXISTS (SELECT 1 FROM pipeline_jobs p WHERE p.job_id = a.job_id)"
# 즉시 회수 모드는 호출자(러너)가 종료 상태를 넘기므로 DB 를 조회하지 않는다.
# 접속 정보는 러너(_cleanup_old_artifacts)가 PG* / PG_CONTAINER 환경변수로 넘긴다.
# 원격 러너(contabo14)에는 aads-postgres 컨테이너가 없고 로컬 소켓의 DB 는 다른 DB 라서,
# PGHOST 가 주어지면 -h/-p/-U/-d 를 명시해야 한다. 비밀번호는 PGPASSWORD 환경변수로만 받는다(인자 금지).
# PG_CONTAINER 가 미설정이면 기본 aads-postgres(contabo116 기존 동작), 빈 문자열로 명시되면
# DB_MODE=psql 러너가 "컨테이너 없음"을 뜻하므로 docker 조회를 건너뛰고 PG* 로 지정한 DB 만 본다.
pg_container="${PG_CONTAINER-aads-postgres}"
psql_args=()
if [[ -n "${PGHOST:-}" ]]; then
    psql_args+=(-h "$PGHOST")
    [[ -n "${PGPORT:-}" ]] && psql_args+=(-p "$PGPORT")
    [[ -n "${PGUSER:-}" ]] && psql_args+=(-U "$PGUSER")
    [[ -n "${PGDATABASE:-}" ]] && psql_args+=(-d "$PGDATABASE")
fi
if [[ -n "$only_job" ]]; then
    :
elif [[ -n "$pg_container" ]] && command -v docker >/dev/null 2>&1 && _budget_cap 10 && db_rows="$(timeout -k "$_kill_grace" "$_cap_secs" docker exec "$pg_container" psql -U "${PGUSER:-aads}" -d "${PGDATABASE:-aads}" -X -qAtc "$sql" 2>/dev/null)"; then
    db_ready=1
elif command -v psql >/dev/null 2>&1 && _budget_cap 10 && db_rows="$(timeout -k "$_kill_grace" "$_cap_secs" psql ${psql_args[@]+"${psql_args[@]}"} -X -qAtc "$sql" 2>/dev/null)"; then
    db_ready=1
fi
if (( db_ready )); then
    status_source=db
elif [[ -n "${RUNNER_WT_STATUS_FILE:-}" ]]; then
    status_max_age="${RUNNER_WT_STATUS_MAX_AGE_MIN:-120}"
    if [[ ! "$status_max_age" =~ ^[0-9]+$ ]]; then
        echo "[reclaim-wt] invalid RUNNER_WT_STATUS_MAX_AGE_MIN" >&2
        exit 2
    fi
    # Read a single inode: an atomic exporter replacement cannot mix generations.
    if [[ -f "$RUNNER_WT_STATUS_FILE" && -r "$RUNNER_WT_STATUS_FILE" ]] && { exec {status_fd}< "$RUNNER_WT_STATUS_FILE"; } 2>/dev/null; then
        status_mtime="$(stat -Lc %Y "/proc/$$/fd/$status_fd" 2>/dev/null)" || status_mtime=0
        status_now="$(date +%s)"
        if [[ "$status_mtime" =~ ^[0-9]+$ ]] && (( status_mtime > 0 && status_now - status_mtime <= 10#$status_max_age * 60 )); then
            invalid_rows=0
            while IFS= read -r row || [[ -n "$row" ]]; do
                # 2열과 4열(job_id|status|phase|completed_epoch)을 모두 받는다.
                if [[ "$row" =~ ^(runner-[0-9a-zA-Z_-]+)\|([a-z][a-z0-9_]*)(\|([a-z0-9_]*)\|([0-9]{0,11}))?$ ]]; then
                    [[ -z "$only_job" || "${BASH_REMATCH[1]}" == "$only_job" ]] || continue
                    [[ -z "${job_status[${BASH_REMATCH[1]}]:-}" ]] || job_ambiguous["${BASH_REMATCH[1]}"]=1
                    job_status["${BASH_REMATCH[1]}"]="${BASH_REMATCH[2]}"
                    # 같은 id 가 다시 나오면 이전 완료 시각을 남기지 않는다.
                    job_phase["${BASH_REMATCH[1]}"]="${BASH_REMATCH[4]:-}"
                    job_completed["${BASH_REMATCH[1]}"]="${BASH_REMATCH[5]:-}"
                    db_ready=1
                else
                    invalid_rows=$((invalid_rows + 1))
                fi
            done <&$status_fd
            (( invalid_rows == 0 )) || echo "[reclaim-wt] status file skipped invalid rows=$invalid_rows" >&2
            if (( db_ready )); then status_source=file; fi
        fi
        exec {status_fd}<&-
    fi
fi
if (( db_ready )) && [[ "$status_source" == db ]]; then
    while IFS='|' read -r id status phase completed detail commit_hash; do
        [[ "$id" =~ ^runner-[0-9a-zA-Z_-]+$ && -n "$status" ]] || continue
        job_phase["$id"]="$phase"; job_completed["$id"]="$completed"; job_rework["$id"]="$detail"
        job_status["$id"]="$status"
        job_commit["$id"]="$commit_hash"
    done <<< "$db_rows"
elif (( ! db_ready )) && [[ -z "$only_job" ]]; then
    echo "[reclaim-wt] DB unavailable; preserving unknown jobs by default (tried: docker=${pg_container:-none}, psql=${PGHOST:-local-socket}${PGPORT:+:$PGPORT})" >&2
fi

# 가장 최근 _path_busy 가 busy 로 판정한 근거(즉시 회수 로그·표식용). 형식: "pid/comm/필드[,pid/comm/필드…]" 최대 5개.
#   필드: environ|cmdline|cwd|fd|probe_timeout|probe_unavailable. busy 가 아니면 빈 값. 판정 기준은 근거 기록 도입 전과 같다.
_busy_info=""
_path_busy() {
    # Byte-safe /proc scan: any incomplete inspection preserves the candidate.
    _busy_info=""
    local py_out="" py_rc=0
    _budget_cap 15 || { _busy_info="-/-/probe_timeout"; return 0; }
    py_out="$(timeout -k "$_kill_grace" "$_cap_secs" python3 -c "$_busy_py" 3<<< "$1")" || py_rc=$?
    _path_busy_rest "$1" "$py_rc" "$py_out"
}
_busy_py=""
read -r -d '' _busy_py <<'PROC' || true
import os
from pathlib import Path
import re
import sys
needle = os.read(3, 65536).rstrip(b'\n')
found = []
def report(pid, comm, field):
    comm = re.sub(r'[^A-Za-z0-9_.:+-]', '_', comm)[:32] or '-'
    found.append(f'{pid}/{comm}/{field}')
try:
    for proc in Path('/proc').iterdir():
        if not proc.name.isdigit() or int(proc.name) == os.getpid():
            continue
        try:
            hit = None
            for field in ('cmdline', 'environ'):
                if needle in (proc / field).read_bytes():
                    hit = field
                    break
            if hit is None:
                for kind, link in [('cwd', proc / 'cwd'), *(('fd', f) for f in (proc / 'fd').iterdir())]:
                    try:
                        value = os.fsencode(os.readlink(link))
                    except FileNotFoundError:
                        continue
                    if value == needle or value.startswith(needle + b'/') or value == needle + b' (deleted)':
                        hit = kind
                        break
            if hit is not None:
                try:
                    comm = (proc / 'comm').read_text().strip()
                except OSError:
                    comm = '-'
                report(proc.name, comm, hit)
                if len(found) >= 5:
                    break
        except (FileNotFoundError, ProcessLookupError):
            continue
except OSError:
    found = (found + ['-/-/probe_unavailable'])[:5]
if found:
    print(','.join(found))
    sys.exit(1)
PROC
_path_busy_rest() {
    local py_rc="$2" py_out="$3"
    if (( py_rc == 1 )) && [[ -n "$py_out" ]]; then
        _busy_info="$py_out"; return 0
    elif (( py_rc != 0 )); then
        case "$py_rc" in 1) _busy_info="-/-/probe_unavailable" ;; *) _busy_info="-/-/probe_timeout" ;; esac
        return 0
    fi
    # Returns 0 (busy) unless the probe positively reports no open files.
    local path="$1" probe_rc=0 probe_list entry rc
    if [[ "$process_probe" == none ]]; then _busy_info="-/-/probe_unavailable"; return 0; fi
    if [[ "$process_probe" == lsof ]]; then
        _budget_cap 5 || { _busy_info="-/-/probe_timeout"; return 0; }
        timeout -k "$_kill_grace" "$_cap_secs" lsof +D "$path" >/dev/null 2>&1 || probe_rc=$?
    else
        # fuser on the directory alone misses open files below it.
        # Check every path and treat an incomplete traversal as busy.
        _budget_cap 15 || { _busy_info="-/-/probe_timeout"; return 0; }
        probe_list="$(mktemp)" || { _busy_info="-/-/probe_unavailable"; return 0; }
        if ! timeout -k "$_kill_grace" "$_cap_secs" find "$path" -xdev -print0 > "$probe_list" 2>/dev/null; then
            probe_rc=124
        else
            while IFS= read -r -d '' entry; do
                # 파일마다 남은 예산을 다시 확인한다(파일 수 × 1초가 예산을 넘지 못하게). 만료는 busy.
                _budget_cap 1 || { probe_rc=124; break; }
                if timeout -k "$_kill_grace" "$_cap_secs" fuser "$entry" >/dev/null 2>&1; then
                    probe_rc=0
                    break
                else
                    rc=$?
                    if (( rc != 1 )); then probe_rc=124; break; fi
                fi
                probe_rc=1
            done < "$probe_list"
        fi
        rm -f -- "$probe_list"
    fi
    if [[ "$probe_rc" == 1 ]]; then return 1; fi
    case "$probe_rc" in 0) _busy_info="-/${process_probe}/fd" ;; 124|137|143) _busy_info="-/${process_probe}/probe_timeout" ;; *) _busy_info="-/${process_probe}/probe_unavailable" ;; esac
    return 0
}

# git 호출 공통 래퍼(조회·아카이브·worktree remove 전부). 사용: _wt_git <대상> <git 인자...>
#   대상: 변수 이름(표준출력을 담는다) | ">파일"(표준출력을 그 파일로) | "-"(버린다). 호출은 서브셸 밖에서 한다.
#   환경변수 접두(GIT_INDEX_FILE=… _wt_git …, _WT_GIT_ARCHIVE=1 _wt_git …)는 이 호출에만 적용된다.
# 제한 시간(우선순위): ① RUNNER_WT_GIT_TIMEOUT(운영자 지정, 모든 호출에 동일 적용 — 아카이브 호출 포함)
#   ② 아카이브 호출(_WT_GIT_ARCHIVE=1 접두)만 RUNNER_WT_ARCHIVE_GIT_TIMEOUT(기본 90초) ③ 그 밖은 60초.
#   RUNNER_WT_GIT_TIMEOUT 을 지정하면 RUNNER_WT_ARCHIVE_GIT_TIMEOUT 보다 항상 우선한다. nice/ionice 최저 우선순위. 시간 초과(124)만 1회 재시도.
# 실패하면 _wt_rc / _wt_reason(timeout|git_error|budget) / _wt_err(첫 줄 200자) 를 남긴다.
# 전체 시간 예산 RUNNER_WT_TOTAL_BUDGET(초, 기본 270 = 가장 짧은 호출자 cron 의 timeout 300 보다 작게):
#   종료 유예를 뺀 잔여 예산이 조회 5초, 아카이브·고정·삭제 15초 미만이면 reason=budget 으로 보존한다.
#   최소치는 설정된 제한 시간과 독립적이다. 줄인 제한 시간에서 발생한 124는 재시도하지 않는다. 총예산 0은 무제한이다.
# 2026-11-30 contabo14: 5초 고정 + stderr 폐기라 고부하 시간 초과인지 git 오류인지 로그에 남지 않았다.
_wt_rc=0 _wt_reason="" _wt_err=""
wt_archive_min=15
_wt_git_fail_desc() { printf 'rc=%s reason=%s%s' "$_wt_rc" "$_wt_reason" "${_wt_err:+ err=$_wt_err}"; }
_wt_git() {
    local target="$1"; shift
    local limit="${RUNNER_WT_GIT_TIMEOUT:-}" fallback=60 grace="$_kill_grace" attempt out errf rc line
    local minimum="${_WT_GIT_MIN:-5}"
    if [[ " $* " == *" worktree remove "* || " $* " == *" update-ref "* ]]; then
        minimum="$wt_archive_min"
    fi
    if [[ "${_WT_GIT_ARCHIVE:-0}" == 1 ]]; then
        minimum="$wt_archive_min"
        fallback="${RUNNER_WT_ARCHIVE_GIT_TIMEOUT:-90}"
        [[ "$fallback" =~ ^[0-9]+$ && "$fallback" -gt 0 ]] || fallback=90
    fi
    [[ "$limit" =~ ^[0-9]+$ && "$limit" -gt 0 ]] || limit="$fallback"
    local -a prefix=()
    command -v nice >/dev/null 2>&1 && prefix+=(nice -n 19)
    command -v ionice >/dev/null 2>&1 && prefix+=(ionice -c3)
    _wt_rc=0 _wt_reason="" _wt_err=""
    for attempt in 1 2; do
        if ! _budget_cap "$limit" "$minimum"; then
            _wt_rc=124 _wt_reason=budget _wt_err="remaining time below minimum=$minimum + kill grace=$grace"
            return 1
        fi
        errf="$(mktemp 2>/dev/null)" || errf=/dev/null
        out=""
        case "$target" in
            -) timeout -k "$grace" "$_cap_secs" ${prefix[@]+"${prefix[@]}"} git "$@" >/dev/null 2>"$errf" && rc=0 || rc=$? ;;
            \>*) timeout -k "$grace" "$_cap_secs" ${prefix[@]+"${prefix[@]}"} git "$@" >"${target:1}" 2>"$errf" && rc=0 || rc=$? ;;
            *) out="$(timeout -k "$grace" "$_cap_secs" ${prefix[@]+"${prefix[@]}"} git "$@" 2>"$errf")" && rc=0 || rc=$?
               printf -v "$target" '%s' "$out" ;;
        esac
        line=""
        IFS= read -r line < "$errf" 2>/dev/null || true
        [[ "$errf" == /dev/null ]] || rm -f "$errf" 2>/dev/null || true
        if (( rc == 0 )); then
            _wt_rc=0
            return 0
        fi
        # Redact the entire diagnostic if a credential-like fragment is present.
        case "${line,,}" in
            *token*|*password*|*secret*|*authorization*|*sk-*|*://*@*) line='[redacted credential diagnostic]' ;;
        esac
        _wt_rc=$rc _wt_err="${line:0:200}"
        # 재시도 후보는 timeout 124(TERM 시한)뿐이다. 137(KILL)·143(TERM 신호 종료)은 재시도하지 않고
        # 바로 실패한다(_wt_reason=killed) — 일반 실패 재시도 금지 기준. 후보는 보존된다.
        if (( rc == 124 )); then
            _wt_reason=timeout
            if (( _cap_secs < limit )); then
                budget_expired=1
                return 1
            fi
            continue
        fi
        if (( rc == 137 || rc == 143 )); then
            if (( _cap_secs < limit )); then budget_expired=1; fi
            _wt_reason=killed
            return 1
        fi
        _wt_reason=git_error
        return 1
    done
    return 1
}

# Archive local work, then remove one worktree. Returns 0 only when removed.
# cap_pass=1: the caller already probed for open files and the status gate.
# clean_only=1: remove only when nothing needs archiving (no dirty/ignored files, no unmerged commits).
# du 측정(size/archive 공용 단일 경로). du 의 stdout 을 임시파일에 받은 뒤 **파일의 원시 바이트를 python 으로 직접 읽어** 검증한다.
# 쉘 문자열로 바꾸지 않는다 — Bash 는 NUL 을 조용히 버리고($(...) 경고만 남김), 후행 개행·추가 바이트 보정용 printf 가
# 읽기 실패(cat rc)를 가려 성공으로 만든 사례가 있었다(reclaim.du_capture_normalizes_invalid_bytes).
# 계약: 요청한 경로마다 정확히 "<정수 1~12자리>TAB<요청 경로 그대로>LF" 한 레코드, 그 외 바이트(NUL·빈 행·추가 행·접미사·중복·누락) 없음.
# 인자: <du 플래그> <경로>... — 성공(0) 시 _du_sum 에 합계. 실패(1) 시 _du_rc(du/timeout 의 원시 rc), _du_vrc(검증기 rc), _du_reason 을 남긴다.
# 검증기도 timeout -k 안에서 돌고(전체 예산·강제 종료 계약 포함), 임시파일 생성·읽기·검증기 실행 실패는 모두 실패다. 실패는 삭제 근거가 아니다.
_du_validator_py='
import os, re, sys
try:
    with open(sys.argv[1], "rb") as fh:
        data = fh.read()
except OSError:
    sys.exit(4)
want = [os.fsencode(a) for a in sys.argv[2:]]
if not want or b"\0" in data or not data.endswith(b"\n"):
    sys.exit(3)
lines = data[:-1].split(b"\n")
if len(lines) != len(want):
    sys.exit(3)
total = 0
for line, path in zip(lines, want):
    num, sep, rest = line.partition(b"\t")
    if sep != b"\t" or rest != path or not re.fullmatch(rb"[0-9]{1,12}", num):
        sys.exit(3)
    total += int(num)
sys.stdout.write("%d\n" % total)
'
_du_measure() {
    local flag="$1" tmp out
    shift
    _du_sum=0 _du_rc=0 _du_vrc=0 _du_reason=""
    tmp="$(mktemp)" || { _du_rc=125 _du_reason=du_failed; return 1; }
    timeout -k "$_kill_grace" "$_cap_secs" du "$flag" -- "$@" >"$tmp" 2>/dev/null || _du_rc=$?
    if (( _du_rc != 0 )); then
        rm -f -- "$tmp"
        _du_reason=du_failed
        return 1
    fi
    if ! _budget_cap 10; then
        rm -f -- "$tmp"
        _du_reason=time_budget_exhausted_before_validation
        return 1
    fi
    out="$(timeout -k "$_kill_grace" "$_cap_secs" python3 -I -c "$_du_validator_py" "$tmp" "$@" 2>/dev/null)" || _du_vrc=$?
    rm -f -- "$tmp"
    if (( _du_vrc != 0 )) || [[ ! "$out" =~ ^[0-9]+$ ]]; then
        (( _du_vrc != 0 )) || _du_vrc=5
        _du_reason=malformed_or_empty_output
        return 1
    fi
    _du_sum="$out"
    return 0
}

# Probe before creating patches/bundles. Every incomplete probe preserves work.
_archive_preflight() {
    local _WT_GIT_MIN="$wt_archive_min"
    local path="$1" needs_bundle="$2" merge_base="$3" probe commits=0 ok=1
    if (( needs_bundle )); then
        if [[ -z "$merge_base" ]]; then
            echo "[reclaim-wt] archive preflight failed: missing merge base: $path" >&2
            return 1
        fi
        _wt_git commits -C "$path" rev-list --count "$merge_base..HEAD" || {
            echo "[reclaim-wt] archive preflight failed (commit count): $path $(_wt_git_fail_desc)" >&2
            return 1
        }
        [[ "$commits" =~ ^[0-9]+$ ]] || {
            echo "[reclaim-wt] archive preflight failed (invalid commit count): $path" >&2
            return 1
        }
    fi
    probe="$(mktemp -d)" || return 1
    _wt_git ">$probe/worktree" -C "$path" diff --name-only -z HEAD || ok=0
    _wt_git ">$probe/staged" -C "$path" diff --cached --name-only -z HEAD || ok=0
    _wt_git ">$probe/untracked" -C "$path" ls-files -o --exclude-standard -z || ok=0
    if (( ok )) && _budget_cap 10; then
        timeout -k "$_kill_grace" "$_cap_secs" df -Pk "$archive_dir" > "$probe/df" || ok=0
    else
        ok=0
    fi
    if (( ok )) && _budget_cap 15; then
        timeout -k "$_kill_grace" "$_cap_secs" python3 -I - "$path" "$probe" "$commits" \
            "${RECLAIM_ARCHIVE_MAX_MB:-200}" "${RECLAIM_ARCHIVE_MIN_FREE_MB:-5120}" <<'SPACE' || ok=0
import os
from pathlib import Path
import re
import sys

try:
    root, probe, commits, maximum, minimum = sys.argv[1:]
    if any(not re.fullmatch(r'[0-9]{1,12}', v) for v in (commits, maximum, minimum)):
        raise ValueError('invalid archive space limit or commit count')
    names = set()
    for kind in ('worktree', 'staged', 'untracked'):
        data = (Path(probe) / kind).read_bytes()
        if data and not data.endswith(b'\0'):
            raise ValueError('incomplete dirty file list')
        names.update(data.split(b'\0'))
    dirty_bytes = 0
    for name in names - {b''}:
        try:
            dirty_bytes += os.lstat(os.path.join(os.fsencode(root), name)).st_size
        except FileNotFoundError:
            pass  # Deleted paths have no worktree content to archive.
    rows = (Path(probe) / 'df').read_text().splitlines()
    fields = rows[1].split(maxsplit=5) if len(rows) == 2 else []
    if len(fields) != 6 or any(not v.isdigit() for v in fields[1:4]):
        raise ValueError('invalid df available-space output')
    free = int(fields[3]) * 1024
    # Allow for multiple text/binary patches and estimate 1 MiB per unmerged commit.
    estimated = dirty_bytes * 4 + int(commits) * 1024 * 1024 + 64 * 1024
    if estimated > int(maximum) * 1024 * 1024:
        raise ValueError(f'estimated archive {estimated} bytes exceeds maximum {maximum} MiB')
    if free - estimated < int(minimum) * 1024 * 1024:
        raise ValueError(f'free after archive {free - estimated} bytes below minimum {minimum} MiB')
    print(f'[reclaim-wt] archive preflight dirty_bytes={dirty_bytes} commits={commits} estimated_bytes={estimated} free_bytes={free}')
except (OSError, ValueError) as exc:
    print(f'[reclaim-wt] archive preflight failed: {exc}', file=sys.stderr)
    sys.exit(1)
SPACE
    else
        ok=0
    fi
    rm -rf -- "$probe"
    if (( ! ok )); then
        echo "[reclaim-wt] archive preflight failed (space/size probe): $path" >&2
        return 1
    fi
}

# 기존 산출물 ref를 보존한다. 조회와 생성 사이에 다른 프로세스가 ref를
# 만들어도 old SHA를 0으로 지정한 update-ref는 기존 값을 덮어쓰지 않는다.
_pin_artifact() {
    local _WT_GIT_MIN="$wt_archive_min"
    local common="$1" job="$2" sha="$3" ref="refs/runner-artifacts/$2" current
    if _wt_git current --git-dir="$common" rev-parse --verify --quiet "$ref"; then
        [[ "$current" == "$sha" ]] && return 0
        ref+="-reclaim-${sha:0:12}"
        if _wt_git current --git-dir="$common" rev-parse --verify --quiet "$ref"; then
            [[ "$current" == "$sha" ]] && return 0
            echo "[reclaim-wt] pin conflict ref=$ref" >&2
            return 1
        fi
    fi
    [[ "$_wt_rc" == 1 ]] || return 1
    if [[ "${DRY_RUN:-0}" == 1 ]]; then
        echo "[reclaim-wt] would_pin=$job $sha"
        return 0
    fi
    _wt_git - --git-dir="$common" update-ref --no-deref "$ref" "$sha" "${sha//?/0}" || return 1
    pinned=$((pinned + 1))
}

_pin_failed() {
    skipped_pin_failed=$((skipped_pin_failed + 1))
    echo "[reclaim-wt] preserved (pin failed) path=$1 $(_wt_git_fail_desc)" >&2
}

_reclaim_path() {
    local path="$1" job_id="$2" common_real="$3" cap_pass="$4" clean_only="${5:-0}"
    local dirty head_sha needs_bundle merge_base size archive_ok staging item ignored_noncache ignored_count full_idx full_kb
    # Inspect tracked, untracked, and ignored changes before archiving.
    _wt_git dirty -C "$path" status --porcelain --ignored --untracked-files=all || {
        skipped_archive_failed=$((skipped_archive_failed + 1))
        echo "[reclaim-wt] cannot inspect git status: $path $(_wt_git_fail_desc)" >&2
        return 1
    }
    _wt_git head_sha -C "$path" rev-parse HEAD || {
        skipped_archive_failed=$((skipped_archive_failed + 1))
        echo "[reclaim-wt] cannot inspect HEAD: $path $(_wt_git_fail_desc)" >&2
        return 1
    }
    needs_bundle=0
    _wt_git _unused -C "$path" merge-base --is-ancestor "$head_sha" origin/main || {
        if [[ "$_wt_rc" != 1 ]]; then
            skipped_archive_failed=$((skipped_archive_failed + 1))
            echo "[reclaim-wt] cannot inspect ancestry: $path $(_wt_git_fail_desc)" >&2
            return 1
        fi
        needs_bundle=1
        _wt_git merge_base -C "$path" merge-base "$head_sha" origin/main || {
            skipped_archive_failed=$((skipped_archive_failed + 1))
            echo "[reclaim-wt] cannot find merge base: $path $(_wt_git_fail_desc)" >&2
            return 1
        }
    }

    if [[ "$clean_only" == 1 && "$allow_dirty_archive" == 1 && -n "$dirty" ]]; then
        # dirty-full.patch 는 git add -A 로 만들어 .gitignore 대상 파일 내용을 담지 못하고 ignored.list 는 이름만 남는다.
        # 재생성 가능한 캐시 밖의 ignored(!!) 파일(.vault.key, local.db, 데이터)은 내용 보존 수단이 없으므로 삭제하지 않는다.
        # tar 로 archive_dir 에 복제하지 않는다 — 시크릿 파일이 복제된다.
        ignored_noncache="$(printf '%s\n' "$dirty" | grep '^!! ' | grep -vE '^!! (.*/)?(__pycache__|\.ruff_cache|\.pytest_cache|\.mypy_cache|\.next|node_modules)/|^!! (.*/)?[^/]+\.pyc$|^!! (.*/)?tsconfig\.tsbuildinfo$' || true)"
        if [[ -n "$ignored_noncache" ]]; then
            ignored_count="$(printf '%s\n' "$ignored_noncache" | grep -c .)"
            preserved_unclean=$((preserved_unclean + 1))
            _verdict_save "$path" ignored_noncache
            echo "[reclaim-wt] preserved (ignored non-cache) path=$path count=$ignored_count"
            return 1
        fi
    fi

    if [[ "$clean_only" == 1 && -n "$dirty" ]]; then
        # 재생성 가능한 ignored 캐시(!! 항목)만 있으면 깨끗한 것으로 본다. 추적/미추적 변경과
        # 그 밖의 ignored 파일(.vault.key, 데이터, patch 등)은 그대로 보존 대상이다.
        dirty="$(printf '%s\n' "$dirty" | grep -vE '^!! (.*/)?(__pycache__|\.ruff_cache|\.pytest_cache|\.mypy_cache|\.next|node_modules)/|^!! (.*/)?[^/]+\.pyc$|^!! (.*/)?tsconfig\.tsbuildinfo$' | grep -v '^$' || true)"
    fi

    if [[ "$clean_only" == 1 && "$allow_dirty_archive" != 1 ]] && { [[ -n "$dirty" ]] || (( needs_bundle )); }; then
        preserved_unclean=$((preserved_unclean + 1))
        _verdict_save "$path" unclean
        echo "[reclaim-wt] preserved (not clean) path=$path dirty=$([[ -n "$dirty" ]] && echo 1 || echo 0) unmerged=$needs_bundle"
        return 1
    fi

    if [[ "$cap_pass" != 1 ]] && _path_busy "$path"; then
        skipped_active=$((skipped_active + 1)); return 1
    fi

    if _budget_exhausted; then
        skipped_archive_failed=$((skipped_archive_failed + 1))
        echo "[reclaim-wt] preserved (time budget exhausted) path=$path" >&2
        return 1
    fi
    size=0
    # du 원시 출력과 종료코드를 먼저 검사하고 성공했을 때만 파싱한다. 실패를 0 으로 바꾸면 크기 모르는 채 삭제로 진행한다.
    # 만료 직전 경합이면 du 를 돌리지 않는다(timeout 0 은 무제한이므로) — 이것은 검사 실패가 아니라 예산 만료다.
    if _budget_cap 15; then
        if ! _du_measure -sm "$path"; then
            skipped_archive_failed=$((skipped_archive_failed + 1))
            echo "[reclaim-wt] preserved (probe failed) kind=size_du path=$path rc=$_du_rc reason=$_du_reason vrc=$_du_vrc" >&2
            return 1
        fi
        size="$_du_sum"
    fi
    if _budget_exhausted; then
        skipped_archive_failed=$((skipped_archive_failed + 1))
        echo "[reclaim-wt] preserved (time budget exhausted after size scan) path=$path" >&2
        return 1
    fi
    candidates=$((candidates + 1))
    if (( judge_only )) && [[ "${DRY_RUN:-0}" != 1 ]]; then return 1; fi
    if [[ "${DRY_RUN:-0}" == 1 ]]; then
        if (( needs_bundle )); then
            _pin_artifact "$common_real" "$job_id" "$head_sha" || { _pin_failed "$path"; return 1; }
        fi
        echo "[reclaim-wt] DRY_RUN candidate=$path size=${size}MB bundle=$needs_bundle dirty=$([[ -n "$dirty" ]] && echo 1 || echo 0)$([[ "$cap_pass" == 1 ]] && echo ' over_cap=1')"
        return 1
    fi
    if (( needs_bundle )) || [[ -n "$dirty" ]]; then
        archive_ok=1
        mkdir -p -- "$archive_dir" || archive_ok=0
        if (( archive_ok && needs_bundle )) && [[ -z "${merge_base:-}" ]]; then
            archive_ok=0
            echo "[reclaim-wt] archive failed (missing merge base): $path" >&2
        fi
        if (( archive_ok )) && [[ "${long_archive:-0}" == 1 ]]; then
            _archive_preflight "$path" "$needs_bundle" "${merge_base:-}" || archive_ok=0
        fi
        if (( archive_ok )); then
            staging="$(mktemp -d "$archive_dir/.${job_id}.XXXXXX")" || archive_ok=0
        fi
        if (( archive_ok )) && (( needs_bundle )); then
            _WT_GIT_ARCHIVE=1 _wt_git - -C "$path" bundle create "$staging/$job_id.bundle" "$merge_base..HEAD" || { archive_ok=0; echo "[reclaim-wt] archive git failed (bundle create): $path $(_wt_git_fail_desc)" >&2; }
            if (( archive_ok )); then
                _WT_GIT_ARCHIVE=1 _wt_git - -C "$path" bundle verify "$staging/$job_id.bundle" || { archive_ok=0; echo "[reclaim-wt] archive git failed (bundle verify): $path $(_wt_git_fail_desc)" >&2; }
            fi
        fi
        if (( archive_ok )) && [[ -n "$dirty" ]]; then
            _WT_GIT_ARCHIVE=1 _wt_git ">$staging/$job_id.dirty.patch" -C "$path" diff HEAD || { archive_ok=0; echo "[reclaim-wt] archive git failed (diff HEAD): $path $(_wt_git_fail_desc)" >&2; }
            _WT_GIT_ARCHIVE=1 _wt_git ">$staging/$job_id.untracked.list" -C "$path" ls-files -o --exclude-standard || { archive_ok=0; echo "[reclaim-wt] archive git failed (ls-files): $path $(_wt_git_fail_desc)" >&2; }
            # 실제 index 에만 남은 staged 내용(git add 후 작업 파일을 HEAD 로 되돌린 MM 상태)은 diff HEAD·dirty-full 어느 쪽에도 없다.
            # 읽기 전용 diff --cached 로 별도 보존한다(index 는 건드리지 않는다).
            _WT_GIT_ARCHIVE=1 _wt_git ">$staging/$job_id.staged.patch" -C "$path" diff --cached --binary HEAD || { archive_ok=0; echo "[reclaim-wt] archive git failed (diff --cached): $path $(_wt_git_fail_desc)" >&2; }
            # diff HEAD 는 미추적 파일의 내용을 담지 못한다. 임시 index 로 미추적 파일까지 담은 전체 패치를 따로 만든다(작업트리 index 는 건드리지 않는다).
            if (( archive_ok )); then
                full_idx="$(mktemp -d)" || archive_ok=0
            fi
            if (( archive_ok )); then
                { GIT_INDEX_FILE="$full_idx/index" _WT_GIT_ARCHIVE=1 _wt_git - -C "$path" read-tree HEAD \
                    && GIT_INDEX_FILE="$full_idx/index" _WT_GIT_ARCHIVE=1 _wt_git - -C "$path" add -A -- . \
                    && GIT_INDEX_FILE="$full_idx/index" _WT_GIT_ARCHIVE=1 _wt_git ">$staging/$job_id.dirty-full.patch" -C "$path" diff --cached --binary HEAD; } || { archive_ok=0; echo "[reclaim-wt] archive git failed (full patch): $path $(_wt_git_fail_desc)" >&2; }
                rm -rf -- "$full_idx"
                if (( archive_ok )) && [[ -f "$staging/$job_id.dirty-full.patch" ]]; then
                    # timeout 0 은 무제한이므로 예산 만료 시에는 du 를 돌리지 않고 아카이브를 포기한다.
                    full_kb=""
                    if _budget_cap 15; then
                        if _du_measure -sk "$staging/$job_id.dirty-full.patch" "$staging/$job_id.staged.patch"; then
                            full_kb="$_du_sum"
                        else
                            archive_ok=0
                            echo "[reclaim-wt] archive probe failed: kind=archive_du path=$path rc=$_du_rc reason=$_du_reason vrc=$_du_vrc" >&2
                        fi
                    else
                        archive_ok=0
                    fi
                    if [[ "$full_kb" =~ ^[0-9]+$ ]] && (( full_kb > archive_max_mb * 1024 )); then
                        echo "[reclaim-wt] archive patch too large (${full_kb}KB > ${archive_max_mb}MB): $path" >&2
                        archive_ok=0
                    fi
                fi
            fi
            _WT_GIT_ARCHIVE=1 _wt_git ">$staging/$job_id.ignored.list" -C "$path" ls-files -o -i --exclude-standard || { archive_ok=0; echo "[reclaim-wt] archive git failed (ls-files ignored): $path $(_wt_git_fail_desc)" >&2; }
        fi
        # 이동 단계는 중간에 멈추면 archive_dir 에 부분 산출물이 남아 다음 회차가 충돌한다 — 시작 전에
        # 아카이브 이동 + worktree remove 까지 끝낼 시간이 남았는지 한 번에 확인하고, 부족하면 이동하지 않는다.
        if (( archive_ok )) && ! _budget_cap "$wt_archive_min" "$wt_archive_min"; then
            archive_ok=0
            echo "[reclaim-wt] archive aborted before move: reason=budget time budget exhausted: $path" >&2
        fi
        if (( archive_ok )); then
            for item in "$staging"/*; do
                [[ -f "$item" ]] || continue
                if [[ -e "$archive_dir/${item##*/}" ]]; then archive_ok=0; break; fi
            done
        fi
        if (( archive_ok )); then
            for item in "$staging"/*; do
                [[ -f "$item" ]] || continue
                mv -- "$item" "$archive_dir/" || { archive_ok=0; break; }
            done
        fi
        if [[ -n "${staging:-}" ]]; then
            if (( archive_ok )); then
                rmdir -- "$staging" 2>/dev/null || true
            elif [[ "$staging" == "$archive_dir/.${job_id}."* && ! -L "$staging" && -d "$staging" ]]; then
                # 실패한 아카이브의 부분 산출물(패치·번들)이 숨김 staging 에 남아 호출마다 누적되지 않게 통째로 지운다.
                rm -rf -- "$staging"
            fi
        fi
        if (( ! archive_ok )); then
            skipped_archive_failed=$((skipped_archive_failed + 1))
            _verdict_save "$path" archive_failed
            echo "[reclaim-wt] archive failed: $path" >&2
            return 1
        fi
        archived=$((archived + 1))
    fi
    # Retry metadata can change while Git/process/size probes run. Fence the
    # destructive operation with a second fresh lookup; never reuse startup rows.
    if [[ "${retry_running:-0}" == 1 ]] && ! _retry_state_matches; then
        return 1
    fi
    # A locked or otherwise protected worktree must remain protected if Git
    # refuses removal; a filesystem fallback would bypass Git's decision.
    if (( needs_bundle )); then
        _pin_artifact "$common_real" "$job_id" "$head_sha" || { _pin_failed "$path"; return 1; }
    fi
    if _wt_git - --git-dir="$common_real" worktree remove --force "$path"; then
        reclaimed=$((reclaimed + 1))
        freed=$((freed + size))
        if [[ -e "$retry_dir/$job_id" ]]; then
            _marker_op remove "$job_id" >/dev/null 2>&1 || true
        fi
        _wt_git - --git-dir="$common_real" worktree prune || echo "[reclaim-wt] prune failed: $common_real" >&2
        echo "[reclaim-wt] removed=$path size=${size}MB"
        return 0
    fi
    echo "[reclaim-wt] removal failed: $path $(_wt_git_fail_desc)" >&2
    return 1
}

# Confirm $1 is a registered runner worktree that is safe to touch.
# Sets path_real / common_real. Returns 1 (and counts the reason) when it must be left alone.
_validate_runner_worktree() {
    local path="$1" common_dir top_real listing
    # Limit deletion to the runner's known path shape, even if another repo's
    # worktree is registered. Never follow a symlink outside /tmp.
    [[ "$path" == /tmp/* && "${path##*/}" =~ ^aads-wt-runner-[0-9a-zA-Z_-]+$ ]] || return 1
    [[ ! -L "$path" ]] || return 1
    if [[ -e "$path/.preserve" ]]; then
        preserved_marker=$((preserved_marker + 1))
        echo "[reclaim-wt] preserved (.preserve marker) path=$path"
        return 1
    fi
    path_real="$(cd "$path" && pwd -P)" || { skipped_unknown_repo=$((skipped_unknown_repo + 1)); return 1; }
    [[ "$path_real" == /tmp/* ]] || return 1
    [[ "$path_real" != /root/aads/aads-server && "$path_real" != /root/aads/aads-dashboard && "$path_real" != "$repo_real" && "$path_real" != "$compose_real" && "$path_real" != "$deploy_real" ]] || { skipped_active=$((skipped_active + 1)); return 1; }
    _budget_cap 5 5 || {
        echo "[reclaim-wt] cannot inspect repo: $path rc=124 reason=budget" >&2
        return 1
    }
    inspected=$((inspected + 1))
    _wt_git common_dir -C "$path" rev-parse --git-common-dir || {
        skipped_unknown_repo=$((skipped_unknown_repo + 1))
        echo "[reclaim-wt] cannot inspect repo (rev-parse --git-common-dir): $path $(_wt_git_fail_desc)" >&2
        if [[ "$_wt_reason" == git_error ]]; then _reclaim_orphan "$path" || true; fi
        return 1
    }
    if [[ "$common_dir" != /* ]]; then common_dir="$path/$common_dir"; fi
    common_real="$(cd "$common_dir" 2>/dev/null && pwd -P)" || { skipped_unknown_repo=$((skipped_unknown_repo + 1)); return 1; }
    _wt_git top_real -C "$path" rev-parse --show-toplevel || { skipped_unknown_repo=$((skipped_unknown_repo + 1)); echo "[reclaim-wt] cannot inspect repo (rev-parse --show-toplevel): $path $(_wt_git_fail_desc)" >&2; return 1; }
    _wt_git listing --git-dir="$common_real" worktree list --porcelain || { skipped_unknown_repo=$((skipped_unknown_repo + 1)); echo "[reclaim-wt] cannot inspect repo (worktree list): $path $(_wt_git_fail_desc)" >&2; return 1; }
    if [[ "$top_real" != "$path_real" ]] || ! printf '%s\n' "$listing" | grep -Fxq "worktree $path_real"; then
        skipped_unknown_repo=$((skipped_unknown_repo + 1)); return 1
    fi
    return 0
}

# Long-lived cleanup requires trusted terminal DB metadata and both retention
# clocks. A failed/incomplete timestamp traversal always preserves the folder.
_long_terminal_eligible() {
    local path="$1" id="${1##*/aads-wt-}" recent
    [[ "$status_source" == db && -z "${job_rework[$id]:-}" ]] || return 1
    case "${job_status[$id]:-}" in done|error|cancelled|rejected_done) ;; *) return 1 ;; esac
    _failed_retention_ok "$id" || return 1
    if [[ "${job_status[$id]}" == done ]]; then _clean_done_eligible "$id" || return 1; fi
    _budget_cap 15 || return 1
    recent="$(timeout -k "$_kill_grace" "$_cap_secs" find "$path" -xdev -newermt "@$((now - (retention + dirty_grace) * 3600))" -print -quit 2>/dev/null)" || return 1
    [[ -z "$recent" ]]
}
# 끊어진 gitdir 링크에서 공통 저장소를 찾는다. 등록 이름이 바뀐 경우
# 폴더 이름으로 남은 HEAD를 먼저 읽고, 그 다음 DB의 커밋을 확인한다.
_pin_orphan() {
    local _WT_GIT_MIN="$wt_archive_min"
    local path="$1" target="$2" job="${1##*/aads-wt-}" common head_file head="" object sha
    common="${target%/worktrees/*}"
    if [[ "$common" == "$target" || ! -d "$common" ]]; then
        _wt_git common -C "$repo" rev-parse --path-format=absolute --git-common-dir || return 1
    fi
    head_file="$common/worktrees/${path##*/}/HEAD"
    if [[ -f "$head_file" && ! -L "$head_file" ]]; then
        IFS= read -r head < "$head_file" || [[ -n "$head" ]] || return 1
        if [[ "$head" == 'ref: refs/'* ]]; then
            _wt_git head --git-dir="$common" rev-parse --verify --quiet "${head#ref: }" || [[ "$_wt_rc" == 1 ]] || return 1
        fi
    fi
    for sha in "$head" "${job_commit[$job]:-}"; do
        [[ "$sha" =~ ^[0-9a-fA-F]{7,64}$ ]] || continue
        # batch-check는 없는 객체도 정상 응답으로 구분하므로 Git 오류는 보존한다.
        _wt_git object --git-dir="$common" cat-file --batch-check='%(objectname) %(objecttype)' <<< "$sha" || return 1
        [[ "$object" == *' commit' ]] || continue
        sha="${object% commit}"
        if _wt_git - --git-dir="$common" merge-base --is-ancestor "$sha" origin/main; then
            return 0
        fi
        [[ "$_wt_rc" == 1 ]] || return 1
        _pin_artifact "$common" "$job" "$sha"
        return $?
    done
    echo "[reclaim-wt] path=$path reason=pin_no_head" >&2
}

_reclaim_orphan() {
    local path="$1" link target inventory orphan_common
    # Only a broken runner worktree gitdir link qualifies, never arbitrary git errors.
    [[ -f "$path/.git" && ! -L "$path/.git" ]] || return 1
    IFS= read -r link < "$path/.git" || return 1
    [[ "$link" == 'gitdir: '* ]] || return 1
    target="${link#gitdir: }"
    [[ "$target" == /* ]] || target="$path/$target"
    [[ ! -e "$target" && ! -L "$target" ]] || return 1
    _long_terminal_eligible "$path" || return 1
    _path_busy "$path" && return 1
    _budget_cap 15 || return 1
    inventory="$(timeout -k "$_kill_grace" "$_cap_secs" python3 -I - "$path" <<'INVENTORY'
import os
import stat
import sys

root = sys.argv[1]
device = os.stat(root).st_dev
count = total = 0

def fail(exc):
    raise exc

for base, dirs, files in os.walk(root, onerror=fail, followlinks=False):
    dirs[:] = [d for d in dirs if os.lstat(os.path.join(base, d)).st_dev == device]
    for name in files:
        path = os.path.join(base, name)
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_dev != device:
            continue
        count += 1
        total += info.st_size
        if count <= 200:
            safe_name = os.path.relpath(path, root).encode('unicode_escape').decode('ascii')
            print(f'{safe_name} {info.st_size} bytes')
print(f'[reclaim-wt] orphan inventory total_files={count} total_bytes={total}')
INVENTORY
)" || return 1
    printf '%s\n' "$inventory"
    candidates=$((candidates + 1))
    if (( judge_only )); then return 1; fi
    _pin_orphan "$path" "$target" || { _pin_failed "$path"; return 1; }
    [[ "${DRY_RUN:-0}" != 1 ]] || return 1
    [[ ! -L "$path" && ! -e "$path/.preserve" ]] || return 1
    _budget_cap 30 "$wt_archive_min" || return 1
    timeout -k "$_kill_grace" "$_cap_secs" rm -rf --one-file-system -- "$path" || return 1
    reclaimed=$((reclaimed + 1))
    orphan_common="${target%/worktrees/*}"
    if [[ "$orphan_common" != "$target" && -d "$orphan_common" ]]; then
        _wt_git - --git-dir="$orphan_common" worktree prune || echo "[reclaim-wt] orphan prune failed" >&2
    else
        _wt_git - -C "$repo" worktree prune || echo "[reclaim-wt] orphan prune failed" >&2
    fi
    echo "[reclaim-wt] removed orphan=$path"
}

# Shared allowlist for successful completion; unknown/held phases fail closed.
_done_phase_terminal() {
    case "$1" in
        done|push_only_by_directive|deploy_skip_docs_only|deploy_already_present|completed|no_changes) return 0 ;;
        *) return 1 ;;
    esac
}

# Only the DB snapshot can authorize the one-hour path. File status and caller
# status are intentionally insufficient; missing/ambiguous metadata preserves done.
_clean_done_eligible() {
    local id="$1" stamp="${job_completed[$1]:-}" phase="${job_phase[$1]:-}"
    [[ "$status_source" == db && "${job_status[$id]:-}" == done ]] || return 1
    _done_phase_terminal "$phase" || return 1
    [[ -z "${job_rework[$id]:-}" ]] || return 1
    [[ "$stamp" =~ ^[0-9]{1,11}$ ]] || return 1
    (( stamp > 0 && now - 10#$stamp >= 3600 ))
}

# 실패 계열(error/cancelled/failed/rejected*)의 최소 보존 기간 판정. 완료 시각이 epoch 숫자이고
# retention(하한 24h) 이상 지났을 때만 0. 시간 불명·미래 값·0 은 모두 1(보존).
_completed_old_enough() {
    local stamp="$1" at="${2:-$(date +%s)}"
    [[ "$stamp" =~ ^[0-9]{1,11}$ ]] || return 1
    (( 10#$stamp > 0 && at - 10#$stamp >= retention * 3600 ))
}
# 완료 시각은 DB 스냅샷 또는 상태 파일 4열(completed_epoch)에서만 온다. 파일 mtime 은 근거가 아니다.
_failed_retention_ok() {
    # db 는 항상, file 은 4열 완료 시각이 있을 때만 판정한다. 없거나 비었거나 미래면 _completed_old_enough 가 보존한다.
    case "$status_source" in
        db) ;;
        file) [[ -n "${job_completed[$1]:-}" ]] || return 1 ;;
        *) return 1 ;;
    esac
    _completed_old_enough "${job_completed[$1]:-}" "$now"
}

# ── 표식 파일 기반 재시도 (AADS-RUNNER-WT-RECLAIM-PATHBUSY-RETRY-20261202) ──────────────────────
# done 즉시 회수가 _path_busy 때문에 보존하면 ${retry_dir}/<job_id> 에 표식을 남기고, 주기 회수(인자 없는 cron)가
# 시작할 때 표식마다 즉시 회수와 같은 판정을 전부 다시 적용한다. 러너 안의 `sleep … &` 재시도는 쓰지 않는다(R-BG).
# 표식 형식(key=value 7줄, 이 순서·이 키만 허용 — 하나라도 어긋나면 깨진 표식으로 보고 보존한다):
#   job_id= status= phase= is_rework= first_epoch= attempts= state=(pending|exhausted|state_changed|lookup_failed)
# attempts 는 즉시 회수 1회를 포함한 총 시도 횟수다. attempts >= RUNNER_WT_RETRY_MAX 이면 더 시도하지 않는다.
retry_dir="${RUNNER_WT_RETRY_DIR:-/var/lib/aads-runner/reclaim_retry}"
retry_max="${RUNNER_WT_RETRY_MAX:-3}"
if [[ ! "$retry_max" =~ ^[0-9]{1,4}$ ]]; then
    echo "[reclaim-wt] invalid RUNNER_WT_RETRY_MAX: $retry_max" >&2
    exit 2
fi
retry_max=$((10#$retry_max))
_marker_py=""
read -r -d '' _marker_py <<'PYMARK' || true
import os, re, sys
KEYS = ('job_id', 'status', 'phase', 'is_rework', 'first_epoch', 'attempts', 'state')
PAT = {
    'job_id': r'runner-[0-9a-zA-Z_-]+', 'status': r'[a-z][a-z0-9_]*', 'phase': r'[A-Za-z0-9_]+',
    'is_rework': r'0|1|t|true', 'first_epoch': r'[0-9]{1,11}', 'attempts': r'[0-9]{1,6}',
    'state': r'pending|exhausted|state_changed|lookup_failed',
}
def valid(rec):
    return all(re.fullmatch(PAT[k], rec.get(k, '\0')) for k in KEYS)
op, d = sys.argv[1], sys.argv[2]
if op == 'read':
    job = sys.argv[3]
    path = os.path.join(d, job)
    try:
        with open(path, encoding='utf-8') as f:
            text = f.read()
    except FileNotFoundError:
        print('NONE'); sys.exit(0)
    except (OSError, UnicodeDecodeError):
        print('CORRUPT|unreadable'); sys.exit(0)
    lines = text.split('\n')
    if lines and lines[-1] == '':
        lines.pop()
    rec = {}
    for line in lines:
        k, sep, v = line.partition('=')
        if not sep or k in rec or k not in KEYS:
            print('CORRUPT|bad_line'); sys.exit(0)
        rec[k] = v
    if tuple(rec) != KEYS or not valid(rec):
        print('CORRUPT|missing_or_invalid_field'); sys.exit(0)
    if rec['job_id'] != job:
        print('CORRUPT|job_id_mismatch'); sys.exit(0)
    print('OK|' + '|'.join(rec[k] for k in KEYS[1:]))
elif op == 'write':
    rec = dict(zip(KEYS, sys.argv[3:10]))
    if len(sys.argv) != 10 or not valid(rec):
        sys.exit(2)
    os.makedirs(d, mode=0o755, exist_ok=True)
    tmp = os.path.join(d, '.%s.tmp.%d' % (rec['job_id'], os.getpid()))
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            f.write(''.join('%s=%s\n' % (k, rec[k]) for k in KEYS))
            f.flush(); os.fsync(f.fileno())
        os.replace(tmp, os.path.join(d, rec['job_id']))
    except OSError:
        try: os.unlink(tmp)
        except OSError: pass
        sys.exit(1)
elif op == 'remove':
    try:
        os.unlink(os.path.join(d, sys.argv[3]))
    except FileNotFoundError:
        pass
    except OSError:
        sys.exit(1)
else:
    sys.exit(2)
PYMARK
# 사용: _marker_op read|write|remove <인자…> — 표식 디렉터리는 retry_dir. 실패는 호출자가 보존 쪽으로 처리한다.
_marker_op() {
    local op="$1"; shift
    _budget_cap 5 || return 1
    timeout -k "$_kill_grace" "$_cap_secs" python3 -c "$_marker_py" "$op" "$retry_dir" "$@"
}

# 단일 job 행 조회(즉시 회수 모드는 평소 DB 를 보지 않는다 — phase 미전달일 때만 쓴다). 실패는 1.
_db_query_rows() {
    local q="$1" out
    if [[ -n "$pg_container" ]] && command -v docker >/dev/null 2>&1 && _budget_cap 10 && out="$(timeout -k "$_kill_grace" "$_cap_secs" docker exec "$pg_container" psql -U "${PGUSER:-aads}" -d "${PGDATABASE:-aads}" -X -qAtc "$q" 2>/dev/null)"; then
        printf '%s\n' "$out"; return 0
    elif command -v psql >/dev/null 2>&1 && _budget_cap 10 && out="$(timeout -k "$_kill_grace" "$_cap_secs" psql ${psql_args[@]+"${psql_args[@]}"} -X -qAtc "$q" 2>/dev/null)"; then
        printf '%s\n' "$out"; return 0
    fi
    return 1
}

# RUNNER_WT_ONLY_STATUS 는 있는데 RUNNER_WT_ONLY_PHASE 가 없는(__unset__) 경로 — phase·status 를 고정값으로 채우지 않는다.
#   순서: ① 표식 파일의 status·phase ② 상태 파일(RUNNER_WT_STATUS_FILE) 또는 DB 의 작업별 실조회.
#   조회 실패·모호(빈 phase, 표식과 호출자 status 불일치, 깨진 표식)면 phase=__unknown__ (보존).
#   lookup_status: 상태 파일/DB 가 알려준 status. done 이 아니면 호출자의 only_status=done 을 믿지 않는다(아래 호출부).
#   file 에서 얻은 phase 는 표시용이다 — 상태 파일 출처의 승인은 종전대로 파일 자신의 완료 시각 판정(verified_done_file)만 한다.
#   DB 에서 얻은 phase 는 완료 시각이 RUNNER_WT_DONE_MIN_AGE_MIN(기본 60분) 이상 지난 경우에만 호출자 경로로 승인한다.
lookup_status="" phase_source=caller lookup_block=""
_resolve_unset_phase() {
    local mrow row m_status m_phase m_rework _x1 _x2 _x3 id l_status l_phase l_completed l_detail
    lookup_status="" phase_source=none lookup_block=""
    only_phase="__unknown__"
    if mrow="$(_marker_op read "$only_job" 2>/dev/null)"; then
        case "$mrow" in
            OK\|*)
                IFS='|' read -r _x1 m_status m_phase m_rework _x2 _x3 <<< "$mrow"
                if [[ "$m_status" == "$only_status" && -n "$m_phase" ]]; then
                    only_phase="$m_phase"; phase_source=marker
                    [[ -n "${RUNNER_WT_ONLY_IS_REWORK+x}" ]] || only_is_rework="${m_rework:-0}"
                else
                    phase_source=marker_ambiguous
                    return 0
                fi ;;
            CORRUPT\|*) phase_source=marker_corrupt; return 0 ;;
        esac
    fi
    if [[ "$status_source" == file && -n "${job_status[$only_job]:-}" ]]; then
        [[ -z "${job_ambiguous[$only_job]:-}" ]] || { only_phase=__unknown__; phase_source=file_ambiguous; return 0; }
        lookup_status="${job_status[$only_job]}"
        if [[ "$phase_source" != marker ]]; then
            l_phase="${job_phase[$only_job]:-}"
            if [[ -n "$l_phase" ]]; then only_phase="$l_phase"; phase_source=file; else phase_source=file_phase_empty; fi
        fi
    elif row="$(_db_query_rows "SELECT r FROM ( $sql ) AS t(r) WHERE split_part(r, '|', 1) = '${only_job}'")" && [[ -n "$row" ]]; then
        IFS='|' read -r id l_status l_phase l_completed l_detail _x1 <<< "$row"
        if [[ "$row" != *$'\n'* && "$id" == "$only_job" && "$l_status" =~ ^[a-z][a-z0-9_]*$ ]]; then
            lookup_status="$l_status"
            if [[ "$phase_source" != marker ]]; then
                if [[ -n "$l_phase" ]]; then only_phase="$l_phase"; phase_source=db; else phase_source=db_phase_empty; fi
            fi
            [[ -z "$l_detail" ]] || only_is_rework=1
            if [[ "$phase_source" == db ]] && { [[ ! "$l_completed" =~ ^[0-9]{1,11}$ ]] || (( 10#$l_completed == 0 || $(date +%s) - 10#$l_completed < 10#${RUNNER_WT_DONE_MIN_AGE_MIN:-60} * 60 )); }; then
                lookup_block=db_completion_unknown_or_recent
            fi
        fi
    fi
}

# 즉시 회수 한 건의 판정·실행. 입력: only_job/only_status/only_phase/only_is_rework/only_completed.
# 출력(전역): result, done_reason. 주기 모드의 표식 재시도도 이 함수를 그대로 부른다 — 판정이 한 벌이다.
result="" done_reason=""
_immediate_reclaim() {
    local path="/tmp/aads-wt-${only_job}" done_min_age stamp done_age
    result=removed
    done_reason=""
    _busy_info=""
    lookup_status="" phase_source=caller lookup_block=""
    if [[ "$only_status" == done && "$only_phase" == __unset__ ]]; then
        _resolve_unset_phase
    fi
    if [[ "$only_status" == done ]]; then
        done_reason=file_unavailable_stale_or_missing_row
        done_min_age="${RUNNER_WT_DONE_MIN_AGE_MIN:-60}"
        if [[ ! "$done_min_age" =~ ^[0-9]{1,8}$ ]]; then
            echo "[reclaim-wt] invalid RUNNER_WT_DONE_MIN_AGE_MIN" >&2
            exit 2
        fi
        stamp="${job_completed[$only_job]:-}"
        if [[ "$status_source" == file ]]; then
            if [[ "${job_status[$only_job]:-}" != done ]]; then
                done_reason=file_status_not_done
            elif [[ ! "$stamp" =~ ^[0-9]{1,11}$ ]] || (( 10#$stamp == 0 )); then
                done_reason=file_completion_unknown
            else
                done_age=$(( $(date +%s) - 10#$stamp ))
                if (( done_age < 0 )); then
                    done_reason=file_completion_future
                elif (( done_age < 10#$done_min_age * 60 )); then
                    done_reason=file_completion_recent
                else
                    done_reason=verified_done_file
                fi
            fi
        fi
        # Preserve the status-file authorization path; otherwise use the
        # caller's terminal metadata, followed by the same Git/process gates.
        if [[ "$done_reason" != verified_done_file ]]; then
            if [[ -n "$lookup_status" && "$lookup_status" != done ]]; then
                # 상태 파일·DB 가 done 이 아니라고 하면 호출자가 준 done 을 믿지 않는다.
                [[ "$done_reason" == file_status_not_done ]] || done_reason=lookup_status_not_done
            elif [[ "$phase_source" == file ]]; then
                :   # 파일 출처는 파일 자신의 판정(file_completion_* 등)을 그대로 따른다.
            elif [[ -n "$lookup_block" ]]; then
                done_reason="$lookup_block"
            elif ! _done_phase_terminal "$only_phase"; then
                done_reason=caller_phase_not_terminal
            elif [[ "$only_is_rework" != 0 ]]; then
                done_reason=caller_is_rework
            else
                done_reason=verified_done_caller_phase
            fi
        fi
    fi
    if [[ "$only_status" == done ]]; then
        if [[ "$only_is_rework" != 0 ]]; then
            done_reason=caller_is_rework
        elif ! _done_phase_terminal "$only_phase"; then
            done_reason=caller_phase_not_terminal
        fi
    fi
    case "$only_status" in
        done|error|cancelled|rejected_done|failed) ;;
        *) result="preserved_status" ;;
    esac
    if [[ ! -d "$path" ]]; then
        result=absent
    elif [[ "$only_status" == done && "$done_reason" != verified_done_file && "$done_reason" != verified_done_caller_phase ]]; then
        result=preserved_unverified_done
    elif [[ "$result" == removed && "$only_status" != done ]] && ! _completed_old_enough "$only_completed"; then
        result=preserved_retention
    elif [[ "$result" == removed ]]; then
        if ! _validate_runner_worktree "$path"; then
            result=preserved_unverified
            if (( preserved_marker )); then result=preserved_marker; fi
        elif ! _reclaim_path "$path" "$only_job" "$common_real" 0 1; then
            result=preserved
            if [[ "${DRY_RUN:-0}" == 1 ]] && (( preserved_unclean + skipped_active + skipped_archive_failed == 0 )); then
                result=dry_run_candidate
            fi
        fi
    fi
    if (( budget_expired )) && [[ "$result" == preserved || "$result" == preserved_unverified ]]; then
        result=preserved_budget
    fi
}

# 표식 한 건을 쓴다. 인자: <job> <status> <phase> <is_rework> <first_epoch> <attempts> <state>. 실패는 로그만 남긴다(회수 자체는 막지 않는다).
_marker_write() {
    _marker_op write "$@" >/dev/null 2>&1 || echo "[reclaim-wt] retry marker write failed: job=$1 dir=$retry_dir" >&2
}

# 주기 모드 시작 시 표식을 읽어 재시도한다. 판정은 즉시 회수와 같다(_immediate_reclaim).
declare -A retry_excluded=()
# Fresh per-job lookup immediately before running the shared deletion gates.
_current_retry_state() {
    local row id status phase completed detail extra
    # Same SQL rework predicate as pipeline-runner.sh:_reclaim_finished_worktree.
    local current_sql="WITH records AS (
        SELECT row_to_json(p)::jsonb AS data FROM pipeline_jobs p WHERE job_id='$mjob'
        UNION ALL SELECT row_data FROM pipeline_jobs_archive a WHERE job_id='$mjob'
        AND NOT EXISTS (SELECT 1 FROM pipeline_jobs p WHERE p.job_id=a.job_id)
    ), fields AS (SELECT data->>'job_id' AS job_id, data->>'status' AS status,
        COALESCE(data->>'phase','') AS phase, COALESCE(data->>'error_detail','') AS error_detail,
        COALESCE(EXTRACT(EPOCH FROM (data->>'completed_at')::timestamptz)::bigint::text,'') AS completed FROM records)
    SELECT job_id || '|' || status || '|' || phase || '|' || completed || '|' ||
        CASE WHEN status != 'error' THEN '0'
        WHEN phase='review_failed' THEN CASE WHEN error_detail LIKE 'review_failed: verdict=REQUEST_CHANGES%' THEN '1' ELSE '0' END
        WHEN phase IN ('push_stale_base','deploy_isolated_stale_approval') THEN '1'
        WHEN phase='error' AND error_detail='deploy_isolated_stale_approval' THEN '1'
        WHEN phase='deploy_isolated_push_state' OR (phase='error' AND error_detail LIKE 'deploy_isolated_push_state%')
        THEN CASE WHEN error_detail LIKE '%stale_base%' AND error_detail NOT LIKE '%fetch_fail%' THEN '1' ELSE '0' END
        ELSE '0' END FROM fields"
    row="$(_db_query_rows "$current_sql")" || row=""
    if [[ -n "$row" ]]; then
        [[ "$row" != *$'\n'* ]] || return 1
        IFS='|' read -r id status phase completed detail extra <<< "$row"
        [[ "$id" == "$mjob" && "$status" =~ ^[a-z][a-z0-9_]*$ && -n "$phase" && -z "$extra" ]] || return 1
        only_status="$status" only_phase="$phase" only_completed="$completed" only_is_rework=0 only_detail=""
        [[ -z "$detail" || "$detail" == 0 ]] || only_is_rework=1
        return 0
    fi
    # Read a fresh inode, not the startup snapshot. Four columns carry no rework
    # detail; known protected phases still veto via the terminal-phase gate.
    local file="${RUNNER_WT_STATUS_FILE:-}" lines mtime fresh_pid="$BASHPID"
    [[ -n "$file" && -f "$file" ]] || return 1
    exec {fresh_fd}< "$file" || return 1
    mtime="$(stat -Lc %Y "/proc/$fresh_pid/fd/$fresh_fd")" || mtime=0
    lines="$(cat <&$fresh_fd)"; exec {fresh_fd}<&-
    [[ "$mtime" =~ ^[0-9]+$ ]] && (( mtime > 0 && $(date +%s) - mtime <= ${RUNNER_WT_STATUS_MAX_AGE_MIN:-120} * 60 )) || return 1
    local matches=0
    while IFS= read -r row; do
        [[ "$row" == "$mjob|"* ]] || continue
        [[ "$row" =~ ^(runner-[0-9a-zA-Z_-]+)\|([a-z][a-z0-9_]*)\|([a-z0-9_]+)\|([0-9]{1,11})$ ]] || return 1
        only_status="${BASH_REMATCH[2]}" only_phase="${BASH_REMATCH[3]}" only_completed="${BASH_REMATCH[4]}" only_is_rework=0 only_detail=""
        matches=$((matches + 1))
    done <<< "$lines"
    (( matches == 1 ))
}
_retry_state_matches() {
    local state=""
    if ! _current_retry_state; then
        state=lookup_failed
    elif [[ "$only_status" != done || "$only_status" != "$m_status" || "$only_phase" != "$m_phase" || "$only_is_rework" != "$m_rework" || "$only_is_rework" != 0 ]] || ! _done_phase_terminal "$only_phase"; then
        state=state_changed
    fi
    if [[ -n "$state" ]]; then
        retry_stopped="$state"
        _marker_write "$mjob" "$m_status" "$m_phase" "$m_rework" "$m_first" "$m_att" "$state"
        echo "[reclaim-wt] retry job=$mjob result=$state"
        return 1
    fi
}
_process_retry_markers() {
    [[ -d "$retry_dir" ]] || return 0
    local mf mjob row m_status m_phase m_rework m_first m_att m_state _ok folder_stamp folder_age_hours
    # 재시도별 즉시 회수 입력은 격리하고 회차별 삭제·검사 집계는 공유한다.
    local only_job only_status only_phase only_completed only_detail only_is_rework allow_dirty_archive
    local retry_running=1 retry_stopped next_state result done_reason lookup_status phase_source lookup_block
    for mf in "$retry_dir"/runner-*; do
        [[ -e "$mf" ]] || continue
        if _budget_exhausted || _sweep_cap_reached; then break; fi
        mjob="${mf##*/}"
        [[ "$mjob" =~ ^runner-[0-9a-zA-Z_-]+$ ]] || continue
        retry_excluded["$mjob"]=1
        row="$(_marker_op read "$mjob" 2>/dev/null)" || row="CORRUPT|op_failed"
        case "$row" in
            OK\|*) ;;
            NONE) continue ;;
            *) folder_age_hours=unknown
               folder_stamp=""
               if _budget_cap 5; then
                   folder_stamp="$(timeout -k "$_kill_grace" "$_cap_secs" stat -c %Y -- "/tmp/aads-wt-${mjob}" 2>/dev/null)" || folder_stamp=""
               fi
               if [[ "$folder_stamp" =~ ^[0-9]{1,11}$ ]]; then
                   folder_age_hours=$(( (now - 10#$folder_stamp) / 3600 ))
               fi
               echo "[reclaim-wt] retry job=${mjob} result=preserved_corrupt_marker folder_age_hours=${folder_age_hours} detail=${row#CORRUPT|}"; continue ;;
        esac
        IFS='|' read -r _ok m_status m_phase m_rework m_first m_att m_state <<< "$row"
        if [[ ! -d "/tmp/aads-wt-${mjob}" ]]; then
            [[ "${DRY_RUN:-0}" == 1 ]] || _marker_op remove "$mjob" >/dev/null 2>&1 || true
            echo "[reclaim-wt] retry job=$mjob result=absent"
            continue
        fi
        # Only pending markers handled in this invocation fence the startup
        # snapshot. Stops from a previous invocation return to normal retention
        # and count-cap policy, just like exhausted markers.
        case "$m_state" in
            exhausted|state_changed|lookup_failed) unset 'retry_excluded[$mjob]'; continue ;;
        esac
        [[ "$m_state" == pending ]] || continue
        m_att=$((10#$m_att))
        if (( m_att >= retry_max )); then
            _marker_write "$mjob" "$m_status" "$m_phase" "$m_rework" "$m_first" "$m_att" exhausted
            echo "[reclaim-wt] retry job=${mjob} result=exhausted attempts=${m_att} max=${retry_max} (folder preserved; retention policy applies)"
            continue
        fi
        only_job="$mjob" retry_stopped=""
        if [[ ! -d "/tmp/aads-wt-${only_job}" ]]; then
            result=absent; done_reason=""; _busy_info=""
        elif ! _retry_state_matches; then
            continue
        else
            _compute_allow_dirty
            _immediate_reclaim
        fi
        [[ -z "$retry_stopped" ]] || continue
        case "$result" in
            removed|absent) _marker_op remove "$mjob" >/dev/null 2>&1 || true ;;
            dry_run_candidate) ;;
            *) next_state=pending
               (( m_att + 1 < retry_max )) || next_state=exhausted
               _marker_write "$mjob" "$m_status" "$m_phase" "$m_rework" "$m_first" "$((m_att + 1))" "$next_state" ;;
        esac
        echo "[reclaim-wt] retry job=${mjob} status=${m_status} result=${result} reason=${done_reason:-caller_status} attempts=$((m_att + 1)) busy_by=${_busy_info:--} phase=${only_phase}"
    done
}

if [[ -n "$only_job" ]]; then
    marker_note=""
    if [[ "$lock_state" != ok ]]; then
        # 잠금을 못 잡으면 판정도 삭제도 하지 않는다(fail-closed). 폴더가 있으면 보존으로 보고한다.
        result=preserved done_reason="$lock_state" _busy_info="" phase_source=caller
        [[ -d "/tmp/aads-wt-${only_job}" ]] || result=absent
    else
        _immediate_reclaim
    fi
    if [[ "$lock_state" != ok ]]; then
        # 주기 회수가 다시 판정하도록 표식을 남긴다(표식 쓰기는 삭제가 아니다). 단계가 확정된 done 만 — 형식에 맞지 않으면 쓰지 않는다.
        if [[ "$lock_state" == locked && "$result" == preserved && "$only_status" == done && "$only_phase" != __unset__ && "${DRY_RUN:-0}" != 1 ]]; then
            m_first="$(date +%s)" m_att=1
            if mrow="$(_marker_op read "$only_job" 2>/dev/null)" && [[ "$mrow" == OK\|* ]]; then
                IFS='|' read -r _ _ _ _ m_first m_att _ <<< "$mrow"
                m_att=$((10#$m_att + 1))
            fi
            next_state=pending
            (( m_att < retry_max )) || next_state=exhausted
            _marker_write "$only_job" "$only_status" "$only_phase" "$only_is_rework" "$m_first" "$m_att" "$next_state"
            marker_note="retry_marker=written attempts=${m_att}"
        fi
    elif [[ "$result" == absent || "$result" == removed ]]; then
        [[ "${DRY_RUN:-0}" == 1 ]] || _marker_op remove "$only_job" >/dev/null 2>&1 || true
    elif [[ "$only_status" == done && "$result" == preserved && -n "$_busy_info" && "${DRY_RUN:-0}" != 1 ]]; then
        # 경로 점유(_path_busy)로 보존됐다 — 주기 회수가 다시 판정하도록 표식을 남긴다. 이미 있으면 첫 시각을 유지하고 횟수를 올린다.
        m_first="$(date +%s)" m_att=1
        if mrow="$(_marker_op read "$only_job" 2>/dev/null)" && [[ "$mrow" == OK\|* ]]; then
            IFS='|' read -r _ _ _ _ m_first m_att _ <<< "$mrow"
            m_att=$((10#$m_att + 1))
        fi
        next_state=pending
        (( m_att < retry_max )) || next_state=exhausted
        _marker_write "$only_job" "$only_status" "$only_phase" "$only_is_rework" "$m_first" "$m_att" "$next_state"
        marker_note="retry_marker=written attempts=${m_att}"
    fi
    echo "[reclaim-wt] immediate job=${only_job} status=${only_status:-none} result=${result} reason=${done_reason:-caller_status} reclaimed=${reclaimed} pinned=${pinned} skipped_pin_failed=${skipped_pin_failed} freed=${freed}MB preserved_unclean=${preserved_unclean} skipped_active=${skipped_active} skipped_archive_failed=${skipped_archive_failed} archived=${archived} phase=${only_phase} busy_by=${_busy_info:--} phase_source=${phase_source}${marker_note:+ $marker_note}"
    exit 0
fi

# 고아 임시 PG 스윕 (AADS-RUNNER-REAP-ORPHAN-TMP-PG-20261015, R-BG).
# 로직은 pipeline-runner.sh 의 temp-pg-reap 블록 한 벌이다 — 같은 디렉터리의 러너에서 잘라 쓴다(배포 단위 동일).
# environ 에 aads-wt-runner-<id> 가 있는데 /tmp/aads-wt-runner-<id> 가 이미 없고 클라이언트가 0 인 /tmp postmaster 만 정지한다.
if (( ! judge_only )) && [[ "${RUNNER_TEMP_PG_REAP:-1}" == 1 ]]; then
    temp_pg_self="${BASH_SOURCE[0]}"
    [[ "$temp_pg_self" == */* ]] || temp_pg_self="./$temp_pg_self"
    temp_pg_src="${RUNNER_TEMP_PG_SOURCE:-${temp_pg_self%/*}/pipeline-runner.sh}"
    temp_pg_block=""
    [[ -r "$temp_pg_src" ]] && temp_pg_block="$(sed -n '/^# >>> temp-pg-reap/,/^# <<< temp-pg-reap/p' "$temp_pg_src")"
    if [[ -n "$temp_pg_block" ]]; then
        eval "$temp_pg_block"
        _reap_orphan_temp_pg || true
    else
        echo "[reclaim-wt] temp-pg-reap block unavailable: $temp_pg_src" >&2
    fi
fi

declare -a cap_paths=()
declare -A cap_common=() cap_mtime=()

now="$(date +%s)"
if (( ! judge_only )); then _process_retry_markers; fi
wt_glob="${RUNNER_WT_GLOB:-/tmp/aads-wt-runner-*}"
# Expand only the supplied glob, without shell word splitting.
mapfile -t wt_paths < <(compgen -G "$wt_glob" || true)
# 완료 시각을 배열 인덱스로 쓰면 Bash가 오래된 순서로 펼친다. 같은 초에 끝난 작업은 모두 유지한다.
declare -a by_completed=() ordered_paths=() unknown_paths=()
for path in "${wt_paths[@]}"; do
    [[ "$path" == /tmp/* && "${path##*/}" =~ ^aads-wt-runner-[0-9a-zA-Z_-]+$ && -d "$path" && ! -L "$path" ]] || continue
    job_id="${path##*/aads-wt-}"
    [[ -z "${retry_excluded[$job_id]:-}" ]] || continue
    if [[ "$path" == "$repo_real" || "$path" == "$compose_real" || "$path" == "$deploy_real" ]]; then
        skipped_active=$((skipped_active + 1))
        continue
    fi
    case "${job_status[$job_id]:-}" in
        done)
            if ! _clean_done_eligible "$job_id"; then
                skipped_recent=$((skipped_recent + 1))
                continue
            fi ;;
        error|cancelled|rejected|rejected_done|failed)
            if ! _failed_retention_ok "$job_id"; then
                skipped_recent=$((skipped_recent + 1))
                echo "[reclaim-wt] preserved (completed within retention or unknown) path=$path"
                continue
            fi ;;
        "") unknown_paths+=("$path"); continue ;;
        *) skipped_active=$((skipped_active + 1)); continue ;;
    esac
    by_completed[10#${job_completed[$job_id]}]+="$path"$'\n'
done
for stamp in "${!by_completed[@]}"; do
    while IFS= read -r path; do
        [[ -z "$path" ]] || ordered_paths+=("$path")
    done <<< "${by_completed[$stamp]}"
done
ordered_paths+=("${unknown_paths[@]}")
for path in "${ordered_paths[@]}"; do
    if _budget_exhausted || _sweep_cap_reached; then break; fi
    [[ -d "$path" ]] || continue
    job_id="${path##*/aads-wt-}"
    status="${job_status[$job_id]:-}"
    if [[ -z "$status" ]]; then
        # 상태 불명은 보존한다. 기존 요약의 최근/불명 구분에만 mtime을 쓴다.
        if [[ "${RUNNER_WT_ALLOW_NO_DB:-0}" == 1 && "$_no_db_warned" != 1 ]]; then
            _no_db_warned=1
            echo "[reclaim-wt] warning: RUNNER_WT_ALLOW_NO_DB=1 ignored — unknown-status worktrees are always preserved" >&2
        fi
        _budget_cap 15 || break
        if recent="$(timeout -k "$_kill_grace" "$_cap_secs" find "$path" -xdev -newermt "@$((now - retention * 3600))" -print -quit 2>/dev/null)" && [[ -n "$recent" ]]; then
            skipped_recent=$((skipped_recent + 1))
        else
            skipped_unknown=$((skipped_unknown + 1))
        fi
        continue
    fi
    if _verdict_cached "$path"; then
        skipped_cached=$((skipped_cached + 1)); continue
    fi
    unknown_before=$skipped_unknown_repo
    _validate_runner_worktree "$path" || {
        if [[ -d "$path" ]] && (( skipped_unknown_repo > unknown_before && ! budget_expired )) &&
            [[ "$_wt_reason" != timeout && "$_wt_reason" != killed && "$_wt_reason" != budget ]]; then
            _verdict_save "$path" unknown_repo
        fi
        continue
    }
    if (( budget_expired )); then break; fi

    if [[ "$status" == done ]]; then
        if _long_terminal_eligible "$path"; then
            # Reuse archive guards including ignored non-cache protection.
            allow_dirty_archive=1 long_archive=1
            _reclaim_path "$path" "$job_id" "$common_real" 0 1 || true
            allow_dirty_archive=0 long_archive=0
        else
            _reclaim_path "$path" "$job_id" "$common_real" 0 1 || true
        fi
        continue
    fi

    cutoff=$((now - retention * 3600))
    # A top-level directory's mtime misses edits to files in subdirectories.
    _budget_cap 15 || break
    recent="$(timeout -k "$_kill_grace" "$_cap_secs" find "$path" -xdev -newermt "@$cutoff" -print -quit 2>/dev/null)" || {
        skipped_active=$((skipped_active + 1))
        echo "[reclaim-wt] cannot inspect timestamps: $path" >&2
        continue
    }
    if [[ -n "$recent" ]]; then
        skipped_recent=$((skipped_recent + 1))
        if (( max_keep > 0 )); then
            # Newest of directory and its .git link; top-level entry mtime alone is cheap and stable.
            # 검사 실패(nonzero/124/137/빈값/형식 오류)를 0 으로 치환하지 않는다 — 0 은 "가장 오래됨" 이라 삭제 후보 1순위가 된다.
            # 실패한 후보는 수량상한 후보 목록에 넣지 않는다(보존). 다른 후보의 정책은 그대로다.
            m1="" m2="" m_rc=0 m_ok=1
            if _budget_cap 15; then
                m1="$(timeout -k "$_kill_grace" "$_cap_secs" find "$path" -maxdepth 0 -printf '%T@' 2>/dev/null)" || m_rc=$?
            else
                m_rc=124
            fi
            if (( m_rc != 0 )); then
                m_ok=0; echo "[reclaim-wt] cap probe failed: kind=mtime_dir path=$path rc=$m_rc reason=find_failed (candidate excluded from cap list)" >&2
            elif ! [[ "$m1" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
                m_ok=0; echo "[reclaim-wt] cap probe failed: kind=mtime_dir path=$path rc=0 reason=malformed_or_empty_output (candidate excluded from cap list)" >&2
            fi
            if (( m_ok )); then
                m_rc=0
                if _budget_cap 15; then
                    m2="$(timeout -k "$_kill_grace" "$_cap_secs" find "$path/.git" -maxdepth 0 -printf '%T@' 2>/dev/null)" || m_rc=$?
                else
                    m_rc=124
                fi
                if (( m_rc != 0 )); then
                    m_ok=0; echo "[reclaim-wt] cap probe failed: kind=mtime_git path=$path rc=$m_rc reason=find_failed (candidate excluded from cap list)" >&2
                elif ! [[ "$m2" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
                    m_ok=0; echo "[reclaim-wt] cap probe failed: kind=mtime_git path=$path rc=0 reason=malformed_or_empty_output (candidate excluded from cap list)" >&2
                fi
            fi
            if (( ! m_ok )); then continue; fi
            m1="${m1%.*}"; m2="${m2%.*}"
            cap_paths+=("$path")
            cap_common["$path"]="$common_real"
            cap_mtime["$path"]=$(( m1 > m2 ? m1 : m2 ))
        fi
        continue
    fi

    case "$status" in
        error|cancelled|rejected_done)
            if _long_terminal_eligible "$path"; then
                allow_dirty_archive=1 long_archive=1
                _reclaim_path "$path" "$job_id" "$common_real" 0 1 || true
                allow_dirty_archive=0 long_archive=0
            else
                # Preserve the existing ordinary terminal-retention path.
                _reclaim_path "$path" "$job_id" "$common_real" 0 || true
            fi ;;
        *) _reclaim_path "$path" "$job_id" "$common_real" 0 || true ;;
    esac
done

# Second pass: among age-skipped worktrees, keep only the newest max_keep
# reclaimable ones. Preserved kinds (busy, rejected, unknown status) never count.
if (( max_keep > 0 )) && (( ${#cap_paths[@]} > max_keep )) && ! _budget_exhausted; then
    eligible=()
    for cp in "${cap_paths[@]}"; do
        cap_status=""
        if (( db_ready )); then cap_status="${job_status[${cp##*/aads-wt-}]:-}"; fi
        case "$cap_status" in
            error|cancelled|rejected_done|failed)
                # 수량 상한도 최소 보존 기간을 우회하지 못한다: 완료 시각이 retention 이내/불명이면 후보에서 뺀다.
                if _failed_retention_ok "${cp##*/aads-wt-}"; then eligible+=("$cp"); fi ;;
        esac
    done
    if (( ${#eligible[@]} > max_keep )); then
        sorted=()
        for cp in "${eligible[@]}"; do
            pos=${#sorted[@]}
            cp_mtime="${cap_mtime[$cp]}"
            while (( pos > 0 )); do
                prev="${sorted[pos-1]}"
                prev_mtime="${cap_mtime[$prev]}"
                if (( cp_mtime > prev_mtime )) || { (( cp_mtime == prev_mtime )) && [[ "$cp" > "$prev" ]]; }; then
                    pos=$((pos - 1))
                else
                    break
                fi
            done
            sorted=("${sorted[@]:0:pos}" "$cp" "${sorted[@]:pos}")
        done
        kept=0
        for cp in "${sorted[@]}"; do
            if _budget_exhausted || _sweep_cap_reached; then break; fi
            if _path_busy "$cp"; then continue; fi
            if (( budget_expired )); then break; fi
            if (( kept < max_keep )); then kept=$((kept + 1)); continue; fi
            if _reclaim_path "$cp" "${cp##*/aads-wt-}" "${cap_common[$cp]}" 1; then
                reclaimed_over_cap=$((reclaimed_over_cap + 1))
            fi
        done
    fi
fi

if (( ! judge_only )) && [[ "${DRY_RUN:-0}" != 1 ]]; then
    if [[ -d "$archive_dir" ]] && _budget_cap 15; then
        timeout -k "$_kill_grace" "$_cap_secs" find "$archive_dir" -maxdepth 1 -type f -name '*.bundle' -mmin +"$((archive_max_age * 1440))" -delete 2>/dev/null || echo "[reclaim-wt] archive pruning failed" >&2
    fi
fi
if _budget_exhausted; then
    echo "[reclaim-wt] time budget exhausted (RUNNER_WT_TOTAL_BUDGET=${RUNNER_WT_TOTAL_BUDGET:-270}s): in-progress and remaining candidates preserved for the next run"
fi
if (( judge_only )); then echo "[reclaim-wt] v2_disabled candidates=${candidates}"; fi
echo "[reclaim-wt] reclaimed=${reclaimed} freed=${freed}MB archived=${archived} skipped_active=${skipped_active} skipped_recent=${skipped_recent} skipped_unknown=${skipped_unknown} skipped_unknown_repo=${skipped_unknown_repo} skipped_archive_failed=${skipped_archive_failed} reclaimed_over_cap=${reclaimed_over_cap} status_source=${status_source} skipped_cached=${skipped_cached} pinned=${pinned} skipped_pin_failed=${skipped_pin_failed} inspected=${inspected} candidates=${candidates}"

# Opt-in scratch sweep is isolated from the registered-worktree result above.
# Python handles byte-safe /proc reads; all filesystem scans have bounded runtimes.
if (( ! judge_only )) && [[ "${RUNNER_SCRATCH_RECLAIM:-0}" == 1 ]] && _budget_cap 240; then
    if ! _RECLAIM_CAP_SECS="$_cap_secs" _RECLAIM_KILL_GRACE="$_kill_grace" timeout -k "$_kill_grace" "$_cap_secs" python3 - <<'PY'
import fnmatch
import os
from pathlib import Path
import re
import signal
import subprocess
import time

# 바깥 timeout 의 TERM 시한(_cap_secs)을 이 프로세스의 전체 마감으로 쓴다. 하위 명령은 새 세션(프로세스 그룹)에서
# 돌리고 마감·TERM 수신 시 그룹째 TERM→KILL 한다 — 손자 프로세스가 남지 않는다. 마감 초과는 보존(실패) 처리다.
DEADLINE = time.monotonic() + float(os.environ['_RECLAIM_CAP_SECS']) - 0.5
GRACE = float(os.environ['_RECLAIM_KILL_GRACE'])
_live = []


class Expired(Exception):
    pass


def _reap(proc):
    for sig, wait in ((signal.SIGTERM, GRACE / 2), (signal.SIGKILL, GRACE)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass
        try:
            proc.wait(wait)
            break
        except subprocess.TimeoutExpired:
            continue
    try:
        os.killpg(proc.pid, signal.SIGKILL)  # 리더가 먼저 죽어도 그룹에 남은 손자까지 정리한다.
    except ProcessLookupError:
        pass


def _on_term(signum, frame):
    for proc in list(_live):
        _reap(proc)
    raise SystemExit(128 + signum)


signal.signal(signal.SIGTERM, _on_term)


def run(cmd, limit, **kw):
    """cmd 를 새 프로세스 그룹에서 min(limit, 남은 마감) 초 안에 실행한다. 초과하면 그룹을 죽이고 Expired."""
    left = DEADLINE - time.monotonic()
    if left < 1:
        raise Expired()
    proc = subprocess.Popen(cmd, start_new_session=True, **kw)
    _live.append(proc)
    try:
        out, err = proc.communicate(timeout=min(limit, left))
    except subprocess.TimeoutExpired:
        raise Expired()
    finally:
        # 정상 종료여도 남은 손자가 있을 수 있으므로 그룹을 정리한다.
        _reap(proc)
        _live.remove(proc)
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def sweep():
    root = Path(os.environ.get('RUNNER_SCRATCH_ROOT', '/tmp'))
    if not root.is_absolute() or root.is_symlink() or root.resolve(strict=True) != root or root == Path('/'):
        raise ValueError('unsafe scratch root')
    hours = os.environ.get('RUNNER_SCRATCH_RETENTION_HOURS', '24')
    limit = os.environ.get('RUNNER_SCRATCH_MAX_REMOVE', '30')
    if not re.fullmatch(r'[0-9]{1,6}', hours) or not re.fullmatch(r'[0-9]{1,6}', limit):
        raise ValueError('invalid scratch retention or removal limit')
    cutoff = time.time() - max(24, int(hours)) * 3600
    prefixes = os.environ.get('RUNNER_SCRATCH_PREFIXES', 'go100-unit-release- go100-review- go100-fe-release- go100-release-verify- aads-rr-tree.').split()
    if any(not re.fullmatch(r'[A-Za-z0-9._-]+', p) or '..' in p for p in prefixes):
        raise ValueError('unsafe scratch prefix')
    protect = os.environ.get('RUNNER_SCRATCH_PROTECT', '').split()
    dry = os.environ.get('RUNNER_SCRATCH_DRY_RUN', '0') == '1'
    removed = freed = recent = inuse = protected = selected = 0

    def busy(path):
        needle = os.fsencode(path)
        try:
            for proc in Path('/proc').iterdir():
                if not proc.name.isdigit():
                    continue
                try:
                    for field in ('environ', 'cmdline'):
                        if needle in (proc / field).read_bytes():
                            return True
                    for link in [proc / 'cwd', *list((proc / 'fd').iterdir())]:
                        try:
                            target = os.readlink(link)
                        except FileNotFoundError:
                            # Exited processes, closed descriptors and kernel threads.
                            continue
                        if target == str(path) or target.startswith(str(path) + '/') or target == str(path) + ' (deleted)':
                            return True
                except (FileNotFoundError, ProcessLookupError):
                    continue
        except OSError:
            return True  # Permission/incomplete-probe errors always preserve.
        return False

    for path in sorted(root.iterdir()):
        name = path.name
        if not any(name.startswith(p) for p in prefixes):
            continue
        if not re.fullmatch(r'[A-Za-z0-9._-]+', name) or '..' in name or path.is_symlink():
            continue
        if path.resolve(strict=True) != root / name:
            continue
        sidecar = name.endswith(('.log', '.rc'))
        if (sidecar and not path.is_file()) or (not sidecar and not path.is_dir()):
            continue
        if (any(fnmatch.fnmatchcase(name, p) for p in ('pytest-of-*', 'systemd-private-*', 'de_*'))
                or 'ckpt' in name.lower() or 'checkpoint' in name.lower()
                or name in protect or str(path) in protect):
            protected += 1
            continue
        if selected >= int(limit):
            continue
        scan = run(['find', str(path), '-xdev', '-newermt', '@' + str(cutoff), '-print', '-quit'], 15, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if scan.returncode:
            print('[reclaim-scratch] warning: age scan failed ' + str(path), flush=True)
            continue
        if scan.stdout:
            recent += 1
            continue
        if busy(path):
            inuse += 1
            continue
        size = run(['du', '-sxm', '--', str(path)], 15, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if size.returncode:
            print('[reclaim-scratch] warning: size scan failed ' + str(path), flush=True)
            continue
        mb = int(size.stdout.split()[0])
        # Revalidate identity after the probes before handing the path to rm.
        if path.is_symlink() or path.resolve(strict=True) != root / name:
            continue
        selected += 1
        if dry:
            print(f'[reclaim-scratch] would-remove {path} {mb}', flush=True)
        else:
            result = run(['rm', '-rf', '--one-file-system', '--', str(path)], 60)
            if result.returncode:
                print('[reclaim-scratch] warning: removal failed ' + str(path), flush=True)
                continue
            removed += 1
            freed += mb
    print(f'[reclaim-scratch] removed={removed} freed_mb={freed} skipped_recent={recent} skipped_inuse={inuse} skipped_protect={protected}', flush=True)


try:
    sweep()
except Expired:
    print('[reclaim-scratch] warning: time budget exhausted; remaining candidates preserved', flush=True)
    raise SystemExit(1)
except Exception as exc:
    print(f'[reclaim-scratch] warning: {exc}', flush=True)
    raise SystemExit(1)
PY
    then
        echo "[reclaim-scratch] warning: scratch sweep failed; worktree result unchanged" >&2
    fi
fi
