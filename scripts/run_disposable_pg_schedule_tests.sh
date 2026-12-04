#!/bin/bash
# 근무표(work_schedule) PostgreSQL 통합시험 2건 전용 일회용 DB 실행기.
#
# 실행하는 시험(이 두 개뿐이다):
#   tests/unit/test_obys_schedule_replace_parallel.py::test_postgres_concurrent_pattern_replacement
#   tests/unit/test_obys_work_schedules.py::test_save_keep_and_overwrite_postgres_temp_fixture
#
# 안전 계약
#   - 기본은 계획 출력(dry-run)이다. Docker 는 --execute 를 줄 때만 실행한다.
#   - 이미지: 로컬 pgvector/pgvector:pg15 를 image id(sha256)로 고정하고 --pull never.
#     로컬 id 가 다르면 실행을 거부한다(새로 받지 않는다).
#   - DB 컨테이너: --network none, 호스트 포트 없음, 호스트 bind·named volume·--mount 없음,
#     데이터 디렉터리는 크기 상한 tmpfs. 생성 직후 inspect 필드별로 검사하고 어긋나면 중단.
#   - 자원·시간 상한: --memory 512m --cpus 1 --pids-limit 256, docker 명령마다 timeout,
#     시험 전체 timeout 900초.
#   - 시험 컨테이너는 run_unit_tests.sh 가 띄우고 DB 컨테이너의 네트워크 네임스페이스만
#     공유한다(기존 REVIEW_EVIDENCE_NETWORK=container:<id> 경로 재사용).
#     접속은 127.0.0.1 trust 라 비밀값이 없다. 호스트의 기존 DSN 값은 덮어쓴다.
#   - 정리: 이 실행이 만든 DB 컨테이너 id 와, 그 네트워크를 공유한 이 worktree 의 시험
#     컨테이너만 지운다. 이름 패턴·라벨 일괄 삭제는 하지 않는다.
#   - 판정: 두 시험 통과 AND DB·시험 컨테이너 부재 확인일 때만 PASS·종료코드 0.
#     삭제 실패·조회 실패(unknown)·잔존은 모두 FAIL·nonzero. 판정은 정리 뒤에 낸다.
#   - SQL DROP/TRUNCATE 를 실행하지 않는다. 시험 스키마는 컨테이너와 함께 사라진다.
#   - 운영 DB·.env 를 읽지 않는다.
#
# 사용: scripts/run_disposable_pg_schedule_tests.sh [--execute] [--evidence-dir DIR]
# 종료코드: 0 = PASS (dry-run 은 0), 1 = 실패, 2 = 실행 거부/불가, 129/130/143 = 신호 중단
# 시험용: DISPOSABLE_PG_SOURCE_ONLY=1 로 source 하면 함수만 정의하고 main 을 실행하지 않는다.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PG_IMAGE_REF="pgvector/pgvector:pg15"
PG_IMAGE_ID="sha256:7f5681e45237acdf546cf7cdc0dfc0ed7752ede857fda6e54f6ea21b936f8742"
PG_DB="schedule_fixture"
PG_DATA="/var/lib/postgresql/data"
TESTS=(
    "tests/unit/test_obys_schedule_replace_parallel.py::test_postgres_concurrent_pattern_replacement"
    "tests/unit/test_obys_work_schedules.py::test_save_keep_and_overwrite_postgres_temp_fixture"
)
ISO_FMT='{{.HostConfig.NetworkMode}}{{println}}{{json .HostConfig.PortBindings}}{{println}}{{json .HostConfig.Binds}}{{println}}{{json .HostConfig.Mounts}}{{println}}{{json .HostConfig.Tmpfs}}{{println}}{{.Image}}{{println}}{{.HostConfig.Privileged}}{{println}}{{range .Mounts}}{{.Type}}|{{.Destination}};{{end}}'

EXECUTE=0
EVIDENCE_DIR=""
NAME=""
CID=""
LOG="/dev/null"
TEST_OUT="/dev/null"
TEST_PID=""
TESTS_PASSED=0

log() { echo "$*" | tee -a "$LOG"; }

build_docker_run() {
    DOCKER_RUN=(docker run -d --pull never --name "$NAME"
        --label aads.disposable_pg=1 --label "aads.worktree=$ROOT"
        --network none
        --memory 512m --cpus 1 --pids-limit 256
        --tmpfs /var/lib/postgresql/data:rw,size=256m
        -e POSTGRES_HOST_AUTH_METHOD=trust -e POSTGRES_DB="$PG_DB"
        "$PG_IMAGE_ID")
}

print_plan() {
    echo "plan: image check  : docker image inspect --format '{{.Id}}' $PG_IMAGE_REF == $PG_IMAGE_ID"
    printf 'plan: create db    : timeout 60'; printf ' %q' "${DOCKER_RUN[@]}"; echo
    echo "plan: isolation    : inspect 필드별 — NetworkMode=none, PortBindings {}/null, Binds null/[], HostConfig.Mounts null/[], Tmpfs 에 $PG_DATA, Mounts 는 tmpfs|$PG_DATA 만, Image=id, Privileged=false"
    echo "plan: readiness    : docker exec <cid> pg_isready -h 127.0.0.1 -U postgres -d $PG_DB (3초×30회)"
    echo "plan: tests        : AADS_TEST_POSTGRES_DSN=postgresql://postgres@127.0.0.1:5432/$PG_DB AADS_TEST_POSTGRES_DISPOSABLE=1 REVIEW_EVIDENCE_NETWORK=container:<cid> timeout -k 10 900 bash scripts/run_unit_tests.sh ${TESTS[*]} -rs"
    echo "plan: cleanup      : 시험 컨테이너(aads.unit_test=1, aads.worktree=$ROOT, NetworkMode=container:<cid>) → DB <cid> 순서로 docker rm -f -v, 이후 부재 재조회"
    echo "plan: verdict      : 정리 확인 뒤에만 — rc=0·'2 passed'·skipped 0 AND 잔존 0(조회 실패는 unknown=FAIL)"
}

# 존재 확인: 0=있음, 1=없음, 2=조회 실패(unknown). 실패를 '없음'으로 바꾸지 않는다.
container_exists() {
    local out
    out="$(timeout 15 docker ps -aq --no-trunc --filter "id=$1")" || return 2
    [ -n "$out" ] && return 0
    return 1
}

# 이 실행의 시험 컨테이너 id 목록. 조회 실패면 nonzero(출력 신뢰 불가).
list_test_containers() {
    local ids id mode
    ids="$(timeout 15 docker ps -aq --no-trunc --filter label=aads.unit_test=1 --filter "label=aads.worktree=$ROOT")" || return 1
    for id in $ids; do
        mode="$(timeout 15 docker inspect --format '{{.HostConfig.NetworkMode}}' "$id")" || return 1
        [ "$mode" = "container:$CID" ] && echo "$id"
    done
    return 0
}

# 0 = 이 실행이 만든 DB·시험 컨테이너가 모두 없음을 확인함. 그 외는 모두 nonzero.
cleanup_owned() {
    local ok=0 ids id st
    [ -n "$CID" ] || return 0
    if ids="$(list_test_containers)"; then
        for id in $ids; do
            timeout 30 docker rm -f -v "$id" >/dev/null 2>&1 || { log "cleanup: test container rm failed: ${id:0:12}"; ok=1; }
        done
    else
        log "cleanup: test container query failed (unknown)"; ok=1
    fi
    timeout 30 docker rm -f -v "$CID" >/dev/null 2>&1 || { log "cleanup: db container rm failed: ${CID:0:12}"; ok=1; }
    container_exists "$CID"; st=$?
    case "$st" in
        1) log "cleanup: db container gone: ${CID:0:12}" ;;
        0) log "cleanup: db container remains: ${CID:0:12}"; ok=1 ;;
        *) log "cleanup: db container state unknown (query failed): ${CID:0:12}"; ok=1 ;;
    esac
    if ids="$(list_test_containers)"; then
        if [ -n "$ids" ]; then
            log "cleanup: test containers remain: $(echo "$ids" | cut -c1-12 | tr '\n' ' ')"; ok=1
        else
            log "cleanup: test containers gone"
        fi
    else
        log "cleanup: test container state unknown (query failed)"; ok=1
    fi
    return "$ok"
}

stop_test_run() {
    [ -n "$TEST_PID" ] || return 0
    kill -TERM "$TEST_PID" 2>/dev/null
    for _ in $(seq 1 30); do kill -0 "$TEST_PID" 2>/dev/null || break; sleep 1; done
    kill -KILL "$TEST_PID" 2>/dev/null
    TEST_PID=""
}

# 최종 판정은 여기서만 낸다 — 정리 확인이 판정보다 먼저다.
on_exit() {
    local rc=$? cleanup_rc=0
    trap - EXIT INT TERM HUP
    stop_test_run
    cleanup_owned || cleanup_rc=1
    if [ "$rc" = 0 ] && [ "$TESTS_PASSED" = 1 ] && [ "$cleanup_rc" = 0 ]; then
        log "verdict: PASS (2 passed, 0 skipped, cleanup confirmed); evidence=$LOG"
        exit 0
    fi
    [ "$rc" = 0 ] && rc=1
    log "verdict: FAIL (rc=$rc tests_passed=$TESTS_PASSED cleanup_confirmed=$([ "$cleanup_rc" = 0 ] && echo yes || echo no)); evidence=$LOG"
    exit "$rc"
}

check_isolation() {
    local out m
    local -a f
    out="$(timeout 15 docker inspect --format "$ISO_FMT" "$CID")" || { log "isolation: inspect failed (unknown)"; return 1; }
    mapfile -t f <<<"$out"
    [ "${#f[@]}" -ge 7 ] || { log "isolation: unexpected inspect output (${#f[@]} lines)"; return 1; }
    [ "${f[0]}" = none ] || { log "isolation violated: NetworkMode=${f[0]}"; return 1; }
    case "${f[1]}" in '{}'|null) ;; *) log "isolation violated: PortBindings=${f[1]}"; return 1 ;; esac
    case "${f[2]}" in null|'[]') ;; *) log "isolation violated: Binds=${f[2]}"; return 1 ;; esac
    case "${f[3]}" in null|'[]') ;; *) log "isolation violated: HostConfig.Mounts=${f[3]}"; return 1 ;; esac
    grep -qF "\"$PG_DATA\":" <<<"${f[4]}" || { log "isolation violated: Tmpfs=${f[4]}"; return 1; }
    [ "${f[5]}" = "$PG_IMAGE_ID" ] || { log "isolation violated: Image=${f[5]}"; return 1; }
    [ "${f[6]}" = false ] || { log "isolation violated: Privileged=${f[6]}"; return 1; }
    local IFS=';'
    for m in ${f[7]:-}; do
        [ -z "$m" ] && continue
        [ "$m" = "tmpfs|$PG_DATA" ] || { log "isolation violated: mount $m"; return 1; }
    done
    log "isolation: ok network=none ports=${f[1]} binds=${f[2]} mounts=[${f[7]:-}] tmpfs=${f[4]}"
    return 0
}

run_tests() {
    export AADS_TEST_POSTGRES_DSN="postgresql://postgres@127.0.0.1:5432/$PG_DB"
    export AADS_TEST_POSTGRES_DISPOSABLE=1
    export REVIEW_EVIDENCE_NETWORK="container:$CID"
    unset REVIEW_EVIDENCE_TEST_DB_URL
    log "tests: ${TESTS[*]}"
    timeout -k 10 900 bash "$ROOT/scripts/run_unit_tests.sh" "${TESTS[@]}" -rs >"$TEST_OUT" 2>&1 &
    TEST_PID=$!
    wait "$TEST_PID"
    local rc=$?
    TEST_PID=""
    cat "$TEST_OUT" >>"$LOG"
    return "$rc"
}

tests_output_ok() {
    grep -Eq '(^|[^0-9])2 passed' "$TEST_OUT" && ! grep -Eq 'skipped|failed|error' "$TEST_OUT"
}

main() {
    while [ $# -gt 0 ]; do
        case "$1" in
            --execute) EXECUTE=1 ;;
            --evidence-dir) EVIDENCE_DIR="${2:?--evidence-dir 값이 필요합니다}"; shift ;;
            -h|--help) sed -n '2,31p' "${BASH_SOURCE[0]}"; return 0 ;;
            *) echo "알 수 없는 인자: $1" >&2; return 2 ;;
        esac
        shift
    done
    NAME="aads-disposable-pg-$$-$RANDOM"
    build_docker_run
    if [ "$EXECUTE" != 1 ]; then
        print_plan
        echo "dry-run: Docker 를 실행하지 않았습니다. 실행하려면 --execute 를 주십시오."
        return 0
    fi

    [ -n "$EVIDENCE_DIR" ] || EVIDENCE_DIR="$(mktemp -d /tmp/disposable-pg-evidence-XXXXXX)" || return 2
    mkdir -p "$EVIDENCE_DIR" || return 2
    LOG="$EVIDENCE_DIR/run.log"
    TEST_OUT="$EVIDENCE_DIR/pytest.out"
    : >"$TEST_OUT"

    command -v docker >/dev/null 2>&1 && timeout 15 docker info >/dev/null 2>&1 \
        || { log "docker unavailable; NOT executed; rc=2"; return 2; }
    local actual_id
    actual_id="$(timeout 15 docker image inspect --format '{{.Id}}' "$PG_IMAGE_REF" 2>/dev/null)"
    if [ "$actual_id" != "$PG_IMAGE_ID" ]; then
        log "image mismatch: local=$actual_id expected=$PG_IMAGE_ID; refusing (no pull); rc=2"
        return 2
    fi

    # 여기부터 만든 것은 on_exit 가 정리하고, 판정도 on_exit 가 낸다.
    trap on_exit EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    trap 'exit 129' HUP

    log "start: $(TZ=Asia/Seoul date '+%F %T KST') head=$(git -C "$ROOT" rev-parse HEAD 2>/dev/null || echo unknown) image=$PG_IMAGE_ID"
    CID="$(timeout 60 "${DOCKER_RUN[@]}")"
    local run_rc=$?
    if [ "$run_rc" != 0 ] || [[ ! "$CID" =~ ^[0-9a-f]{64}$ ]]; then
        # 생성 도중 timeout 이면 id 를 못 받았을 수 있다 — 이 실행의 고유 이름+라벨로만 회수한다.
        CID="$(timeout 15 docker ps -aq --no-trunc --filter "name=^${NAME}\$" --filter label=aads.disposable_pg=1 2>/dev/null | head -1)"
        log "create failed (rc=$run_rc); rc=1"
        exit 1
    fi
    log "db container: ${CID:0:12} name=$NAME"
    check_isolation || exit 1

    local ready=0
    for _ in $(seq 1 30); do
        if timeout 3 docker exec "$CID" pg_isready -h 127.0.0.1 -U postgres -d "$PG_DB" >/dev/null 2>&1; then ready=1; break; fi
        sleep 1
    done
    [ "$ready" = 1 ] || { log "database readiness timeout; rc=1"; exit 1; }

    run_tests
    local rc=$?
    if [ "$rc" = 0 ] && tests_output_ok; then
        TESTS_PASSED=1
        log "tests: 2 passed, 0 skipped (verdict pending cleanup)"
        exit 0
    fi
    log "tests: not passed (run_unit_tests rc=$rc)"
    exit 1
}

if [ "${DISPOSABLE_PG_SOURCE_ONLY:-}" = 1 ]; then
    return 0 2>/dev/null || exit 0
fi
main "$@"
