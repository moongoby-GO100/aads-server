#!/bin/bash
# 전용 disposable PostgreSQL 검증. 운영 DSN을 읽거나 재사용하지 않는다.
set -uo pipefail

# ===== 후보 snapshot / 복제 / 스캔 함수 (REVIEW_EVIDENCE_SOURCE_ONLY=1 이면 정의만 하고 반환 — 회귀시험이 실제 코드를 쓴다) =====
# 후보 계약:
#   staged(index) / unstaged(working tree) / untracked 를 NUL 구분으로 각각 수집한다.
#   같은 경로가 staged 이면서 unstaged/untracked 이기도 하면(index != working tree) fail-closed.
#   후보가 있으면 MODE=worktree(base=HEAD), 없으면 MODE=commit(base=REVIEW_EVIDENCE_BASE 또는 HEAD~1).
#   REVIEW_EVIDENCE_BASE 와 dirty 후보가 함께 있으면 조용히 버리지 않고 fail-closed.
ev_excluded() { [[ "$1" == .review-evidence-*.xml && "$1" != */* ]]; }

ev_select() {
    local root=$1 p
    EV_TMP="$(mktemp -d "${TMPDIR:-/tmp}/review-evidence-cand-XXXXXX")" || return 2
    HEAD_SHA="$(git -C "$root" rev-parse --verify -q 'HEAD^{commit}')" || { echo 'candidate: HEAD unresolved; rc=1'; return 1; }
    git -C "$root" diff --cached --name-only --no-renames -z >"$EV_TMP/staged.raw" || { echo 'candidate: staged list failed; rc=1'; return 1; }
    git -C "$root" diff --name-only --no-renames -z >"$EV_TMP/unstaged.raw" || { echo 'candidate: unstaged list failed; rc=1'; return 1; }
    git -C "$root" ls-files -o --exclude-standard -z >"$EV_TMP/untracked.raw" || { echo 'candidate: untracked list failed; rc=1'; return 1; }
    local -A S=() U=() T=() ALL=()
    while IFS= read -r -d '' p; do ev_excluded "$p" || { S[$p]=1; ALL[$p]=1; }; done <"$EV_TMP/staged.raw"
    while IFS= read -r -d '' p; do ev_excluded "$p" || { U[$p]=1; ALL[$p]=1; }; done <"$EV_TMP/unstaged.raw"
    while IFS= read -r -d '' p; do ev_excluded "$p" || { T[$p]=1; ALL[$p]=1; }; done <"$EV_TMP/untracked.raw"
    EV_N_STAGED=${#S[@]} EV_N_UNSTAGED=${#U[@]} EV_N_UNTRACKED=${#T[@]} EV_N_CANDIDATE=${#ALL[@]}
    for p in "${!S[@]}"; do
        if [[ -n "${U[$p]-}" || -n "${T[$p]-}" ]]; then
            echo "candidate: staged 와 working tree 내용이 다른 경로가 있다 (fail-closed, index!=worktree): $p; rc=1"
            return 1
        fi
    done
    : >"$EV_TMP/candidate.nul"
    if (( EV_N_CANDIDATE > 0 )); then
        printf '%s\0' "${!ALL[@]}" | LC_ALL=C sort -z >"$EV_TMP/candidate.nul" || return 1
    fi
    if [[ -n "${REVIEW_EVIDENCE_BASE:-}" ]]; then
        if (( EV_N_CANDIDATE > 0 )); then
            echo "candidate: REVIEW_EVIDENCE_BASE 지정 + dirty 후보 ${EV_N_CANDIDATE}개 — 조용히 버리지 않고 차단; rc=1"
            return 1
        fi
        MODE=commit
        BASE_SHA="$(git -C "$root" rev-parse --verify -q "${REVIEW_EVIDENCE_BASE}^{commit}")" || { echo 'candidate: REVIEW_EVIDENCE_BASE unresolved; rc=1'; return 1; }
    elif (( EV_N_CANDIDATE > 0 )); then
        MODE=worktree; BASE_SHA="$HEAD_SHA"
    else
        MODE=commit
        BASE_SHA="$(git -C "$root" rev-parse --verify -q 'HEAD~1^{commit}')" || { echo 'candidate: clean tree and HEAD~1 unresolved; rc=1'; return 1; }
    fi
    [[ "$MODE" == worktree || "$BASE_SHA" != "$HEAD_SHA" ]] || { echo 'candidate: base == HEAD (empty candidate); rc=1'; return 1; }
    echo "candidate: mode=$MODE head=$HEAD_SHA base=$BASE_SHA staged=$EV_N_STAGED unstaged=$EV_N_UNSTAGED untracked=$EV_N_UNTRACKED changed_files=$EV_N_CANDIDATE"
}

# 후보 복제: 새 clone 에 base 를 checkout 하고 후보를 index 에 올린다. 원본 repo/전역 설정은 건드리지 않는다.
ev_clone() {
    local root=$1 clone=$2 p dest
    REPO="$clone/repo"
    git clone -q --no-hardlinks "$root" "$REPO" \
        && git -C "$REPO" -c advice.detachedHead=false checkout -q --detach "$BASE_SHA" \
        || { echo 'clone: isolated clone failed; rc=1'; return 1; }
    git -C "$REPO" config user.name review-evidence
    git -C "$REPO" config user.email review-evidence@localhost
    git -C "$REPO" config core.hooksPath "$REPO/.git/hooks"
    if [[ "$MODE" == worktree ]]; then
        while IFS= read -r -d '' p; do
            dest="$REPO/$p"
            if [[ -e "$root/$p" || -L "$root/$p" ]]; then
                [[ -d "$root/$p" && ! -L "$root/$p" ]] && { echo "clone: 디렉터리 후보(중첩 repo?) 미지원: $p; rc=1"; return 1; }
                mkdir -p -- "$(dirname -- "$dest")" && rm -rf -- "$dest" && cp -pP -- "$root/$p" "$dest" || { echo "clone: copy failed: $p; rc=1"; return 1; }
            else
                rm -f -- "$dest"
            fi
        done <"$EV_TMP/candidate.nul"
        git --literal-pathspecs -C "$REPO" add -A --pathspec-from-file="$EV_TMP/candidate.nul" --pathspec-file-nul \
            || { echo 'clone: stage failed; rc=1'; return 1; }
    else
        git -C "$root" diff --binary --no-renames "$BASE_SHA" "$HEAD_SHA" >"$EV_TMP/commit.patch" \
            && git -C "$REPO" apply --index "$EV_TMP/commit.patch" \
            || { echo 'clone: commit diff apply failed; rc=1'; return 1; }
    fi
    if git -C "$REPO" diff --cached --quiet; then
        echo 'clone: staged diff is EMPTY; refusing to pass; rc=1'; return 1
    fi
}

# 원본 후보(source)의 경로별 mode/blob 과 clone staged raw diff 를 대조한다. 불일치면 rc=1.
ev_verify_snapshot() {
    local root=$1
    python3 -I - "$root" "$REPO" "$MODE" "$BASE_SHA" "$HEAD_SHA" "$EV_TMP/candidate.nul" <<'PY'
import hashlib, os, subprocess, sys
root, repo, mode, base, head, pathfile = sys.argv[1:7]
def git(cwd, *a, inp=None):
    return subprocess.run(['git', '--literal-pathspecs', '-C', cwd, *a], input=inp, capture_output=True, check=True).stdout
def raw(cwd, *a):
    toks = git(cwd, 'diff', *a, '--raw', '--no-renames', '-z', '--no-abbrev').split(b'\0')
    res, i = {}, 0
    while i < len(toks) - 1:
        if not toks[i].startswith(b':'):
            i += 1; continue
        om, nm, os_, ns, st = toks[i][1:].split(b' ')
        res[toks[i + 1]] = None if st.startswith(b'D') else (nm, ns)
        i += 2
    return res
if mode == 'worktree':
    src = {}
    for p in [x for x in open(pathfile, 'rb').read().split(b'\0') if x]:
        fp = os.path.join(root.encode(), p)
        if os.path.islink(fp):
            src[p] = (b'120000', git(root, 'hash-object', '--stdin', inp=os.readlink(fp)).strip())
        elif os.path.isfile(fp):
            m = b'100755' if os.stat(fp).st_mode & 0o111 else b'100644'
            src[p] = (m, git(root, 'hash-object', '--no-filters', '--', fp.decode('utf-8', 'surrogateescape')).strip())
        elif not os.path.exists(fp):
            src[p] = None
        else:
            print('snapshot: unsupported candidate type', p); sys.exit(1)
    cand = raw(repo, '--cached')
else:
    src = raw(root, base, head)
    cand = raw(repo, '--cached')
if src != cand:
    print('snapshot: source != clone staged (mismatch)')
    for k in sorted(set(src) | set(cand)):
        if src.get(k) != cand.get(k):
            print('  differs:', k, src.get(k), cand.get(k))
    sys.exit(1)
canon = repr(sorted(src.items(), key=lambda kv: kv[0])).encode()
print('snapshot_entries=%d snapshot_manifest_sha256=%s' % (len(src), hashlib.sha256(canon).hexdigest()))
PY
}

ev_staged_hash() { git -C "$1" diff --cached --binary --no-renames | sha256sum | cut -d' ' -f1; }

# gitleaks 필수 게이트: 실제 binary 존재/버전/경로 확인 후 clone 의 staged diff 를 스캔한다.
# 미설치·실행 실패·탐지·timeout·스캔 증거 없음은 모두 "검증 미완료" rc!=0.
ev_gitleaks_gate() {
    local repo=$1 name="${REVIEW_EVIDENCE_GITLEAKS:-gitleaks}" bin ver out rc
    bin="$(command -v "$name")" || { echo "gitleaks_gate: scanner '$name' not found; verification INCOMPLETE; rc=1"; return 1; }
    echo "gitleaks_path=$bin sha256=$(sha256sum "$bin" | cut -d' ' -f1)"
    ver="$(timeout 15 "$bin" version 2>&1)" || { echo "gitleaks_gate: version failed; verification INCOMPLETE; rc=1"; return 1; }
    [[ -n "$ver" ]] || { echo 'gitleaks_gate: empty version; verification INCOMPLETE; rc=1'; return 1; }
    echo "gitleaks_version=$ver"
    echo "command: cd clone && timeout 120 $bin git --staged --no-banner --redact"
    out="$(cd "$repo" && timeout 120 "$bin" git --staged --no-banner --redact 2>&1)"; rc=$?
    printf '%s\n' "$out"
    echo "gitleaks_rc=$rc"
    if [[ "$rc" != 0 ]]; then echo "gitleaks_gate: scan failed/detected/timeout (rc=$rc); verification INCOMPLETE"; return 1; fi
    if ! grep -q 'no leaks found' <<<"$out"; then echo 'gitleaks_gate: rc=0 but no scan-completion evidence; verification INCOMPLETE'; return 1; fi
    echo 'gitleaks_gate: pass'
}
if [[ "${REVIEW_EVIDENCE_SOURCE_ONLY:-}" == 1 ]]; then return 0 2>/dev/null || exit 0; fi
# ===== 함수 끝 =====
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ARTIFACT_ROOT="${AADS_PIPELINE_ARTIFACT_DIR:-/tmp/aads_pipeline_artifacts}"
mkdir -p "$ARTIFACT_ROOT" || exit 2
ARTIFACT="$(mktemp "$ARTIFACT_ROOT/review-evidence-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX.txt")" || exit 2
# 호스트 게이트는 commit 이후 실행된다. 증거는 worktree 밖에 영구 보존하고 경로를 stdout/DB 게이트 로그로 전달한다.
echo "[review-evidence] artifact=$ARTIFACT"
exec > >(python3 -u -c '
import runpy, sys
redact = runpy.run_path(sys.argv[1])["redact_text"]
for line in sys.stdin:
    sys.stdout.write(redact(line))
' "$ROOT/app/core/secret_redact.py" | tee -a "$ARTIFACT") 2>&1
printf '리뷰 증거 격리 검증 / review-evidence-isolated-verification\n'
printf 'hostname=%s\n' "$(hostname)"
git -C "$ROOT" rev-parse HEAD
git -C "$ROOT" status --short
sha256sum "$ROOT"/app/api/{code_review,pipeline_runner}.py "$ROOT/app/services/code_reviewer.py" "$ROOT"/scripts/{pipeline-runner.sh,pipeline-runner.sh.local,run_unit_tests.sh,verify_review_evidence_isolated.sh} "$ROOT"/tests/unit/test_*review*evidence*.py "$ROOT/migrations/20261130_code_review_result_evidence.sql"
# ---- 후보 snapshot 선택 (DB 단계가 작업 트리에 만드는 파일보다 먼저 고정한다) ----
ev_select "$ROOT" || exit $?
echo "candidate_files_sha256=$(tr '\0' '\n' <"$EV_TMP/candidate.nul" | sha256sum | cut -d' ' -f1)"
name="aads-review-evidence-$$-$RANDOM"
report="$(mktemp "$ROOT/.review-evidence-XXXXXX.xml")" || exit 2
cleanup() {
    timeout 30 docker rm -f "$name" >/dev/null 2>&1 || true
    rm -f "$report"
}
trap cleanup EXIT
if ! command -v docker >/dev/null || ! timeout 15 docker info >/dev/null 2>&1; then
    echo 'docker unavailable; DB verification NOT executed; rc=2'
    exit 2
fi
echo 'command: timeout 120 docker run disposable postgres:16 (network=none, no volumes); DSN configured=true'
# loopback 전용 서버: 외부 네트워크/호스트 포트/운영 볼륨 연결 없음.
if ! timeout 120 docker run -d --name "$name" --network none -e POSTGRES_HOST_AUTH_METHOD=trust -e POSTGRES_DB=review_evidence postgres:16 >/dev/null; then
    echo 'prepare failed; rc=1'; exit 1
fi
ready=0
for ((attempt=0; attempt<30; attempt++)); do
    if timeout 3 docker exec "$name" pg_isready -U postgres -d review_evidence >/dev/null 2>&1; then ready=1; break; fi
    sleep 1
done
[[ "$ready" == 1 ]] || { echo 'database readiness timeout; rc=1'; exit 1; }
export REVIEW_EVIDENCE_TEST_DB_URL='postgresql://postgres@127.0.0.1:5432/review_evidence'
export REVIEW_EVIDENCE_NETWORK="container:$name"
echo 'command: timeout 780 bash scripts/run_unit_tests.sh [four evidence test files] --junitxml=[temporary report]'
# 一回だけ通常 wrapper を呼ぶ。専用モード再帰や親の UT flock はない。
timeout 780 bash "$ROOT/scripts/run_unit_tests.sh" \
    tests/unit/test_code_reviewer_result_evidence.py \
    tests/unit/test_review_evidence_access.py \
    tests/unit/test_review_evidence_persistence.py \
    tests/unit/test_runner_review_evidence_lifecycle.py \
    --junitxml="/app/$(basename "$report")"
rc=$?
echo "pytest_wrapper_rc=$rc"
[[ "$rc" == 0 ]] || exit "$rc"
python3 - "$report" <<'PY'
import sys
import xml.etree.ElementTree as ET
root = ET.parse(sys.argv[1]).getroot()
cases = root.findall('.//testcase')
skips = root.findall('.//skipped')
failures = root.findall('.//failure') + root.findall('.//error')
print(f'collected={len(cases)} passed={len(cases)-len(skips)-len(failures)} skip={len(skips)} failed={len(failures)}')
if not cases or skips or failures:
    sys.exit(1)
PY
db_rc=$?
echo "db_verification_rc=$db_rc"
[[ "$db_rc" == 0 ]] || { echo "rc=$db_rc artifact=$ARTIFACT"; exit "$db_rc"; }


# ---- 정식 pre-commit 훅 검증 (격리 복제본) ----
# 공유 저장소의 .git/hooks, global config는 건드리지 않는다. 복제본 안에서만
# 정식 scripts/hooks/pre-commit을 그대로 복사해 후보와 동일한 staged diff로 실행한다.
# 훅 우회 플래그·환경변수 우회·빈 staged diff 통과 없음. commit은 만들지 않는다(runner 후처리 책임).
CLONE="$(mktemp -d "${TMPDIR:-/tmp}/review-evidence-hook-XXXXXX")" || exit 2
trap 'cleanup; rm -rf "$CLONE" "$EV_TMP"' EXIT
echo "hook verification: clone=$CLONE"
ev_clone "$ROOT" "$CLONE" || exit 1
cp "$ROOT/scripts/hooks/pre-commit" "$REPO/.git/hooks/pre-commit"
chmod +x "$REPO/.git/hooks/pre-commit"
cmp "$ROOT/scripts/hooks/pre-commit" "$REPO/.git/hooks/pre-commit" || { echo 'hook copy mismatch; rc=1'; exit 1; }
ev_verify_snapshot "$ROOT" || { echo 'hook verification: snapshot mismatch; rc=1'; exit 1; }
STAGED_HASH="$(ev_staged_hash "$REPO")"
echo "base_sha=$BASE_SHA head_sha=$HEAD_SHA mode=$MODE"
echo "staged_diff_sha256_before_hook=$STAGED_HASH"
if (( EV_N_UNSTAGED == 0 && EV_N_UNTRACKED == 0 )) && [[ "$MODE" == worktree ]]; then
    SRC_STAGED_HASH="$(ev_staged_hash "$ROOT")"
    echo "source_staged_diff_sha256=$SRC_STAGED_HASH"
    [[ "$SRC_STAGED_HASH" == "$STAGED_HASH" ]] || { echo 'hook verification: source staged diff != clone staged diff; rc=1'; exit 1; }
fi
echo "hook_path=$REPO/.git/hooks/pre-commit"
sha256sum "$ROOT/scripts/hooks/pre-commit" "$REPO/.git/hooks/pre-commit"
echo 'staged files:'
git -C "$REPO" diff --cached --name-status --no-renames
echo 'git status:'
git -C "$REPO" status --short
git -C "$REPO" diff --cached --stat | tail -3
echo "interpreter: python3=$(command -v python3) $(python3 --version 2>&1) bash=$BASH_VERSION git=$(git --version) docker=$(docker --version 2>&1)"
echo "db_image: $(docker image inspect -f '{{.Id}} {{json .RepoDigests}}' postgres:16 2>&1 | head -1)"
ev_gitleaks_gate "$REPO" || exit 1

# 훅의 app/*.py import 검증은 aads-server 컨테이너가 없으면 PATH 의 python3 로 폴백한다.
# 호스트 전역 pip 는 건드리지 않는다: 임시 venv 에 requirements.runtime.lock 을 설치하고
# 그 python3 가 실제로 fastapi/structlog 를 import 하는지 확인한 뒤에만 훅 PATH 앞에 둔다.
# 준비 실패는 "검증 미완료"(rc=1)이며 재시도하지 않는다. 훅 파일·git config·docker 는 위장하지 않는다.
VENV="$CLONE/venv"
echo "command: python3 -m venv $VENV && pip install -r requirements.runtime.lock (timeout 540)"
if ! python3 -m venv "$VENV" \
    || ! timeout 540 "$VENV/bin/python" -m pip install -q --no-cache-dir --disable-pip-version-check -r "$ROOT/requirements.runtime.lock"; then
    echo 'hook verification: isolated venv dependency install failed; verification INCOMPLETE; rc=1'; exit 1
fi
if ! PATH="$VENV/bin:$PATH" python3 -c 'import sys, fastapi, structlog; print("venv_interpreter=" + sys.executable); print("fastapi=" + fastapi.__file__); print("structlog=" + structlog.__file__)'; then
    echo 'hook verification: venv python3 cannot import fastapi/structlog; verification INCOMPLETE; rc=1'; exit 1
fi
echo "hook_dependency_env: host=$(hostname) venv=$VENV lock_sha256=$(sha256sum "$ROOT/requirements.runtime.lock" | cut -d' ' -f1)"
echo "hook_image_digest: aads-server container absent => import check uses venv python3 ($(docker inspect -f '{{.Config.Image}}' aads-server 2>/dev/null || echo none))"
echo 'command: timeout 900 .git/hooks/pre-commit (cwd=isolated clone, PATH=venv/bin first)'
# AAG 구조 게이트(app/api 변경 시)는 frontend.roots=../aads-dashboard/src 를 읽는다. 격리 복제본 옆에는 없으므로
# scan_aads.py 가 문서화한 입력 AADS_DASHBOARD_WORKDIR 로 실제 대시보드 소스(읽기만)를 가리킨다. 없으면 검증 미완료.
DASH="${AADS_DASHBOARD_WORKDIR:-/root/aads/aads-dashboard}"
if [[ ! -d "$DASH/src" ]]; then
    echo "hook verification: dashboard source missing ($DASH/src); verification INCOMPLETE; rc=1"; exit 1
fi
echo "dashboard_source=$DASH head=$(git -C "$DASH" rev-parse HEAD 2>/dev/null || echo unknown) dirty=$(git -C "$DASH" status --short 2>/dev/null | wc -l)"
# 훅의 docker 분기(.env 없음)와 동일한 import 전용 더미 값만 준다. 운영 .env/시크릿은 읽거나 복사하지 않는다.
( cd "$REPO" && PATH="$VENV/bin:$PATH" AADS_DASHBOARD_WORKDIR="$DASH" \
    JWT_SECRET_KEY="precommit-test-secret" AADS_ADMIN_PASSWORD="precommit-test-admin" E2B_API_KEY="precommit-test-e2b" \
    timeout 900 "$REPO/.git/hooks/pre-commit" ) 2>&1
hook_rc=${PIPESTATUS[0]}
echo "pre_commit_hook_rc=$hook_rc"
rc=$hook_rc
STAGED_AFTER="$(ev_staged_hash "$REPO")"
echo "staged_diff_sha256_after_hook=$STAGED_AFTER"
if [[ "$STAGED_AFTER" != "$STAGED_HASH" ]]; then echo 'hook mutated the index; mismatch; rc=1'; rc=1; fi
if ! git -C "$REPO" diff --quiet; then echo 'hook mutated the working tree; rc=1'; rc=1; fi
ev_verify_snapshot "$ROOT" || rc=1
echo "git status (final):"; git -C "$ROOT" status --short
echo "rc=$rc artifact=$ARTIFACT"
exit "$rc"
