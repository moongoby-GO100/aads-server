#!/bin/bash
# AADS-DEPENDENCY-EVIDENCE-PINNED-BASE-20261201 — 재현·증거 수집 어댑터 (고정 기준 음성대조).
# 사용: bash tests/fixtures/deploy_only_guard/run_dependency_cleanup_evidence.sh [출력디렉터리]
#
# 음성대조 기준은 HEAD 가 아니라 **고정된 독립 커밋(EVIDENCE_BASELINE_SHA, FULL SHA)** 이다.
# 후보 커밋 후 HEAD 는 후보 자신이므로 `git show HEAD:` 는 후보를 시험할 뿐이고, HEAD~1 도 임의
# 커밋에서는 재현되지 않는다. 기준은 수정 전 결함(cleanup_blocked_dependencies 의 blocked_existing/
# blocked_missing 에 DEPLOY_ONLY 제외 2곳)이 존재하는 커밋이며, 어댑터가 그 결함 존재를 직접 확인한다.
#
# 최종 종료코드: 아래 어느 하나라도 해당하면 nonzero (성공으로 위장 금지).
#   후보 시험 rc!=0 / DB skip!=0 / 기준 객체 누락 / 기준에 결함 없음 / psql·pytest·DB 접속 불가 /
#   음성대조가 assertion 실패가 아닌 오류(collection·접속)로 끝남 / 음성대조가 예상 밖 성공
# 운영 테이블에 쓰지 않는다(시험은 세션 TEMP 테이블 + ROLLBACK). PGPASSWORD 는 기록하지 않는다.
# 시험 주입용 환경변수: EVIDENCE_BASELINE_SHA, EVIDENCE_PYT(pytest 명령), EVIDENCE_PSQL(psql 명령),
#   EVIDENCE_TESTS(후보 시험 파일 목록), EVIDENCE_NEG_TEST(음성대조 시험 파일)
set -u
cd "$(git rev-parse --show-toplevel)" || exit 3
BASELINE_SHA="${EVIDENCE_BASELINE_SHA:-d668c4a42fe7f15c3e08cb3f078658fb7f1f47ed}"
OUT="${1:-tests/fixtures/deploy_only_guard/evidence_dependency_cleanup}"
PSQL="${EVIDENCE_PSQL:-psql}"
PYT="${EVIDENCE_PYT:-env AADS_REQUIRE_DB_TESTS=1 PYTHONPATH=/root/aads/.testdeps python3 -m pytest -p no:cacheprovider -q -rs}"
TESTS="${EVIDENCE_TESTS:-tests/unit/test_pipeline_runner_deploy_dependency_cleanup.py tests/unit/test_pipeline_runner_autodep_release.py}"
NEG_TEST="${EVIDENCE_NEG_TEST:-tests/unit/test_pipeline_runner_deploy_dependency_cleanup.py}"
# 고정 기준에서 반드시 assertion 으로 실패해야 하는 명시 DEPLOY_ONLY 전이 시험
NEG_MUST_FAIL="test_deploy_only_failed_parents_are_cancelled_rejected_variants_included"
mkdir -p "$OUT"
FAIL=()

run() { # run <이름> <명령...> — 명령 전문·stdout·stderr·rc 를 파일로 남긴다
    local n="$1"; shift
    { echo "\$ $*"; } > "$OUT/$n.cmd"
    "$@" > "$OUT/$n.stdout" 2> "$OUT/$n.stderr"; echo "$?" > "$OUT/$n.rc"
}
rc_of() { cat "$OUT/$1.rc"; }
fail() { FAIL+=("$1"); echo "ADAPTER_FAIL: $1" >&2; }

{ echo "HEAD=$(git rev-parse HEAD)"; echo "pinned_baseline_sha=$BASELINE_SHA"; echo "--- git status --short"; git status --short
  echo "--- sha256"; sha256sum scripts/pipeline-runner.sh scripts/pipeline-runner.sh.local tests/check_deploy_only_guard.sh \
      tests/unit/test_pipeline_runner_autodep_release.py tests/unit/test_pipeline_runner_deploy_dependency_cleanup.py \
      tests/fixtures/deploy_only_guard/run_dependency_cleanup_evidence.sh
  echo "--- changed paths vs HEAD"; git diff --name-only HEAD; git ls-files --others --exclude-standard
} > "$OUT/meta.txt"

# ── 도구 사전 점검: 부재는 즉시 실패 ──
run tool_psql  bash -c "command -v ${PSQL%% *}"
[[ "$(rc_of tool_psql)" == 0 ]] || fail "psql 도구 부재"
run tool_pytest bash -c "${PYT%%python3*}python3 -m pytest --version"
[[ "$(rc_of tool_pytest)" == 0 ]] || fail "pytest 도구 부재"
run tool_db $PSQL -X -v ON_ERROR_STOP=1 -t -A -c "SELECT 1 FROM public.pipeline_jobs LIMIT 1"
[[ "$(rc_of tool_db)" == 0 ]] || fail "DB 접속 불가"

# ── 기준 객체 검증: FULL SHA(40 hex) 존재 + 결함 존재 ──
BASE_OK=0
if [[ ! "$BASELINE_SHA" =~ ^[0-9a-f]{40}$ ]]; then
    fail "기준 SHA 가 FULL SHA 아님: $BASELINE_SHA"
elif ! git cat-file -e "${BASELINE_SHA}^{commit}" 2>"$OUT/baseline_object.stderr"; then
    fail "기준 객체 누락: $BASELINE_SHA"
else
    NEG="$(mktemp -d)"
    trap 'rm -rf "$NEG"' EXIT
    git show "$BASELINE_SHA:scripts/pipeline-runner.sh" > "$NEG/pipeline-runner.sh" 2>>"$OUT/baseline_object.stderr" || fail "기준 pipeline-runner.sh 추출 실패"
    git show "$BASELINE_SHA:scripts/pipeline-runner.sh.local" > "$NEG/pipeline-runner.sh.local" 2>>"$OUT/baseline_object.stderr" || fail "기준 pipeline-runner.sh.local 추출 실패"
    for f in pipeline-runner.sh pipeline-runner.sh.local; do
        n=$(sed -n '/^cleanup_blocked_dependencies() {/,/^}$/p' "$NEG/$f" | grep -c 'NOT (${DEPLOY_ONLY_HEADER_SQL})')
        echo "baseline $f DEPLOY_ONLY 제외 개수=$n" >> "$OUT/baseline_defect.txt"
        [[ "$n" == 2 ]] || fail "기준 $f 에 수정 전 결함(제외 2곳) 없음: $n"
    done
    [[ ${#FAIL[@]} -eq 0 ]] && BASE_OK=1
fi

run bash_n_sh    bash -n scripts/pipeline-runner.sh
run bash_n_local bash -n scripts/pipeline-runner.sh.local
run cmp_sh_local cmp scripts/pipeline-runner.sh scripts/pipeline-runner.sh.local
run guard_check  bash tests/check_deploy_only_guard.sh
for n in bash_n_sh bash_n_local cmp_sh_local guard_check; do [[ "$(rc_of $n)" == 0 ]] || fail "$n rc=$(rc_of $n)"; done

# ── 후보(작업트리 = 커밋 후 HEAD 와 동일 파일) 시험: rc=0, skip=0 강제 ──
run pytest_candidate $PYT --junitxml="$OUT/pytest_candidate.junit.xml" $TESTS
[[ "$(rc_of pytest_candidate)" == 0 ]] || fail "후보 시험 rc=$(rc_of pytest_candidate)"
if [[ -f "$OUT/pytest_candidate.junit.xml" ]]; then
    python3 -I - "$OUT/pytest_candidate.junit.xml" > "$OUT/pytest_candidate.summary" 2>&1 <<'PY' || fail "후보 junit skip/error/collection 이상"
import sys, xml.etree.ElementTree as ET
r = ET.parse(sys.argv[1]).getroot()
s = r if r.tag == "testsuite" else r.find("testsuite")
t, f, e, k = (int(s.get(x, 0)) for x in ("tests", "failures", "errors", "skipped"))
print(f"tests={t} failures={f} errors={e} skipped={k}")
sys.exit(0 if (t > 0 and f == 0 and e == 0 and k == 0) else 1)
PY
else
    fail "후보 junit 미생성"
fi

# ── 고정 기준 음성대조: rc!=0 만으로 성공 처리하지 않는다 ──
if [[ $BASE_OK == 1 ]]; then
    run pytest_baseline_negative env AADS_RUNNER_SCRIPT_ROOT="$NEG" $PYT --junitxml="$OUT/pytest_baseline_negative.junit.xml" "$NEG_TEST"
    nrc=$(rc_of pytest_baseline_negative)
    if [[ "$nrc" == 0 ]]; then
        fail "음성대조 예상 밖 성공(기준에서 시험이 통과)"
    elif [[ "$nrc" != 1 ]]; then
        fail "음성대조 rc=$nrc (1=시험 실패가 아님: 도구/접속/collection 오류)"
    elif [[ ! -f "$OUT/pytest_baseline_negative.junit.xml" ]]; then
        fail "음성대조 junit 미생성"
    else
        python3 -I - "$OUT/pytest_baseline_negative.junit.xml" "$NEG_MUST_FAIL" > "$OUT/pytest_baseline_negative.summary" 2>&1 <<'PY' || fail "음성대조가 실제 assertion 실패가 아님"
import sys, xml.etree.ElementTree as ET
r = ET.parse(sys.argv[1]).getroot()
s = r if r.tag == "testsuite" else r.find("testsuite")
must = sys.argv[2]
errs = int(s.get("errors", 0)); skips = int(s.get("skipped", 0))
# 파라미터화 이름(name[sh]/name[local]) 전부가 AssertionError 로 실패해야 한다
cases = [tc for tc in s.iter("testcase") if (tc.get("name") or "").split("[")[0] == must]
hit = bool(cases)
for tc in cases:
    fl = tc.find("failure")
    if fl is None or "AssertionError" not in ((fl.get("message") or "") + (fl.text or "")):
        hit = False
print(f"errors={errs} skipped={skips} must_fail_assertion({must})={hit} cases={len(cases)}")
sys.exit(0 if (hit and errs == 0 and skips == 0) else 1)
PY
    fi
fi

# ── 원시 증거 보존: 최종 git diff --check 를 깨는 출력은 원문 바이트 그대로 base64 로 저장 ──
# pytest AssertionError 출력("E   " 뒤 공백)처럼 줄 끝 공백·CR·파일끝 빈줄이 있는 파일은 평문으로 두면
# `git diff --check` 가 실패한다(untracked 는 검사 대상이 아니라 커밋 전 `git add -N` 없이는 안 보인다).
# 원문을 삭제·가공하지 않는다: <파일>.b64(원문 바이트 base64) + <파일>.sha256(원문 sha256) 로 남기고,
# 복호화본의 sha256 이 원문과 같은지 검증한 뒤에만 평문을 지운다. 복원: base64 -d <파일>.b64 > <파일>
archive_unsafe_raw() {
    local f base sum back
    for f in "$OUT"/*; do
        [[ -f "$f" ]] || continue
        case "$f" in *.b64|*.sha256|*.rc|*.cmd) continue;; esac
        # 줄 끝 공백/탭/CR, 또는 파일 끝 개행 뒤 빈 줄
        if grep -qE $'[ \t\r]+$' "$f" || [[ "$(tail -c2 "$f" | od -An -c | tr -d ' ')" == '\n\n' ]]; then
            base="$(basename "$f")"
            sum="$(sha256sum "$f" | cut -d' ' -f1)"
            base64 -w 76 "$f" > "$f.b64"
            printf '%s  %s\n' "$sum" "$base" > "$f.sha256"
            back="$(base64 -d "$f.b64" | sha256sum | cut -d' ' -f1)"
            if [[ "$back" == "$sum" ]]; then rm -f "$f"; else fail "원시 증거 base64 복호화 검증 실패: $base"; rm -f "$f.b64" "$f.sha256"; fi
        fi
    done
}
rm -f "$OUT"/*.b64 "$OUT"/*.sha256 2>/dev/null
archive_unsafe_raw

for f in "$OUT"/*.rc; do printf '%s rc=%s\n' "$(basename "$f" .rc)" "$(cat "$f")"; done
if [[ ${#FAIL[@]} -gt 0 ]]; then
    printf 'ADAPTER_RESULT=FAIL (%s)\n' "${FAIL[*]}" | tee "$OUT/adapter_result.txt"
    exit 1
fi
echo "ADAPTER_RESULT=PASS baseline=$BASELINE_SHA" | tee "$OUT/adapter_result.txt"
