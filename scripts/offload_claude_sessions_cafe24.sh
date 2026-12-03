#!/bin/bash
# CLI 세션 기록(jsonl) 카페24 이관 — 116 매일 자동정리 (2026-12-03 CEO 승인).
#
# /root/aads/data/claude-sessions 는 컨테이너 CLI 의 HOME 이고, 세션 기록이 하루 약 0.6GB 씩
# 쌓인다. prune_claude_sessions.sh 는 30일 보존이라 7~30일 구간만 4.5GB 였다(12-03 실측).
# 7일이 넘은 기록은 --resume 에 쓰이지 않으므로 카페24로 묶어 보내고 116 에서는 지운다.
#
# 순서: 대상 선정(mtime +DAYS) → 로컬 tar.gz → 카페24 .partial 업로드 → 원격 sha256 비교 →
#       원격 tar 목록의 jsonl 수 비교 → .partial 이름 확정 → 로컬 삭제(삭제 직전 mtime 재확인).
# 검증이 하나라도 실패하면 로컬 파일을 지우지 않는다.
#
# 종료코드: 0 완료(대상 없음 포함) / 1 실패 / 3 건너뜀(이미 실행 중)
set -uo pipefail

SRC="${CLAUDE_SESSION_OFFLOAD_SRC:-/root/aads/data/claude-sessions/.claude/projects}"
DAYS="${CLAUDE_SESSION_OFFLOAD_DAYS:-7}"
REMOTE="${CLAUDE_SESSION_OFFLOAD_REMOTE:-root@114.207.244.86}"
RDIR="${CLAUDE_SESSION_OFFLOAD_RDIR:-/home/danharoo/www/data/files/goods/goodscode/_aads-backup/claude-sessions}"
WORK="${CLAUDE_SESSION_OFFLOAD_WORK:-/root/aads/logs/claude-sessions-offload}"
LOCK="${CLAUDE_SESSION_OFFLOAD_LOCK:-/var/lock/aads-claude-session-offload.lock}"
SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=30 -o ServerAliveCountMax=4)

log() { printf '%s claude-session-offload %s\n' "$(TZ=Asia/Seoul date '+%F %T KST')" "$*"; }
fail() { log "FAIL $* (local files kept)"; exit 1; }

[[ "$DAYS" =~ ^[0-9]+$ ]] && (( DAYS >= 1 )) || fail "invalid DAYS=$DAYS"
exec 8>>"$LOCK" || fail "cannot open lock $LOCK"
flock -n 8 || { log "SKIP already running"; exit 3; }
[ -d "$SRC" ] || { log "no source dir $SRC"; exit 0; }
mkdir -p "$WORK" || fail "cannot create $WORK"

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
NAME="claude-sessions-older${DAYS}d-${STAMP}.tar.gz"
LIST="$WORK/list-$STAMP.txt"
TARBALL="$WORK/$NAME"
trap 'rm -f "$TARBALL" "$LIST"' EXIT

(cd "$SRC" && find . -type f -name '*.jsonl' -mtime +"$DAYS" -print0) > "$LIST" || fail "listing failed"
count="$(tr -cd '\0' < "$LIST" | wc -c)"
if (( count == 0 )); then log "DONE nothing older than ${DAYS}d"; exit 0; fi
bytes="$(cd "$SRC" && xargs -0 -a "$LIST" stat -c %s | awk '{s+=$1} END{print s+0}')"
log "selected files=$count bytes=$bytes"

tar -C "$SRC" --null -T "$LIST" -czf "$TARBALL" || fail "tar failed"
local_sha="$(sha256sum "$TARBALL" | cut -d' ' -f1)"
local_size="$(stat -c %s "$TARBALL")"

timeout 1800 ssh "${SSH_OPTS[@]}" "$REMOTE" "mkdir -p '$RDIR' && cat > '$RDIR/$NAME.partial'" < "$TARBALL" \
    || fail "upload failed"
remote_sha="$(timeout 300 ssh "${SSH_OPTS[@]}" "$REMOTE" "sha256sum '$RDIR/$NAME.partial'" | cut -d' ' -f1)"
[[ "$remote_sha" == "$local_sha" ]] || fail "sha256 mismatch local=$local_sha remote=${remote_sha:-none}"
remote_count="$(timeout 600 ssh "${SSH_OPTS[@]}" "$REMOTE" "tar -tzf '$RDIR/$NAME.partial' | grep -c '\\.jsonl\$'")"
[[ "$remote_count" == "$count" ]] || fail "count mismatch local=$count remote=${remote_count:-none}"
timeout 60 ssh "${SSH_OPTS[@]}" "$REMOTE" "mv '$RDIR/$NAME.partial' '$RDIR/$NAME'" || fail "remote rename failed"
log "verified remote=$REMOTE:$RDIR/$NAME size=$local_size sha256=$local_sha count=$count"

# 삭제 직전 mtime 을 다시 본다 — 그사이 이어 쓰인 기록은 남긴다(다음 회차에 다시 이관).
before="$(find "$SRC" -type f -name '*.jsonl' | wc -l)"
(cd "$SRC" && xargs -0 -a "$LIST" sh -c 'find "$@" -maxdepth 0 -type f -mtime +'"$DAYS"' -delete' _) \
    || fail "local delete failed (archive already verified)"
find "$SRC" -mindepth 2 -type d -empty -delete 2>/dev/null || true
after="$(find "$SRC" -type f -name '*.jsonl' | wc -l)"
log "DONE archived=$count deleted=$((before - after)) remaining=$after"
exit 0
