#!/bin/bash
# 증거 어댑터(run_dependency_cleanup_evidence.sh)의 실패 분기 회귀 시험.
# 각 분기에서 어댑터가 반드시 nonzero 로 끝나고 기대한 사유를 남기는지 확인한다.
# 사용: bash tests/fixtures/deploy_only_guard/test_dependency_cleanup_evidence_adapter.sh
set -u
cd "$(git rev-parse --show-toplevel)" || exit 3
AD=tests/fixtures/deploy_only_guard/run_dependency_cleanup_evidence.sh
FAST=tests/unit/test_pipeline_runner_autodep_release.py
pass=0; bad=0
expect_fail() { # expect_fail <이름> <기대 사유 정규식> -- <env...>
    local name="$1" pat="$2"; shift 3
    local out; out="$(mktemp -d)"
    env "$@" bash "$AD" "$out" > "$out/_all.log" 2>&1; local rc=$?
    if [[ $rc -ne 0 ]] && grep -qE "$pat" "$out/_all.log"; then
        echo "PASS $name (rc=$rc)"; pass=$((pass+1))
    else
        echo "FAIL $name (rc=$rc, 기대 사유 '$pat' 없음)"; tail -5 "$out/_all.log"; bad=$((bad+1))
    fi
    rm -rf "$out"
}
ZERO=0000000000000000000000000000000000000000
expect_fail "기준객체누락" "기준 객체 누락" -- EVIDENCE_BASELINE_SHA=$ZERO EVIDENCE_TESTS=$FAST
expect_fail "기준SHA가짧음" "FULL SHA 아님" -- EVIDENCE_BASELINE_SHA=d668c4a4 EVIDENCE_TESTS=$FAST
expect_fail "psql부재" "psql 도구 부재|DB 접속 불가" -- EVIDENCE_PSQL=no_such_psql_binary EVIDENCE_TESTS=$FAST
expect_fail "pytest부재" "pytest 도구 부재" -- "EVIDENCE_PYT=env PYTHONPATH=/nonexistent python3 -m no_such_pytest_mod" EVIDENCE_TESTS=$FAST
expect_fail "후보시험실패" "후보 시험 rc=" -- EVIDENCE_TESTS=tests/unit/__no_such_test__.py
expect_fail "음성대조collection오류" "음성대조 rc=" -- EVIDENCE_TESTS=$FAST EVIDENCE_NEG_TEST=tests/unit/__no_such_test__.py
# 음성대조 예상 밖 성공: 스크립트 루트를 보지 않는 시험은 기준에서도 통과한다
expect_fail "음성대조예상밖성공" "음성대조 예상 밖 성공" -- EVIDENCE_TESTS=$FAST EVIDENCE_NEG_TEST=$FAST
# 기준에 결함이 없는 커밋(수정본)을 기준으로 지정하면 거부해야 한다
FIXED=d0940706684fe4bd42d8b57745362cd7aabdada9
if git cat-file -e "${FIXED}^{commit}" 2>/dev/null; then
    expect_fail "기준에결함없음" "수정 전 결함" -- EVIDENCE_BASELINE_SHA=$FIXED EVIDENCE_TESTS=$FAST
else
    echo "FAIL 기준에결함없음 (FIXED 기준 객체 $FIXED 없음 — SKIP 금지)"; bad=$((bad+1))
fi
echo "adapter_regression pass=$pass fail=$bad"
[[ $bad -eq 0 ]]
