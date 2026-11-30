#!/bin/bash
# AADS-DEPENDENCY-REAL-HOOK-VERIFY-20261201 — 격리 독립 저장소에서 정식 훅(pre-commit/post-commit/commit-msg)을
# 실제로 실행해 후보와 동일한 전체 staged diff 를 커밋하고 증거를 남긴다.
# 사용: bash tests/fixtures/deploy_only_guard/run_real_hook_verify.sh <증거출력디렉터리>
#
# 규칙: --no-verify·훅 우회·마커 조작 없음. 공유 원본/러너 작업트리에서는 git add/commit 을 하지 않는다
#   (git add/commit 은 mktemp 로 만든 독립 clone 안에서만 실행). 공유 .git/config·hooks 는 건드리지 않는다.
# 출력 디렉터리가 이 저장소 안이면 그 디렉터리는 staged 대상에서 제외한다(자기 참조 방지).
#   최종 전체 diff 검증은 출력 디렉터리를 저장소 밖(/tmp)으로 해서 한 번 더 돌린다.
# 최종 종료코드: 훅 rc!=0 / gitleaks 부재·미실행 / diff --check 실패 / hook_verified 없음 /
#   기준 부모 불일치 / 후보 대비 파일 불일치(후보 SHA 가 있을 때) 중 하나라도 있으면 nonzero.
# 환경변수: REAL_HOOK_CANDIDATE_SHA(기본 후보), REAL_HOOK_PARENT_SHA(기본 d668c4a4… FULL SHA)
set -u
SRC="$(git rev-parse --show-toplevel)" || exit 3
cd "$SRC" || exit 3
OUT="${1:?출력 디렉터리 필요}"
CAND="${REAL_HOOK_CANDIDATE_SHA:-57d6ffdf06b4c49139b3bfb904214337b62bb6fd}"
PARENT="${REAL_HOOK_PARENT_SHA:-d668c4a42fe7f15c3e08cb3f078658fb7f1f47ed}"
mkdir -p "$OUT"; OUT="$(cd "$OUT" && pwd)"
FAIL=()
fail() { FAIL+=("$1"); echo "REAL_HOOK_FAIL: $1" >&2; }
W() { printf '%s\n' "$2" > "$OUT/$1"; }

# 출력 디렉터리가 저장소 안이면 제외 경로(상대)
EXCL=""
case "$OUT/" in "$SRC"/*) EXCL="${OUT#$SRC/}";; esac

HEAD_SHA="$(git rev-parse HEAD)"
W head_sha.txt "$HEAD_SHA"
[[ "$HEAD_SHA" == "$PARENT" ]] || fail "HEAD($HEAD_SHA) != 기준 부모($PARENT)"

ISO="$(mktemp -d /tmp/aads-real-hook-iso.XXXXXX)"
trap 'rm -rf "$ISO"' EXIT
git clone -q --no-hardlinks "$SRC" "$ISO/repo" 2> "$OUT/clone.stderr" || { fail "독립 clone 실패"; }
R="$ISO/repo"
git -C "$R" checkout -q --detach "$PARENT" 2>> "$OUT/clone.stderr" || fail "독립 저장소 부모 checkout 실패"
git -C "$R" config user.name  "real-hook-verify"
git -C "$R" config user.email "real-hook-verify@localhost"

# ── 실행 호스트(공유 원본) 훅 상태: 경로 미설정 vs 파일 부재를 구분해 기록 ──
{
  echo "[shared] core.hooksPath(show-origin):"
  git config --show-origin --get-all core.hooksPath; echo "rc=$? (1=미설정)"
  echo "[shared] git-path hooks/pre-commit: $(git rev-parse --git-path hooks/pre-commit)"
  for h in pre-commit post-commit commit-msg; do
      p="$(git rev-parse --git-path hooks/$h)"
      if [[ -f "$p" ]]; then echo "[shared] $h: 파일 존재"; else echo "[shared] $h: 파일 부재($p)"; fi
  done
} > "$OUT/shared_hook_state.txt" 2>&1

# ── 독립 저장소에 저장소 정본 훅을 실제 활성화(공유 hooks 는 건드리지 않음) ──
for h in pre-commit post-commit commit-msg; do
    cp "$SRC/scripts/hooks/$h" "$R/.git/hooks/$h" && chmod +x "$R/.git/hooks/$h" || fail "훅 설치 실패: $h"
done
{
  echo "[iso] core.hooksPath(show-origin):"
  git -C "$R" config --show-origin --get-all core.hooksPath; echo "rc=$? (1=미설정, 기본 .git/hooks 사용)"
  for h in pre-commit post-commit commit-msg; do
      p="$(git -C "$R" rev-parse --path-format=absolute --git-path hooks/$h)"
      echo "[iso] $h => $p sha256=$(sha256sum "$p" | cut -d' ' -f1) repo_sha256=$(sha256sum "$SRC/scripts/hooks/$h" | cut -d' ' -f1)"
      cmp -s "$p" "$SRC/scripts/hooks/$h" || echo "MISMATCH $h"
  done
} > "$OUT/iso_hook_state.txt" 2>&1
grep -q MISMATCH "$OUT/iso_hook_state.txt" && fail "설치 훅이 저장소 정본과 다름"

# ── 도구 버전 ──
{
  echo "gitleaks: $(gitleaks version 2>&1)"; echo "ruff: $(ruff --version 2>&1)"
  echo "git: $(git --version)"; echo "python3: $(python3 --version 2>&1)"; echo "docker: $(docker --version 2>&1)"
} > "$OUT/tool_versions.txt"
command -v gitleaks >/dev/null || fail "gitleaks 부재(필수)"

# ── 작업트리 변경(수정+신규)을 독립 저장소로 복사: 삭제도 반영 ──
{ git diff --name-only --diff-filter=ACMRT HEAD; git ls-files --others --exclude-standard; } | sort -u > "$OUT/.copy_list"
git diff --name-only --diff-filter=D HEAD > "$OUT/.del_list"
while IFS= read -r f; do
    [[ -z "$f" ]] && continue
    [[ -n "$EXCL" && ( "$f" == "$EXCL"/* ) ]] && continue
    mkdir -p "$R/$(dirname "$f")"; cp -p "$SRC/$f" "$R/$f"
done < "$OUT/.copy_list"
while IFS= read -r f; do [[ -n "$f" ]] && rm -f "$R/$f"; done < "$OUT/.del_list"
rm -f "$OUT/.copy_list" "$OUT/.del_list"

git -C "$R" add -A
git -C "$R" diff --cached --name-status > "$OUT/staged_name_status.txt"
git -C "$R" diff --cached --check > "$OUT/diff_check.stdout" 2> "$OUT/diff_check.stderr"; DC=$?
W diff_check.rc "$DC"; [[ $DC == 0 ]] || fail "git diff --cached --check rc=$DC"
STAGED_SHA="$(git -C "$R" diff --cached --binary | sha256sum | cut -d' ' -f1)"
TREE_SHA="$(git -C "$R" write-tree)"
W staged_diff.sha256 "$STAGED_SHA"; W tree.sha "$TREE_SHA"

# ── 정식 커밋(훅 우회 없음). 제목은 최근 3일 중복 차단을 피하려 고유 문자열을 쓴다 ──
SUBJ="test(real-hook-verify): 격리 저장소 정식 훅 검증 $(date +%Y%m%d%H%M%S)-$$"
git -C "$R" commit -q -m "$SUBJ" > "$OUT/commit.stdout" 2> "$OUT/commit.stderr"; CRC=$?
W commit.rc "$CRC"; [[ $CRC == 0 ]] || fail "정식 git commit rc=$CRC"
sleep 1   # post-commit 의 백그라운드 스냅샷 종료 여유
CSHA="$(git -C "$R" rev-parse HEAD)"; W verify_commit.sha "$CSHA"
[[ "$(git -C "$R" rev-parse "HEAD^")" == "$PARENT" ]] || fail "검증 커밋 부모가 기준과 다름"
[[ "$(git -C "$R" rev-parse "HEAD^{tree}")" == "$TREE_SHA" ]] || fail "커밋 tree != staged tree"

# ── 훅이 실제로 돌았다는 증거: gitleaks 실행 흔적 + hook_verified/<sha> ──
if grep -q 'gitleaks 미설치' "$OUT/commit.stdout" "$OUT/commit.stderr"; then fail "훅이 gitleaks 를 건너뜀"; fi
if [[ -f "$R/.git/hook_verified/$CSHA" ]]; then
    W hook_verified.txt "present: .git/hook_verified/$CSHA sha256=$(sha256sum "$R/.git/hook_verified/$CSHA" | cut -d' ' -f1)"
else
    W hook_verified.txt "ABSENT: .git/hook_verified/$CSHA"; fail "hook_verified/$CSHA 없음"
fi
# gitleaks 를 훅과 동일 옵션으로 독립 재실행(커밋된 범위) — 훅 출력이 조용해도 도구 동작을 실측
gitleaks git --no-banner --redact -v --log-opts="$PARENT..$CSHA" "$R" > "$OUT/gitleaks_rerun.stdout" 2> "$OUT/gitleaks_rerun.stderr"
W gitleaks_rerun.rc "$?"; [[ "$(cat "$OUT/gitleaks_rerun.rc")" == 0 ]] || fail "gitleaks 재실행 rc!=0"

# ── 후보와 동일 diff 증명: 후보가 건드린 경로의 blob 이 검증 커밋과 같은가 ──
if git cat-file -e "${CAND}^{commit}" 2>/dev/null; then
    git diff --name-only "$PARENT" "$CAND" > "$OUT/candidate_paths.txt"
    : > "$OUT/candidate_compare.txt"; bad=0
    while IFS= read -r f; do
        a="$(git rev-parse "$CAND:$f" 2>/dev/null)"; b="$(git -C "$R" rev-parse "$CSHA:$f" 2>/dev/null)"
        if [[ -n "$a" && "$a" == "$b" ]]; then echo "SAME $f $a" >> "$OUT/candidate_compare.txt"
        else echo "DIFF $f cand=$a verify=$b" >> "$OUT/candidate_compare.txt"; bad=$((bad+1)); fi
    done < "$OUT/candidate_paths.txt"
    W candidate_compare.rc "$bad"; [[ $bad == 0 ]] || fail "후보와 다른 파일 ${bad}건"
else
    W candidate_compare.rc "NA"; fail "후보 객체 없음: $CAND"
fi

# ── 원시 증거 보존: 줄 끝 공백·CR·파일 끝 빈 줄이 있는 출력은 원문 바이트를 base64+sha256 으로 남기고 평문을 지운다 ──
# (최종 git diff --check 를 깨지 않으면서 원문을 가공하지 않는다. 복원: base64 -d <파일>.b64 > <파일>)
for f in "$OUT"/*; do
    [[ -f "$f" ]] || continue
    case "$f" in *.b64|*.sha256) continue;; esac
    if grep -qE $'[ \t\r]+$' "$f" || [[ "$(tail -c2 "$f" | od -An -c | tr -d ' ')" == '\n\n' ]]; then
        sum="$(sha256sum "$f" | cut -d' ' -f1)"; base64 -w 76 "$f" > "$f.b64"
        printf '%s  %s\n' "$sum" "$(basename "$f")" > "$f.sha256"
        [[ "$(base64 -d "$f.b64" | sha256sum | cut -d' ' -f1)" == "$sum" ]] && rm -f "$f" || fail "원시 증거 복호화 검증 실패: $f"
    fi
done
W candidate_sha.txt "$CAND"
echo "staged_diff_sha256=$STAGED_SHA tree=$TREE_SHA verify_commit=$CSHA commit_rc=$CRC diff_check_rc=$DC"
if [[ ${#FAIL[@]} -gt 0 ]]; then
    W result.txt "REAL_HOOK_RESULT=FAIL (${FAIL[*]})"; cat "$OUT/result.txt"; exit 1
fi
W result.txt "REAL_HOOK_RESULT=PASS staged_diff_sha256=$STAGED_SHA tree=$TREE_SHA verify_commit=$CSHA"
cat "$OUT/result.txt"
