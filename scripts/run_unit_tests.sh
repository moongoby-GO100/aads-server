#!/bin/bash
# 워킹트리 코드로 단위 테스트를 실행한다.
#
# 운영 런타임 이미지에는 pytest 가 없다(requirements.runtime.lock 에 미포함).
# 그래서 `docker exec aads-server python3 -m pytest` 는 "No module named pytest" 만
# 남기고 끝났고, pre-commit 은 그 출력을 실패로 읽지 못해 게이트가 조용히 통과했다.
#
# 여기서는 운영 이미지를 그대로 쓰되
#   - pytest 는 호스트 디렉터리에 따로 설치해 PYTHONPATH 로 얹고 (운영 site-packages 불변)
#   - 리포지터리를 /app 에 마운트해서 커밋하려는 코드를 검증한다
#     (컨테이너에 구워진 옛 코드가 아니라).
#
# 종료코드: 0 통과 / 1 테스트 실패 / 2 실행 불가(게이트 미작동 → 반드시 차단)

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TESTDEPS_DIR="${AADS_TESTDEPS_DIR:-/root/aads/.testdeps}"
ACTIVE_CONTAINER_FILE="${AADS_ACTIVE_CONTAINER_FILE:-/root/aads/aads-server/.active_container}"

if [[ "${1:-}" == "--review-evidence-isolated" ]]; then
    [[ $# == 1 ]] || exit 2
    bash "$REPO_ROOT/scripts/verify_review_evidence_isolated.sh"
    isolated_rc=$?
    # 현재 실행 중인 구버전 runner에서도 필수 DB 미검증을 통과시키지 않는다.
    [[ "$isolated_rc" == 2 ]] && exit 1
    exit "$isolated_rc"
fi

chromium_mode=false
chromium_cache=false
if [[ "${1:-}" == "--chromium-preflight" ]]; then
    chromium_mode=true
    shift
    if [[ "${1:-}" == "--use-browser-cache" ]]; then
        chromium_cache=true
        shift
    fi
    if [[ $# == 0 || "${AADS_TEST_NO_NODE:-}" == 1 ]]; then
        echo "[run_unit_tests] chromium: explicit pytest target and Node required" >&2
        exit 2
    fi
    for target in "$@"; do
        file="${target%%::*}"
        if [[ ! "$file" =~ ^tests/unit/test_[a-zA-Z0-9_]+\.py$ || ! -f "$REPO_ROOT/$file" ||
              "$(readlink -f "$REPO_ROOT/$file")" != "$REPO_ROOT/$file" ]]; then
            echo "[run_unit_tests] chromium: invalid pytest target" >&2
            exit 2
        fi
    done
fi

targets=("$@")
if [ ${#targets[@]} -eq 0 ]; then
    targets=("tests/unit")
fi

if ! command -v docker >/dev/null 2>&1; then
    echo "[run_unit_tests] docker 를 찾을 수 없습니다 — 단위 테스트를 실행할 수 없습니다." >&2
    exit 2
fi

if ! docker info >/dev/null 2>&1; then
    echo "[run_unit_tests] docker 데몬 접근 불가(샌드박스 안 실행 의심) — 러너 본체가 샌드박스 밖에서 이 게이트를 다시 실행한다." >&2
    exit 2
fi

# ── 동시 실행 상한 (AADS-UT-CONCURRENCY-CAP-20261104) ──
# 러너 단위테스트가 컨테이너로 3개 이상 동시에 떠 contabo116 load 가 21까지 올랐다.
# flock 슬롯 N개(기본 2, AADS_UT_MAX_PARALLEL)를 잡은 프로세스만 진행한다.
# 슬롯은 열린 fd 에 걸린 flock 이라 프로세스가 어떻게 끝나든 커널이 해제한다.
# 슬롯이 계속 차 있으면 AADS_UT_SLOT_WAIT(기본 300)초 뒤 종료코드 2(실행 불가).
# 기본값은 scripts/pre_commit_test_map.py 의 GROUP_TIMEOUT_SEC(=900)보다 작아야 한다 —
# 커밋 게이트가 먼저 타임아웃으로 죽기 전에 이 스크립트가 종료코드 2 로 사유를 남기며 끝난다.
# 대기 중에는 AADS_UT_WAIT_NOTICE(기본 30)초마다 stderr 에 진행 한 줄을 남긴다.
# ── UT_SLOT_BEGIN ──
# 양의 정수만 받는다. 10# 로 8진수 해석을 막는다("08" 산술 오류, "00" 슬롯 0개 방지).
# 0·빈 값·비숫자·7자리 초과는 기본값.
ut_positive_int() {
    local v="$1" def="$2"
    if [[ "$v" =~ ^[0-9]{1,6}$ ]] && [ $((10#$v)) -gt 0 ]; then
        printf '%s' $((10#$v))
    else
        printf '%s' "$def"
    fi
}

# 잠금 디렉터리는 호출자 소유의 진짜 디렉터리여야 한다. 심볼릭 링크이거나 남의 소유이거나
# 그룹/타인 쓰기 가능이면 거부한다(root 실행 시 링크 대상 파일이 잘리는 것을 막는다).
ut_prepare_lock_dir() {
    local dir="$1" owner mode
    if [ -L "$dir" ]; then
        echo "[run_unit_tests] 잠금 디렉터리가 심볼릭 링크입니다: $dir" >&2
        return 1
    fi
    if [ ! -e "$dir" ]; then
        (umask 077; mkdir "$dir") 2>/dev/null || [ -d "$dir" ] || return 1
    fi
    if [ -L "$dir" ] || [ ! -d "$dir" ]; then
        echo "[run_unit_tests] 잠금 디렉터리가 올바르지 않습니다: $dir" >&2
        return 1
    fi
    owner="$(stat -c %u "$dir" 2>/dev/null)"
    mode="$(stat -c %a "$dir" 2>/dev/null)"
    if [ "$owner" != "$(id -u)" ]; then
        echo "[run_unit_tests] 잠금 디렉터리 소유자가 다릅니다: $dir (uid=$owner)" >&2
        return 1
    fi
    case "$mode" in
        *[2367][0-7]|*[0-7][2367])
            echo "[run_unit_tests] 잠금 디렉터리가 그룹/타인 쓰기 가능입니다: $dir (mode=$mode)" >&2
            return 1 ;;
    esac
    return 0
}

UT_SLOT_FD=""

# 성공 0, 대기 초과·검증 실패·flock 없음 2.
ut_acquire_slot() {
    local max wait notice dir i f fd start elapsed next_notice
    max="$(ut_positive_int "${AADS_UT_MAX_PARALLEL:-}" 2)"
    wait="$(ut_positive_int "${AADS_UT_SLOT_WAIT:-}" 300)"
    notice="$(ut_positive_int "${AADS_UT_WAIT_NOTICE:-}" 30)"
    dir="${AADS_UT_LOCK_DIR:-/tmp/aads-ut-slots-$(id -u)}"
    if ! command -v flock >/dev/null 2>&1; then
        echo "[run_unit_tests] flock 를 찾을 수 없습니다 — 동시 실행 상한을 적용할 수 없습니다." >&2
        return 2
    fi
    ut_prepare_lock_dir "$dir" || return 2
    start=$SECONDS
    next_notice=$notice
    while :; do
        for ((i = 0; i < max; i++)); do
            f="$dir/slot-$i.lock"
            if [ -L "$f" ] || { [ -e "$f" ] && [ ! -f "$f" ]; }; then
                echo "[run_unit_tests] 슬롯 파일이 일반 파일이 아닙니다: $f" >&2
                return 2
            fi
            # >> 는 내용을 자르지 않는다.
            exec {fd}>>"$f" || return 2
            if flock -n "$fd"; then
                UT_SLOT_FD="$fd"
                return 0
            fi
            exec {fd}>&-
        done
        elapsed=$((SECONDS - start))
        if [ "$elapsed" -ge "$wait" ]; then
            echo "[run_unit_tests] 동시 실행 슬롯(${max}개)이 ${wait}초 동안 차 있습니다 — 실행 불가(종료코드 2)." >&2
            return 2
        fi
        if [ "$elapsed" -ge "$next_notice" ]; then
            echo "[run_unit_tests] 슬롯 대기 중 (경과 ${elapsed}초, 상한 ${max}개)" >&2
            next_notice=$((next_notice + notice))
        fi
        sleep 1
    done
}
# ── UT_SLOT_END ──

# ── 컨테이너 수명 관리 (R-BG, runner.unit_test_container_orphan) ──
# `docker run --rm` 은 포그라운드 클라이언트가 SIGKILL 로 죽어도 컨테이너를 지우지 않는다(dockerd 가 소유).
# 러너가 job 을 종결하며 프로세스 트리를 죽이면 클라이언트만 죽고 pytest 컨테이너는 남았다(실측 2026-10-16).
# 그래서 ① 이름·라벨로 식별하고 ② 클라이언트를 백그라운드로 띄워 신호가 오면 trap 이 즉시 docker rm -f 하며
# ③ 컨테이너 안에서도 timeout 을 건다. SIGKILL 로 이 스크립트 자체가 죽는 경우는 trap 이 못 돌므로
# 러너(pipeline-runner.sh _reap_job_test_containers)가 라벨로 회수한다. docker run 은 아래 한 곳뿐이다.
UT_TIMEOUT="${UNIT_TEST_TIMEOUT:-1200}"
case "$UT_TIMEOUT" in ''|*[!0-9]*|0) UT_TIMEOUT=1200 ;; esac
UT_CURRENT_NAME=""
UT_CLIENT_PID=""

ut_runner_job() {
    local job="${AADS_HEAVY_JOB_ID:-}"
    if [[ ! "$job" =~ ^runner-[0-9A-Za-z_-]+$ ]]; then
        job=""
        [[ "$REPO_ROOT" =~ ^/tmp/aads-wt-(runner-[0-9A-Za-z_-]+)$ ]] && job="${BASH_REMATCH[1]}"
    fi
    printf '%s' "$job"
}

ut_cleanup() {
    local name="$UT_CURRENT_NAME" pid="$UT_CLIENT_PID"
    UT_CURRENT_NAME=""
    UT_CLIENT_PID=""
    [ -n "$name" ] && docker rm -f "$name" >/dev/null 2>&1
    [ -n "$pid" ] && kill "$pid" >/dev/null 2>&1
    return 0
}

trap 'ut_cleanup' EXIT
trap 'ut_cleanup; exit 143' TERM
trap 'ut_cleanup; exit 130' INT
trap 'ut_cleanup; exit 129' HUP

ut_docker_run() {
    local name="aads-ut-$$-${RANDOM}${RANDOM}" job rc job_label=()
    job="$(ut_runner_job)"
    [ -n "$job" ] && job_label=(--label "aads.runner_job=$job")
    UT_CURRENT_NAME="$name"
    docker run --rm --init --name "$name" --label aads.unit_test=1 --label "aads.worktree=$REPO_ROOT" ${job_label[@]+"${job_label[@]}"} "$@" &
    UT_CLIENT_PID=$!
    wait "$UT_CLIENT_PID"
    rc=$?
    UT_CLIENT_PID=""
    # 클라이언트가 신호로 끝났으면(rc>=128) 컨테이너는 살아 있을 수 있다 — --rm 은 클라이언트 몫이 아니라 dockerd 몫이다.
    [ $rc -ge 128 ] && docker rm -f "$name" >/dev/null 2>&1
    UT_CURRENT_NAME=""
    return $rc
}

# 운영 컨테이너는 블루그린이라 실제 이름이 aads-server-blue / aads-server-green 이다.
# 컷오버 창에는 별칭 aads-server 가 잠깐 사라질 수 있으므로 폴백 사슬로 찾는다:
#   $AADS_TEST_IMAGE_SOURCE → aads-server → .active_container 값 →
#   docker ps 로 찾은 healthy 한 aads-server-* 컨테이너 →
#   health 필터 없는 aads-server-* 컨테이너(교체 중이라 아직 starting 이어도
#   이미지 자체는 멀쩡하다) → 컨테이너가 하나도 없을 때 이미지 태그 직접 조회.
#
# 마지막 후보만 "image:" 접두를 달아 종류를 구분한다 — 컨테이너 후보는 이름 그대로
# docker inspect 로, image: 후보는 접두를 뗀 값을 이미지 참조로 바로 쓴다.
resolve_test_image_candidates() {
    local candidates=()

    if [ -n "${AADS_TEST_IMAGE_SOURCE:-}" ]; then
        candidates+=("$AADS_TEST_IMAGE_SOURCE")
    fi
    candidates+=("aads-server")

    if [ -f "$ACTIVE_CONTAINER_FILE" ]; then
        local active
        active="$(tr -d '[:space:]' < "$ACTIVE_CONTAINER_FILE" 2>/dev/null)"
        [ -n "$active" ] && candidates+=("$active")
    fi

    local bg_name
    while IFS= read -r bg_name; do
        [ -n "$bg_name" ] && candidates+=("$bg_name")
    done < <(docker ps --filter "name=aads-server-" --filter "health=healthy" --format '{{.Names}}' 2>/dev/null)

    # health 필터 없는 판 — 컷오버 중 새 컨테이너가 아직 starting 이어도 이미지는 쓸 수 있다.
    local bg_name_any
    while IFS= read -r bg_name_any; do
        [ -n "$bg_name_any" ] && candidates+=("$bg_name_any")
    done < <(docker ps --filter "name=aads-server-" --format '{{.Names}}' 2>/dev/null)

    # 컨테이너가 하나도 없을 때의 마지막 폴백 — 이미지 태그를 직접 조회한다.
    local latest_image
    latest_image="$({
        docker images --format $'{{.CreatedAt}}\t{{.Repository}}:{{.Tag}}' --filter "reference=aads-server:*" 2>/dev/null
        docker images --format $'{{.CreatedAt}}\t{{.Repository}}:{{.Tag}}' --filter "reference=*/aads-server:*" 2>/dev/null
    } | sort -r | head -1 | awk -F '\t' '{print $NF}')"
    [ -n "$latest_image" ] && candidates+=("image:$latest_image")

    # 중복 제거(순서 보존) — 같은 후보를 두 번 조회하지 않는다.
    local seen=":" out=() c
    for c in "${candidates[@]}"; do
        case "$seen" in
            *":$c:"*) continue ;;
        esac
        seen="${seen}${c}:"
        out+=("$c")
    done
    printf '%s\n' "${out[@]}"
}

ut_acquire_slot || exit 2

mapfile -t RUNTIME_CANDIDATES < <(resolve_test_image_candidates)
if [ ${#RUNTIME_CANDIDATES[@]} -eq 0 ]; then
    echo "[run_unit_tests] 기준 컨테이너 후보가 없습니다 — 단위 테스트를 실행할 수 없습니다." >&2
    exit 2
fi

# 컷오버 창이 대체로 30초 안쪽이라 5초 간격 3회(15초)로는 창을 못 넘길 때가 있었다.
# 6회(30초)로 늘려 창을 넘기도록 한다.
RETRY_ATTEMPTS=6
RETRY_INTERVAL_SECONDS=5

IMAGE=""
for attempt in $(seq 1 "$RETRY_ATTEMPTS"); do
    for candidate in "${RUNTIME_CANDIDATES[@]}"; do
        case "$candidate" in
            image:*)
                IMAGE="${candidate#image:}"
                ;;
            *)
                IMAGE="$(docker inspect -f '{{.Config.Image}}' "$candidate" 2>/dev/null)"
                ;;
        esac
        [ -n "$IMAGE" ] && break 2
    done
    [ "$attempt" -lt "$RETRY_ATTEMPTS" ] && sleep "$RETRY_INTERVAL_SECONDS"
done

if [ -z "$IMAGE" ]; then
    {
        echo "[run_unit_tests] 기준 이미지를 찾지 못했습니다 (${RETRY_INTERVAL_SECONDS}초 간격 ${RETRY_ATTEMPTS}회 재시도) — 시도한 후보와 실패 사유:"
        for candidate in "${RUNTIME_CANDIDATES[@]}"; do
            case "$candidate" in
                image:*)
                    ref="${candidate#image:}"
                    echo "  - image:$ref -> image not found"
                    ;;
                *)
                    if docker inspect "$candidate" >/dev/null 2>&1; then
                        echo "  - container:$candidate -> 컨테이너는 있으나 이미지 조회 실패"
                    else
                        echo "  - container:$candidate -> no such container"
                    fi
                    ;;
            esac
        done
        echo "[run_unit_tests] docker ps --filter name=aads-server 요약:"
        docker ps --filter "name=aads-server" --format '  {{.Names}}  {{.Status}}' 2>/dev/null
    } >&2
    exit 2
fi

echo "[run_unit_tests] 선택된 이미지: $IMAGE"

# 브라우저 모드는 이미지의 Playwright에 동봉된 Node만 사용한다.
# 호스트 경로를 인자로 받지 않고, 기존 전용 캐시는 명시적으로 요청한 경우만 연결한다.
ut_trusted_directory() {
    local dir="$1" mode
    [[ -d "$dir" && "$(readlink -f "$dir")" == "$dir" ]] || return 1
    [[ "$(stat -c %u "$dir")" == 0 ]] || return 1
    mode="$(stat -c %a "$dir")" || return 1
    (( (8#$mode & 022) == 0 ))
}

ut_prepare_chromium() {
    local cache=/root/.cache/ms-playwright
    if [[ "$REPO_ROOT" == *,* || "$TESTDEPS_DIR" != /root/aads/.testdeps ||
          -e "$REPO_ROOT/.env" || -e "$REPO_ROOT/.ssh" ||
          -e "$REPO_ROOT/.env.local" || -e "$REPO_ROOT/.env.production" ]]; then
        echo "[run_unit_tests] chromium: unsafe worktree or testdeps path" >&2
        return 2
    fi
    test_args=(--pull=never --user 65534:65534 --network none --read-only
        --tmpfs /tmp:rw,nosuid,nodev,mode=1777
        --mount "type=bind,src=$REPO_ROOT,dst=/app,readonly"
        -w /app -e PYTHONDONTWRITEBYTECODE=1 -e JWT_SECRET_KEY=unit-test-secret-not-for-production)
    if [[ -e "$TESTDEPS_DIR" || -L "$TESTDEPS_DIR" ]]; then
        if ! ut_trusted_directory "$TESTDEPS_DIR"; then
            echo "[run_unit_tests] chromium: untrusted testdeps directory" >&2
            return 2
        fi
        test_args+=(--mount "type=bind,src=$TESTDEPS_DIR,dst=/testdeps,readonly" -e PYTHONPATH=/testdeps)
    fi
    if "$chromium_cache"; then
        if ! ut_trusted_directory "$cache"; then
            echo "[run_unit_tests] chromium: missing or untrusted browser cache" >&2
            return 2
        fi
        test_args+=(--mount "type=bind,src=$cache,dst=/ms-playwright,readonly"
            -e PLAYWRIGHT_BROWSERS_PATH=/ms-playwright)
    fi

    # 선검증과 pytest가 같은 프로세스 환경을 공유한다. tmpfs는 컨테이너와 함께 회수된다.
    local entry
    read -r -d '' entry <<'CHROMIUM_ENTRY' || :
set -u
fail() { echo "[run_unit_tests] chromium: $1" >&2; exit 1; }
[[ "$(id -u)" == 65534 && "$(id -g)" == 65534 ]] || fail "permission: unexpected uid/gid"
HOME=$(mktemp -d /tmp/aads-chromium.XXXXXXXX) || fail "permission: temporary HOME"
export HOME
cd "$HOME" || fail "permission: temporary HOME"
unset NODE_OPTIONS NODE_PATH PLAYWRIGHT_NODEJS_PATH
driver=$(python3 -I -c 'import importlib.util, pathlib
spec = importlib.util.find_spec("playwright")
if not spec or not spec.origin:
    raise SystemExit("missing Playwright")
print(pathlib.Path(spec.origin).parent / "driver")') || fail "Playwright unavailable"
export PATH="$driver:$PATH" PLAYWRIGHT_MODULE="$driver/package" PLAYWRIGHT_NODEJS_PATH="$driver/node"
[[ -f "$driver/node" ]] || fail "missing Node"
[[ -x "$driver/node" ]] || fail "permission: Node"
node --version || fail "Node unavailable"

# Playwright의 기본값이나 시험 코드가 샌드박스를 끄거나 다른 Chromium을 고르면
# 브라우저 프로세스를 시작하기 전에 거부한다. 시험의 launch 옵션은 변경하지 않는다.
cat > "$HOME/guard.cjs" <<'CHROMIUM_GUARD'
const cp = require("node:child_process");
const spawn = cp.spawn;
cp.spawn = function (file, args, ...rest) {
    if (Array.isArray(args) && args.some(arg => arg.startsWith("--remote-debugging-"))) {
        if (file !== process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE ||
            args.some(arg => /^--(no-sandbox|disable-.*sandbox)(=|$)/.test(arg))) {
            throw new Error("chromium: browser mismatch or sandbox disabled");
        }
    }
    return spawn.call(this, file, args, ...rest);
};
CHROMIUM_GUARD
export NODE_OPTIONS="--require=$HOME/guard.cjs"

node <<'CHROMIUM_PROBE'
const fs = require("node:fs");
const path = require("node:path");
const pkg = process.env.PLAYWRIGHT_MODULE;
let stage = "Playwright";
async function probe() {
    const {version} = require(path.join(pkg, "package.json"));
    const {browsers} = require(path.join(pkg, "browsers.json"));
    const shell = browsers.find(b => b.name === "chromium-headless-shell");
    if (version !== "1.62.0" || shell?.revision !== "1234" || !shell.browserVersion)
        throw new Error("Playwright or Chromium revision mismatch");

    stage = "browser path";
    const roots = ["/ms-playwright", path.join(pkg, ".local-browsers"), "/root/.cache/ms-playwright"];
    const configured = process.env.PLAYWRIGHT_BROWSERS_PATH;
    if (configured && !roots.includes(configured)) throw new Error("untrusted browser path");
    const root = configured || roots.find(dir => fs.statSync(dir, {throwIfNoEntry: false}));
    if (!root) throw new Error("missing browser installation");
    const dir = path.join(root, "chromium_headless_shell-" + shell.revision);
    const installed = fs.readdirSync(root);
    if (!installed.includes(path.basename(dir))) {
        if (installed.some(name => name.startsWith("chromium_headless_shell-")))
            throw new Error("Chromium revision mismatch");
        throw new Error("missing headless shell");
    }
    const executable = path.join(dir, "chrome-headless-shell-linux64", "chrome-headless-shell");
    const binary = fs.statSync(executable);
    if (fs.realpathSync(executable) !== executable || !binary.isFile() ||
        (root === "/ms-playwright" && binary.uid !== 0) || (binary.mode & 0o022))
        throw new Error("untrusted browser executable");
    fs.accessSync(executable, fs.constants.X_OK);
    process.env.PLAYWRIGHT_BROWSERS_PATH = root;
    process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE = executable;
    const {chromium} = require(pkg);
    stage = "launch";
    const browser = await chromium.launch({
        headless: true, chromiumSandbox: true, executablePath: executable, timeout: 30000,
    });
    try {
        stage = "browser version";
        if (browser.version() !== shell.browserVersion) throw new Error("Chromium version mismatch");
        stage = "DOM";
        const page = await browser.newPage();
        await page.setContent('<main id="probe">aads-local</main>');
        if (await page.locator("#probe").textContent() !== "aads-local") throw new Error("DOM mismatch");
    } finally {
        try {
            await browser.close();
        } catch (error) {
            stage = "close";
            throw error;
        }
    }
    fs.writeFileSync(path.join(process.env.HOME, "browser-path"), executable);
    console.log("[run_unit_tests] chromium: sandbox DOM and close OK");
}
probe().catch(error => {
    const message = String(error.message);
    if (/timeout|timed out/i.test(message)) stage = "timeout";
    else if (/no usable sandbox|sandboxing failed|sandbox_host|failed to move to new namespace/i.test(message)) stage = "sandbox";
    else if (/EACCES|EPERM|permission denied|operation not permitted/i.test(message)) stage = "permission";
    else if (/ENOENT|cannot find module|does not exist|missing (browser|headless)/i.test(message)) stage = "missing";
    console.error("[run_unit_tests] chromium: " + stage + ": " + message.slice(0, 1500));
    process.exitCode = 1;
});
CHROMIUM_PROBE
PLAYWRIGHT_CHROMIUM_EXECUTABLE=$(cat "$HOME/browser-path") || fail "browser path missing"
export PLAYWRIGHT_CHROMIUM_EXECUTABLE
export PLAYWRIGHT_BROWSERS_PATH="${PLAYWRIGHT_CHROMIUM_EXECUTABLE%/chromium_headless_shell-*}"
cd /app || fail "permission: worktree"
# pytest의 정상 종료(0)에도 skip/xfail이 섞일 수 있다. 수집 단계의 skip도 차단한다.
exec python3 -c '
import sys
import pytest

class RequireExecution:
    skipped = False

    def pytest_collectreport(self, report):
        self.skipped |= report.skipped

    def pytest_runtest_logreport(self, report):
        self.skipped |= report.skipped

gate = RequireExecution()
rc = pytest.main(sys.argv[1:], plugins=[gate])
if gate.skipped:
    print("[run_unit_tests] chromium: skipped tests", file=sys.stderr)
    sys.exit(1)
sys.exit(rc)
' "$@" -q --tb=line -p no:cacheprovider
CHROMIUM_ENTRY
    test_args+=("$IMAGE" timeout -k 10 "$UT_TIMEOUT" bash -ec "$entry" chromium "${targets[@]}")
}

ut_run_tests() {
    ut_docker_run "$@"
    rc=$?

    if ! "$chromium_mode"; then
        echo "[run_unit_tests] node: $UT_NODE_STATUS"
    fi

    # 124(timeout 의 TERM) / 137(-k 후 KILL 또는 클라이언트 SIGKILL) = 시간 상한 초과 또는 강제 종료.
    # 검증이 끝나지 않았으므로 테스트 실패(1)로 본다.
    if [ $rc -eq 124 ] || [ $rc -eq 137 ]; then
        echo "[run_unit_tests] 단위 테스트가 끝나지 못했습니다 (rc=$rc: ${UT_TIMEOUT}초 상한 초과 또는 강제 종료; UNIT_TEST_TIMEOUT 로 조정)." >&2
        exit 1
    fi

    # pytest 5 = 수집된 테스트 없음. 게이트 입장에서는 검증이 안 된 것이므로 실행 불가로 본다.
    if [ $rc -eq 5 ]; then
        echo "[run_unit_tests] 수집된 테스트가 없습니다 — 게이트가 아무것도 검증하지 못했습니다." >&2
        exit 2
    fi
}

if [[ "${chromium_mode:-false}" == true ]]; then
    ut_prepare_chromium || exit 2
    ut_run_tests "${test_args[@]}"
    exit $rc
fi

ut_run_testdeps() {
    ut_docker_run -v "$TESTDEPS_DIR":/testdeps "$IMAGE" "$@"
}

mkdir -p "$TESTDEPS_DIR"
if ! ut_run_testdeps \
        timeout 60 python3 -c 'import sys; sys.path.insert(0, "/testdeps"); import pytest' >/dev/null 2>&1; then
    echo "[run_unit_tests] pytest 준비 중 (런타임 이미지 미포함 — 별도 경로에 설치)..."
    if ! ut_run_testdeps \
            timeout 600 pip install --no-cache-dir --target /testdeps \
            pytest==9.1.1 pytest-asyncio==1.4.0 >/dev/null 2>&1; then
        echo "[run_unit_tests] pytest 설치 실패 — 단위 테스트를 실행할 수 없습니다." >&2
        exit 2
    fi
fi

# ── node 마운트 (AADS-UT-NODE-MOUNT-20261105) ──
# 운영 이미지에는 node 가 없어 화면 JS 를 node 로 실행하는 테스트가 전부 skip 됐다
# (runner-8e4e8a62: 7 passed·8 skipped). 이미지를 건드리지 않고 호스트 node 를 읽기 전용으로 연결한다.
# 우선순위: AADS_TEST_NO_NODE=1(마운트 안 함) → AADS_TEST_NODE_BIN → 호스트 PATH 의 node.
# 마운트 전에 같은 이미지로 `node --version` 을 시험 실행하고, 실패하면 마운트하지 않고 경고를 남긴다.
# 결과: UT_NODE_MOUNT(docker 인자 배열), UT_NODE_STATUS(요약 줄에 쓸 문구). 항상 0 을 돌려준다 —
# node 가 없어도 종료코드 의미(0/1/2)는 바뀌지 않는다.
# ── UT_NODE_BEGIN ──
UT_NODE_MOUNT=()
UT_NODE_STATUS=""

ut_node_unavailable() {
    UT_NODE_MOUNT=()
    UT_NODE_STATUS="not mounted($1)"
    printf '\033[33m[run_unit_tests] node 마운트 불가 — node 테스트는 skip 됩니다(%s)\033[0m\n' "$1" >&2
    return 0
}

ut_prepare_node_mount() {
    local image="$1" bin real out rc line
    UT_NODE_MOUNT=()
    UT_NODE_STATUS=""

    if [ "${AADS_TEST_NO_NODE:-}" = "1" ]; then
        ut_node_unavailable "AADS_TEST_NO_NODE=1"
        return 0
    fi

    bin="${AADS_TEST_NODE_BIN:-}"
    if [ -z "$bin" ]; then
        bin="$(command -v node 2>/dev/null)"
        if [ -z "$bin" ]; then
            ut_node_unavailable "호스트에 node 없음"
            return 0
        fi
    fi
    real="$(readlink -f "$bin" 2>/dev/null)"
    if [ -z "$real" ] || [ ! -f "$real" ] || [ ! -x "$real" ]; then
        ut_node_unavailable "실행 가능한 node 파일이 아님: $bin"
        return 0
    fi

    out="$(mktemp 2>/dev/null)" || { ut_node_unavailable "임시 파일 생성 실패"; return 0; }
    ut_docker_run -v "$real":/usr/local/bin/node:ro "$image" \
        timeout 30 /usr/local/bin/node --version >"$out" 2>&1
    rc=$?
    line="$(head -n 1 "$out" 2>/dev/null | tr -d '\r')"
    rm -f "$out"
    if [ $rc -ne 0 ] || [[ ! "$line" =~ ^v[0-9]+\.[0-9]+ ]]; then
        ut_node_unavailable "시험 실행 실패 rc=$rc ${line:0:120}"
        return 0
    fi

    UT_NODE_MOUNT=(-v "$real":/usr/local/bin/node:ro)
    UT_NODE_STATUS="mounted $line"
    return 0
}
# ── UT_NODE_END ──

ut_prepare_node_mount "$IMAGE"

# 대시보드 정적 테스트는 리포지터리 밖의 ../aads-dashboard 를 읽는다.
# 마운트하지 않으면 경로가 없어 조용히 aads-server 안의 낡은 사본으로 폴백하고,
# 운영에 배포된 적 없는 코드를 검증하게 된다 — 게이트가 거짓말하는 또 하나의 경로다.
DASHBOARD_ROOT="${AADS_DASHBOARD_ROOT:-$(cd "$REPO_ROOT/../aads-dashboard" 2>/dev/null && pwd)}"
dashboard_mount=()
if [ -n "$DASHBOARD_ROOT" ] && [ -d "$DASHBOARD_ROOT" ]; then
    # 컨테이너 작업 디렉터리가 /app 이므로 ../aads-dashboard 는 /aads-dashboard 다.
    dashboard_mount=(-v "$DASHBOARD_ROOT":/aads-dashboard:ro)
else
    echo "[run_unit_tests] 대시보드 소스를 찾지 못했습니다 — 대시보드 정적 테스트는 낡은 사본을 검증하게 됩니다." >&2
fi

# Worktree .git files point to host paths. Expose only the Git metadata needed
# by tests, read-only, and only when each path is a canonical absolute directory.
unit_test_git_mount_args() {
    local common_dir git_dir candidate canonical
    common_dir="$(git -C "$REPO_ROOT" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" || return 0
    [[ "$common_dir" != "$REPO_ROOT/.git" ]] || return 0
    if [[ "$common_dir" != /* || "$common_dir" == *"/../"* || "$common_dir" == */.. || ! -d "$common_dir" ]]; then
        echo "[run_unit_tests] worktree git common dir 경로가 안전하지 않아 메타데이터 마운트를 건너뜁니다." >&2
        return 0
    fi
    canonical="$(readlink -f -- "$common_dir" 2>/dev/null)"
    if [[ "$canonical" != "$common_dir" ]]; then
        echo "[run_unit_tests] worktree git common dir 경로가 안전하지 않아 메타데이터 마운트를 건너뜁니다." >&2
        return 0
    fi
    printf '%s\n%s\n' -v "$common_dir:$common_dir:ro"

    git_dir="$(git -C "$REPO_ROOT" rev-parse --path-format=absolute --absolute-git-dir 2>/dev/null)" || return 0
    if [[ "$git_dir" == "$common_dir" || "$git_dir" == "$common_dir"/* ]]; then
        return 0
    fi
    if [[ "$git_dir" != /* || "$git_dir" == *"/../"* || "$git_dir" == */.. || ! -d "$git_dir" ]]; then
        echo "[run_unit_tests] worktree git dir 경로가 안전하지 않아 추가 마운트를 건너뜁니다." >&2
        return 0
    fi
    candidate="$(readlink -f -- "$git_dir" 2>/dev/null)"
    if [[ "$candidate" != "$git_dir" ]]; then
        echo "[run_unit_tests] worktree git dir 경로가 안전하지 않아 추가 마운트를 건너뜁니다." >&2
        return 0
    fi
    printf '%s\n%s\n' -v "$git_dir:$git_dir:ro"
}

git_metadata_mount=()
while IFS= read -r -d '' item; do git_metadata_mount+=("$item"); done < <(
    unit_test_git_mount_args | while IFS= read -r item; do printf '%s\0' "$item"; done
)

# 원격 파일 도구 테스트는 host.docker.internal 로 SSH 를 건다.
# 운영 컨테이너가 가진 것과 같은 조건을 임시 컨테이너에도 준다.
test_network_args=(--add-host host.docker.internal:host-gateway)
if [[ -n "${REVIEW_EVIDENCE_NETWORK:-}" ]]; then
    # --network container:... 와 --add-host 는 Docker에서 동시 사용 불가.
    test_network_args=(--network "$REVIEW_EVIDENCE_NETWORK")
fi
# 호스트의 실제 gitleaks(정적 바이너리)를 읽기 전용으로 얹는다. 없으면 얹지 않으며,
# 필요한 시험(test_review_evidence_isolated_candidate)이 skip 이 아니라 실패로 알린다.
gitleaks_mount=()
host_gitleaks="$(readlink -f "$(command -v gitleaks 2>/dev/null)" 2>/dev/null || true)"
if [ -n "$host_gitleaks" ] && [ -f "$host_gitleaks" ] && [ -x "$host_gitleaks" ]; then
    gitleaks_mount=(-v "$host_gitleaks":/usr/local/bin/gitleaks:ro)
fi
ut_run_tests \
    "${test_network_args[@]}" \
    ${gitleaks_mount[@]+"${gitleaks_mount[@]}"} \
    -e REVIEW_EVIDENCE_TEST_DB_URL \
    -v /root/.ssh:/root/.ssh:ro \
    -v "$REPO_ROOT":/app \
    ${git_metadata_mount[@]+"${git_metadata_mount[@]}"} \
    "${dashboard_mount[@]}" \
    ${UT_NODE_MOUNT[@]+"${UT_NODE_MOUNT[@]}"} \
    -v "$TESTDEPS_DIR":/testdeps \
    -w /app \
    -e PYTHONPATH=/testdeps \
    -e GIT_CONFIG_COUNT=1 \
    -e GIT_CONFIG_KEY_0=safe.directory \
    -e GIT_CONFIG_VALUE_0=/app \
    -e PYTHONDONTWRITEBYTECODE=1 \
    -e JWT_SECRET_KEY="${JWT_SECRET_KEY:-unit-test-secret-not-for-production}" \
    -e OBYS_COLLECTION_TEST_DB_URL="${OBYS_COLLECTION_TEST_DB_URL:-}" \
    -e GOAL_GRANT_TEST_ADMIN_URL="${GOAL_GRANT_TEST_ADMIN_URL:-}" \
    "$IMAGE" timeout -k 10 "$UT_TIMEOUT" python3 -m pytest "${targets[@]}" -q --tb=line -p no:cacheprovider
exit $rc
