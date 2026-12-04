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
#   - DB 컨테이너: --network none, 호스트 포트 없음, 호스트 bind·named volume 없음.
#     데이터 디렉터리는 크기 상한 tmpfs — 이미지 VOLUME 이 익명 볼륨으로 남지 않게 한다.
#   - 자원·시간 상한: --memory 512m --cpus 1 --pids-limit 256, docker 명령마다 timeout,
#     시험 전체 timeout 900초.
#   - 시험 컨테이너는 run_unit_tests.sh 가 띄우고 DB 컨테이너의 네트워크 네임스페이스만
#     공유한다(기존 REVIEW_EVIDENCE_NETWORK=container:<id> 경로 재사용).
#     접속은 127.0.0.1 trust 라 비밀값이 없다. 호스트의 기존 DSN 값은 덮어쓴다.
#   - 정리: trap 이 이 실행이 만든 컨테이너 id 하나만 docker rm -f -v 한다.
#     이름 패턴·라벨 일괄 삭제는 하지 않는다.
#   - SQL DROP/TRUNCATE 를 실행하지 않는다. 시험 스키마는 컨테이너와 함께 사라진다.
#   - 운영 DB·.env 를 읽지 않는다.
#
# 사용: scripts/run_disposable_pg_schedule_tests.sh [--execute] [--evidence-dir DIR]
# 종료코드: 0 = 2 passed·skip 0 (dry-run 은 0), 1 = 실패, 2 = 실행 거부/불가
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PG_IMAGE_REF="pgvector/pgvector:pg15"
PG_IMAGE_ID="sha256:7f5681e45237acdf546cf7cdc0dfc0ed7752ede857fda6e54f6ea21b936f8742"
PG_DB="schedule_fixture"
TESTS=(
    "tests/unit/test_obys_schedule_replace_parallel.py::test_postgres_concurrent_pattern_replacement"
    "tests/unit/test_obys_work_schedules.py::test_save_keep_and_overwrite_postgres_temp_fixture"
)

EXECUTE=0
EVIDENCE_DIR=""
while [ $# -gt 0 ]; do
    case "$1" in
        --execute) EXECUTE=1 ;;
        --evidence-dir) EVIDENCE_DIR="${2:?--evidence-dir 값이 필요합니다}"; shift ;;
        -h|--help) sed -n '2,27p' "$0"; exit 0 ;;
        *) echo "알 수 없는 인자: $1" >&2; exit 2 ;;
    esac
    shift
done

NAME="aads-disposable-pg-$$-$RANDOM"
DOCKER_RUN=(docker run -d --pull never --name "$NAME"
    --label aads.disposable_pg=1 --label "aads.worktree=$ROOT"
    --network none
    --memory 512m --cpus 1 --pids-limit 256
    --tmpfs /var/lib/postgresql/data:rw,size=256m
    -e POSTGRES_HOST_AUTH_METHOD=trust -e POSTGRES_DB="$PG_DB"
    "$PG_IMAGE_ID")

print_plan() {
    echo "plan: image check  : docker image inspect --format '{{.Id}}' $PG_IMAGE_REF == $PG_IMAGE_ID"
    printf 'plan: create db    : timeout 60'; printf ' %q' "${DOCKER_RUN[@]}"; echo
    echo "plan: isolation    : docker inspect <cid> → NetworkMode=none, PortBindings 없음, bind/volume mount 0"
    echo "plan: readiness    : docker exec <cid> pg_isready -h 127.0.0.1 -U postgres -d $PG_DB (3초×30회)"
    echo "plan: tests        : AADS_TEST_POSTGRES_DSN=postgresql://postgres@127.0.0.1:5432/$PG_DB AADS_TEST_POSTGRES_DISPOSABLE=1 REVIEW_EVIDENCE_NETWORK=container:<cid> timeout 900 bash scripts/run_unit_tests.sh ${TESTS[*]} -rs"
    echo "plan: verdict      : rc=0 이고 '2 passed', 'skipped' 0건"
    echo "plan: cleanup(trap): timeout 30 docker rm -f -v <cid> (이 실행이 만든 id 하나만), 이후 잔존 0 확인"
}

if [ "$EXECUTE" != 1 ]; then
    print_plan
    echo "dry-run: Docker 를 실행하지 않았습니다. 실행하려면 --execute 를 주십시오."
    exit 0
fi

if [ -z "$EVIDENCE_DIR" ]; then
    EVIDENCE_DIR="$(mktemp -d /tmp/disposable-pg-evidence-XXXXXX)" || exit 2
fi
mkdir -p "$EVIDENCE_DIR" || exit 2
LOG="$EVIDENCE_DIR/run.log"
log() { echo "$*" | tee -a "$LOG"; }

command -v docker >/dev/null 2>&1 && timeout 15 docker info >/dev/null 2>&1 \
    || { log "docker unavailable; NOT executed; rc=2"; exit 2; }

actual_id="$(timeout 15 docker image inspect --format '{{.Id}}' "$PG_IMAGE_REF" 2>/dev/null)"
if [ "$actual_id" != "$PG_IMAGE_ID" ]; then
    log "image mismatch: local=$actual_id expected=$PG_IMAGE_ID; refusing (no pull); rc=2"
    exit 2
fi

CID=""
cleanup() {
    if [ -n "$CID" ]; then
        timeout 30 docker rm -f -v "$CID" >/dev/null 2>&1 || true
        left="$(timeout 15 docker ps -aq --no-trunc --filter "id=$CID" 2>/dev/null | wc -l)"
        log "cleanup: container=${CID:0:12} remaining=$left"
    fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM

log "start: $(TZ=Asia/Seoul date '+%F %T KST') head=$(git -C "$ROOT" rev-parse HEAD) image=$PG_IMAGE_ID"
if ! CID="$(timeout 60 "${DOCKER_RUN[@]}")"; then
    # 생성 도중 timeout 이면 id 를 못 받았을 수 있다 — 이 실행의 고유 이름+라벨로만 회수한다.
    CID="$(timeout 15 docker ps -aq --no-trunc --filter "name=^${NAME}\$" --filter label=aads.disposable_pg=1 2>/dev/null | head -1)"
    log "create failed; rc=1"
    exit 1
fi

iso="$(timeout 15 docker inspect "$CID" --format 'network={{.HostConfig.NetworkMode}} ports={{json .HostConfig.PortBindings}} binds={{json .HostConfig.Binds}} mounts={{range .Mounts}}{{.Type}}:{{.Destination}} {{end}}tmpfs={{json .HostConfig.Tmpfs}} image={{.Image}}')"
log "isolation: $iso"
case "$iso" in
    network=none\ *) ;;
    *) log "isolation violated: network; rc=1"; exit 1 ;;
esac
if ! grep -q 'binds=null mounts=tmpfs=' <<<"$iso" || grep -q '"HostPort"' <<<"$iso"; then
    log "isolation violated: mount/port; rc=1"
    exit 1
fi

ready=0
for _ in $(seq 1 30); do
    if timeout 3 docker exec "$CID" pg_isready -h 127.0.0.1 -U postgres -d "$PG_DB" >/dev/null 2>&1; then ready=1; break; fi
    sleep 1
done
[ "$ready" = 1 ] || { log "database readiness timeout; rc=1"; exit 1; }

export AADS_TEST_POSTGRES_DSN="postgresql://postgres@127.0.0.1:5432/$PG_DB"
export AADS_TEST_POSTGRES_DISPOSABLE=1
export REVIEW_EVIDENCE_NETWORK="container:$CID"
unset REVIEW_EVIDENCE_TEST_DB_URL
log "tests: ${TESTS[*]}"
timeout 900 bash "$ROOT/scripts/run_unit_tests.sh" "${TESTS[@]}" -rs 2>&1 | tee -a "$LOG"
rc=${PIPESTATUS[0]}

if [ "$rc" = 0 ] && grep -Eq '(^|[^0-9])2 passed' "$LOG" && ! grep -q 'skipped' "$LOG"; then
    log "verdict: PASS (2 passed, 0 skipped); evidence=$LOG"
    exit 0
fi
log "verdict: FAIL (run_unit_tests rc=$rc); evidence=$LOG"
exit 1
