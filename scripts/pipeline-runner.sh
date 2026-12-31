#!/usr/bin/env bash

# Redact complete current-execution output before it crosses the review boundary.
# No DB lookup, RESULT write, phase transition, or logging of evidence here.
review_body_with_current_result() {
    PYTHONPATH="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)${PYTHONPATH:+:$PYTHONPATH}" python3 -c '
import json, sys
try:
    from app.core.secret_redact import redact_text
except ImportError:
    # Remote bundles contain scripts only. Preserve COMPLETE input for the
    # API redaction boundary; never truncate an unredacted fallback.
    redact_text = None
body = json.loads(sys.argv[1])
with open(sys.argv[2], encoding="utf-8", errors="replace") as stream:
    raw = stream.read()
    body["result_output_original_chars"] = len(raw)
    clean = redact_text(raw) if redact_text else raw
    if redact_text:
        body["result_output_redacted_chars"] = len(clean)
    clipped = bool(redact_text and len(clean) > 10000)
    if clipped:
        clean = clean[:5000] + "\n[... evidence truncated ...]\n" + clean[-4900:]
    while redact_text and len(json.dumps(clean, ensure_ascii=False)) > 11000:
        # Preserve both ends, including RESULT conclusions, on repeated cuts.
        quarter = len(clean) // 4
        clean = clean[:quarter] + clean[-quarter:] if quarter else ""
        clipped = True
    body["result_output_truncated"] = clipped
    body["result_output"] = clean
print(json.dumps(body, ensure_ascii=False))
' "$1" "$2"
}

# 원격 러너에도 있는 표준 라이브러리만 사용한다. 검수용 파일 순서와 Git 출력
# 순서가 달라도 각 파일의 전체 패치가 정확히 한 번씩 포함되어야 한다.
runner_review_hashes() {
    printf '%s' "$1" | python3 -c '
import hashlib, json, re, subprocess, sys

def sha(data):
    return hashlib.sha256(data).hexdigest()

repo, base, head = sys.argv[1:]
body = json.load(sys.stdin)

def git(*args):
    return subprocess.check_output(["git", "-C", repo, *args])

if git("rev-parse", "HEAD").strip().decode() != head or base == head:
    sys.exit(1)
git("merge-base", "--is-ancestor", base, head)
raw = git("diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames",
          "--src-prefix=a/", "--dst-prefix=b/", base, head, "--")
sections = re.split(rb"(?m)(?=^diff --git )", raw)
if sections.pop(0) or not sections or b"\x00" in raw:
    sys.exit(1)
patches = {}
for section in sections:
    line = section.split(b"\n", 1)[0]
    match = re.fullmatch(rb"diff --git a/([A-Za-z0-9_./-]+) b/\1", line)
    if not match or b"\n@@ " not in section or b"\nBinary files " in section:
        sys.exit(1)
    name = match[1].decode()
    if name in patches or not section.endswith(b"\n"):
        sys.exit(1)
    patches[name] = section[:-1]
files = body["files_changed"]
if sorted(files) != sorted(patches):
    sys.exit(1)
diff = b"\n".join(patches[name] for name in files)
review = body["diff"].encode()
if (review.count(diff) != 1 or len(re.findall(rb"(?m)^diff --git ", review)) != len(files)
        or b"\n[Runner commit] " + head.encode() + b" " not in review):
    sys.exit(1)
if body.get("result_output_truncated") is not False or not body.get("result_output"):
    sys.exit(1)
wire = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
print(sha(raw), sha(diff), sha(review), sha(body["instruction"].encode()), sha(wire))
' "$2" "$3" "$4" 2>/dev/null
}

# 요청 ID와 실행 소유권을 함께 확인한 뒤 전송 전에 원장을 기록한다.
# 본문 보류·부분 증거·구형 DB는 일반 검수만 허용한다.
record_runner_review_evidence() {
    local body="$1" repo="$2" base="$3" head="$4" request_id="$5" owner_pid="$6" epoch="$7"
    local hashes full diff input inst wire saved
    [[ "$diff_body_withheld" == false && -z "$review_diff_prefix" ]] || return 1
    [[ "$git_diff" != *'# [TRUNCATED]'* && "$git_diff" != *'# [withheld]'* ]] || return 1
    [[ "$base" =~ ^[0-9a-f]{40}$ && "$head" =~ ^[0-9a-f]{40}$ && "$epoch" =~ ^[0-9]+$ ]] || return 1
    [[ "$owner_pid" =~ ^[1-9][0-9]*$ && "$request_id" =~ ^[a-f0-9-]{36}$ ]] || return 1
    hashes=$(runner_review_hashes "$body" "$repo" "$base" "$head") || return 1
    read -r full diff input inst wire <<< "$hashes"
    [[ "$hashes" =~ ^[0-9a-f]{64}(\ [0-9a-f]{64}){4}$ ]] || return 1
    [[ "$diff" == "$(printf '%s' "$git_diff" | sha256sum | cut -d' ' -f1)" ]] || return 1
    saved=$(db_exec "INSERT INTO runner_review_evidence
        (request_id, job_id, tenant_id, session_id, project, runner_host, runner_pid, started_at,
         base_sha, commit_sha, full_diff_sha256, diff_sha256, input_sha256,
         instruction_sha256, wire_sha256, files_changed)
        SELECT review_request_id, job_id, tenant_id, chat_session_id::text, project,
               runner_host, runner_pid, started_at, '$base', commit_hash, '$full', '$diff',
               '$input', '$inst', '$wire', actual_changed_files
          FROM pipeline_jobs
         WHERE job_id=$(sql_escape "$job_id") AND project=$(sql_escape "$project")
           AND tenant_id IS NOT NULL AND chat_session_id::text=$(sql_escape "$session_id")
           AND chat_session_id::text <> '' AND status='running' AND phase='ai_review'
           AND runner_host=$(sql_escape "$RUNNER_HOST_NAME") AND runner_pid=$owner_pid
           AND (extract(epoch FROM started_at)*1000000)::bigint=$epoch
           AND commit_hash='$head' AND review_request_id='$request_id'::uuid
           AND encode(sha256(convert_to(instruction,'UTF8')),'hex')='$inst'
           AND actual_changed_files=$(sql_escape "$(printf '%s' "$actual_changed_files" | json_array_from_lines)")::jsonb
           AND NOT EXISTS (SELECT 1 FROM code_review_requests WHERE request_id='$request_id'::uuid)
         FOR UPDATE
         ON CONFLICT DO NOTHING RETURNING request_id;" 2>/dev/null) || return 1
    [[ "$saved" == "$request_id" ]]
}
# ═══════════════════════════════════════════════════════════════════════
# AADS Pipeline Runner v2.1 — 호스트 독립 실행기
#
# 핵심 원칙: "코드 수정만 → 승인 → 커밋 → 푸시 → 빌드 → 배포"
# Claude Code는 코드 수정만 수행. 커밋/푸시/빌드/배포는 승인 후 Runner가 처리.
#
# DB(pipeline_jobs)에서 pending 작업을 감지하여 Claude Code CLI로 실행.
# aads-server 재시작과 완전히 독립. systemd로 관리.
#
# 보안: C1(SQL인젝션방지), C3(크래시복구), C4(원자적Job클레임),
#       H3(임시파일정리), H4(승인타임아웃), H5(재시도)
# ═══════════════════════════════════════════════════════════════════════
# Sourceable gate/push entrypoints: sourcing must not acquire leases or start polling.
runner_mockup_pre_execution() {
    local job_id="$1" instruction="$2"
    printf '%s' "$instruction" | timeout 30 python3 "$(dirname "${BASH_SOURCE[0]}")/verify_mockup_approval.py" \
        --job-id "$job_id" --phase pre_execution --api-url "$AADS_API_URL" --instruction-file -
}

runner_push_release() {
    local job_id="$1" worktree_dir="$2" current_sha="$3"
    AADS_RUNNER_JOB_ID="$job_id" git -C "$worktree_dir" push origin "${current_sha}:refs/heads/main"
}

if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then
    return 0
fi

set -eo pipefail
CLAUDE_MODEL_CONTRACT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/claude_model_contract.py"
RUNNER_ANTIGRAVITY_EXEC="${RUNNER_ANTIGRAVITY_EXEC:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/runner_antigravity_exec.py}"

# general: normal Claude/Codex runner. litellm: claims only LiteLLM jobs.
RUNNER_BASE_BRANCH="main"
RUNNER_ENGINE_MODE="${RUNNER_ENGINE_MODE:-general}"
RUNNER_LOCK_FILE="${RUNNER_LOCK_FILE:-/tmp/pipeline-runner-${RUNNER_ENGINE_MODE}.lock}"

# P1: 중복 실행 방지 — 이미 실행 중이면 즉시 종료
exec 9>"$RUNNER_LOCK_FILE"
if ! flock -n 9; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] 이미 실행 중인 러너가 있습니다. 종료." >&2
    exit 0
fi

# RUNNER_MAINTENANCE_PROTOCOL=1 — mandatory host-shared lifetime admission.
# Acquire before credentials, startup recovery or any job/DB operation. Legacy
# hosts are enrolled only by an explicitly authorized bootstrap, never by sync.
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/runner_busy_lib.sh"
runner_maintenance_enter /run/aads-runner-maintenance \
    "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")" || exit 3
readonly RUNNER_MAINTENANCE_ROOT RUNNER_MAINTENANCE_SOURCE RUNNER_MAINTENANCE_ACTIVE

# ── 설정 ──────────────────────────────────────────────────────────────
PGHOST="${PGHOST:-localhost}"
PGPORT="${PGPORT:-5433}"
PGUSER="${PGUSER:-aads}"
PGDATABASE="${PGDATABASE:-aads}"
# 비밀번호는 EnvironmentFile에서 로드 (systemd)
PGPASSWORD="${PGPASSWORD:-}"
export PGPASSWORD

POLL_INTERVAL="${POLL_INTERVAL:-5}"
# Host-local nginx tracks the active blue/green API. Never pin review traffic
# to blue:8100 while green:8102 is active or blue is being synchronized.
AADS_API_URL="${AADS_API_URL:-http://127.0.0.1}"
MAX_RUNTIME="${MAX_RUNTIME:-7200}"
MAX_RETRIES="${MAX_RETRIES:-2}"               # H5: Claude 실패 시 재시도 횟수
MAX_CONCURRENT_PER_PROJECT="${MAX_CONCURRENT_PER_PROJECT:-6}"  # 프로젝트당 동시 실행 수
APPROVAL_TIMEOUT_HOURS="${APPROVAL_TIMEOUT_HOURS:-24}"  # H4: 승인 대기 타임아웃
ARTIFACT_MAX_AGE_HOURS="${ARTIFACT_MAX_AGE_HOURS:-24}"  # H3: 임시파일 보존 시간
LOG_DIR="/var/log/aads-pipeline"
ARTIFACT_DIR="/tmp/aads_pipeline_artifacts"
RUNNER_HOSTNAME=$(hostname -s)

# ── Claude 릴레이 슬롯 자격증명 (AADS-RUNNER-SLOT-AUTH, 2026-09-14) ─────
# .env 고정 oat 토큰은 refresh 수단이 없어 만료/revoke 되면 러너 전체가 정지한다.
# 2026-09-14 실측: 계정1 429(주간한도), 계정2 401(revoked)로 35단 폴백이 전멸했는데
# 같은 시각 릴레이는 정상이었다. 릴레이가 쓰는 슬롯 자격증명은 accessToken 과
# refreshToken 을 함께 들고 있어 CLI 가 스스로 갱신하기 때문이다.
# 러너도 같은 래퍼를 경유해 그 자격증명을 공유한다. 슬롯이 없거나 불완전하면
# 조용히 기존 고정 토큰 경로로 폴백하므로 슬롯이 없는 서버(211/114)는 영향이 없다.
CLAUDE_RELAY_SLOT_HOME_ROOT="${CLAUDE_RELAY_SLOT_HOME_ROOT:-/root/.claude-relay-slots}"
CLAUDE_LEASE_SLOT_HOME_ROOT="${CLAUDE_LEASE_SLOT_HOME_ROOT:-/root/.claude-lease}"
CLAUDE_SLOT_CREDENTIAL_WRAPPER="${CLAUDE_SLOT_CREDENTIAL_WRAPPER:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/claude-slot-credentials-wrapper.sh}"
RUNNER_USE_SLOT_CREDENTIALS="${RUNNER_USE_SLOT_CREDENTIALS:-1}"

# 러너가 사용할 Claude CLI 바이너리.
# 2026-09-14 실측 A/B(4/4, 동일 자격증명·동일 래퍼·동일 모델):
#   호스트 전역 CLI 2.1.270 → "You've hit your weekly limit" 로 전량 차단
#   릴레이 번들 CLI 2.1.259 → 정상 응답
# 자격증명 문제가 아니라 CLI 버전 문제였다. 릴레이와 같은 버전을 고정 경로에 두고 쓴다.
# 바이너리(216MB)는 저장소 밖에 두며, 없으면 전역 claude 로 조용히 폴백한다.
RUNNER_CLAUDE_CLI_BIN="${RUNNER_CLAUDE_CLI_BIN:-/root/aads/vendor/claude-cli/claude}"
[[ -x "$RUNNER_CLAUDE_CLI_BIN" ]] || RUNNER_CLAUDE_CLI_BIN="claude"

# Claude Code 인증: current.env (oat 키) 사용 — API 키(api03) 사용 금지
source ~/.claude/current.env 2>/dev/null || true
source /root/scripts/runner.env 2>/dev/null || true
export LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8 LANGUAGE=en_US:en MANPATH=

# 프로젝트별 workdir 매핑
declare -A PROJECT_WORKDIR=(
    ["AADS"]="/root/aads/aads-server"
    ["KIS"]="/root/webapp"
    ["GO100"]="/root/kis-autotrade-v4"
    ["SF"]="/data/shortflow"
    ["NTV2"]="/srv/newtalk-v2"
    # ACCT(회계) 저장소 경로는 호스트마다 다르므로 러너 환경변수로 받는다.
    # 비어 있거나 git 저장소가 아니면 run_job 이 acct_repo_not_configured 로 종결한다.
    ["ACCT"]="${AADS_ACCT_REPO_DIR:-}"
)

AADS_DASHBOARD_WORKDIR="${AADS_DASHBOARD_WORKDIR:-/root/aads/aads-dashboard}"

# AADS에는 한 작업에 하나의 명시적 TARGET만 허용한다. 본문의 경로나 저장소 이름은
# 읽기 참고일 수 있으므로 routing 근거가 아니다. TARGET이 없으면 기존 AADS 기본값(backend)을
# 유지하되, dashboard 작업은 반드시 canonical TARGET 행을 명시해야 한다.
# 허용 문법(공백만 앞뒤 허용):
#   TARGET: /root/aads/aads-server
#   TARGET: /root/aads/aads-dashboard
aads_instruction_target() {
    local project="$1" instruction="${2:-}"
    local line payload target_rows=0 target="" invalid=false
    [[ "$project" == "AADS" ]] || { printf '%s\n' "default"; return 0; }

    while IFS= read -r line || [[ -n "$line" ]]; do
        [[ "$line" =~ ^[[:space:]]*TARGET[[:space:]]*: ]] || continue
        target_rows=$((target_rows + 1))
        payload="${line#*:}"
        payload=$(printf '%s' "$payload" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')
        case "$payload" in
            /root/aads/aads-server) target="backend" ;;
            /root/aads/aads-dashboard) target="dashboard" ;;
            *) invalid=true ;;
        esac
    done <<< "$instruction"

    # Duplicate directives, mixed targets, unknown targets, and a same-line list
    # are all fail-closed. Exact matching rejects /root/aads/aads-server-other.
    if [[ "$invalid" == "true" || "$target_rows" -gt 1 ]]; then
        return 1
    fi
    [[ -n "$target" ]] || target="backend"
    printf '%s\n' "$target"
}

is_aads_backend_instruction() {
    local target
    target=$(aads_instruction_target "$1" "${2:-}") || return 1
    [[ "$1" == "AADS" && "$target" == "backend" ]]
}

is_aads_dashboard_instruction() {
    local target
    target=$(aads_instruction_target "$1" "${2:-}") || return 1
    [[ "$1" == "AADS" && "$target" == "dashboard" ]]
}

resolve_project_workdir() {
    local project="$1" instruction="${2:-}" target
    if [[ "$project" != "AADS" ]]; then
        printf '%s\n' "${PROJECT_WORKDIR[$project]:-}"
        return 0
    fi
    target=$(aads_instruction_target "$project" "$instruction") || return 1
    if [[ "$target" == "dashboard" ]]; then
        printf '%s\n' "$AADS_DASHBOARD_WORKDIR"
    else
        printf '%s\n' "${PROJECT_WORKDIR[$project]:-}"
    fi
}

fail_invalid_aads_target() {
    local job_id="$1" session_id="$2"
    _fail_job "$job_id" "$session_id" "invalid_aads_target" \
        "AADS TARGET은 단 하나의 canonical 행만 허용: TARGET: /root/aads/aads-server 또는 TARGET: /root/aads/aads-dashboard"
}

get_job_instruction() {
    local job_id="$1"
    db_exec "SELECT instruction FROM pipeline_jobs WHERE job_id='${job_id}' LIMIT 1;" 2>/dev/null || true
}

# 프로젝트별 허용 목록 (M4: 화이트리스트 검증)
# ACCT 는 AADS_ACCT_REPO_DIR 이 설정된 러너(현재 cafe24_114)에서만 실행된다.
# 여기에 없으면 러너가 job 을 집고도 invalid_project 로 즉시 죽는다 —
# 2026-09-14 편입 스모크에서 실제로 그렇게 실패했다.
VALID_PROJECTS="AADS KIS GO100 SF NTV2 ACCT"

# 실행 서버 이름. pipeline_jobs.runner_host 와 하트비트에 쓴다.
RUNNER_HOST_NAME="${AADS_RUNNER_HOST_NAME:-$(hostname -s 2>/dev/null || hostname)}"

RUNNER_HEARTBEAT_SEC="${RUNNER_HEARTBEAT_SEC:-60}"

# 이 러너가 살아 있음을 DB 에 남긴다. 조회 측이 원격 systemctl 을 호출하지 않고
# DB 만 읽어 서버 가동 여부를 판단할 수 있게 한다.
runner_heartbeat() {
    db_update "INSERT INTO pipeline_runner_hosts (host, projects, engine_mode, max_concurrent, last_seen_at)
               VALUES ('${RUNNER_HOST_NAME}', '${RUNNER_PROJECTS:-}', '${RUNNER_ENGINE_MODE:-}',
                       NULLIF('${MAX_CONCURRENT_SERVER:-}', '')::int, NOW())
               ON CONFLICT (host) DO UPDATE SET
                 projects=EXCLUDED.projects,
                 engine_mode=EXCLUDED.engine_mode,
                 max_concurrent=EXCLUDED.max_concurrent,
                 last_seen_at=NOW();" 2>/dev/null || true
}

# 루프 작업 시간이 poll 간격보다 길어져도 실제 경과 시간으로 갱신한다.
runner_heartbeat_if_due() {
    if (( SECONDS - _last_heartbeat_at >= RUNNER_HEARTBEAT_SEC )); then
        runner_heartbeat
        _last_heartbeat_at=$SECONDS
    fi
    return 0
}

MAX_JOB_RUNTIME="${MAX_JOB_RUNTIME:-$MAX_RUNTIME}"  # CLI 상한보다 먼저 작업을 종료하지 않음
# 러너는 공개 URL(Cloudflare)로 검수 API 를 부른다. Cloudflare 는 약 100초에
# 원본 응답을 포기하고 524 를 돌려주므로, 420초를 기다려도 쓸 수 있는 시간은
# 100초뿐이다. 서버 쪽 검수 마감(REVIEW_TOTAL_DEADLINE_SEC=85)보다 조금 길게
# 잡아, 정상 응답은 받고 프록시가 끊기 전에 우리가 먼저 포기하도록 한다.
AADS_REVIEW_MAX_TIME="${AADS_REVIEW_MAX_TIME:-95}"
AADS_REVIEW_MAX_ATTEMPTS="${AADS_REVIEW_MAX_ATTEMPTS:-3}"
AADS_REVIEW_MAX_RUNTIME="${AADS_REVIEW_MAX_RUNTIME:-$((AADS_REVIEW_MAX_TIME * AADS_REVIEW_MAX_ATTEMPTS + 120))}"
# 최초 리뷰도 durable request를 먼저 저장한 뒤 상태를 폴링한다. 이 대기 예산은
# 후보별 모델 timeout과 별개다. 서버의 async deadline(기본 500초)이 모든 DB
# 후보를 소진할 시간을 갖도록 여유를 둔다.
AADS_REVIEW_ASYNC_WAIT_SEC="${AADS_REVIEW_ASYNC_WAIT_SEC:-540}"
AADS_REVIEW_POLL_INTERVAL="${AADS_REVIEW_POLL_INTERVAL:-3}"
WATCHDOG_INTERVAL="${WATCHDOG_INTERVAL:-300}"    # 5분마다 프로세스 생존 확인
STUCK_CHECK_INTERVAL="${STUCK_CHECK_INTERVAL:-300}"  # 좀비/stuck 감지 주기 (초, 기본 5분)
MIN_DISK_GB="${MIN_DISK_GB:-1}"                  # 최소 디스크 공간 (GB)

mkdir -p "$LOG_DIR" "$ARTIFACT_DIR"

# ── 유틸리티 ──────────────────────────────────────────────────────────
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a "$LOG_DIR/runner.log"; }

# 작업 산출물 폴더 보장 (AADS-RUNNER-ARTIFACT-DIR-PER-JOB-20261116)
# 러너 가동 중 /tmp 가 청소되거나 소실되어도 매 작업 시작 시 폴더를 보장한다.
ensure_artifact_dir() {
    local target="${1:-${ARTIFACT_DIR:-/tmp/aads_pipeline_artifacts}}"
    if [[ -d "$target" && -w "$target" ]]; then
        return 0
    fi
    mkdir -p "$target" 2>/dev/null && [[ -d "$target" && -w "$target" ]]
}


# >>> temp-pg-reap (reclaim_runner_worktrees.sh 가 이 블록을 잘라 써서 같은 로직을 공유한다 — 마커를 지우지 말 것)
# 러너 job 이 /tmp 에 띄운 임시 PostgreSQL 클러스터 회수 (AADS-RUNNER-REAP-ORPHAN-TMP-PG-20261015, R-BG).
# 2026-10-15 contabo14: `postgres -D /tmp/...` 고아 10개가 ppid=1 로 최장 13일 남아 있었다. worktree 만 지우고
# 그 안에서 띄운 PG 를 정지하지 않은 탓이다. 대상은 /proc/<pid>/environ 에 정확히 aads-wt-runner-<job_id> 가 있는
# /tmp 데이터 디렉터리의 postmaster 뿐이며, 운영 클러스터(5432, /tmp 밖)와 클라이언트가 붙은 것은 건드리지 않는다.
# 정지는 pg_ctl stop -m fast 만 쓴다(kill 금지). 시험용 주입: TEMP_PG_PROC_ROOT, TEMP_PG_PS, TEMP_PG_RUNUSER, TEMP_PG_CTL.
_temp_pg_log() {
    if declare -F log >/dev/null 2>&1; then log "  [temp-pg-reap] $*"; else echo "[temp-pg-reap] $*"; fi
}

# /tmp 아래의 정규화된 하위 경로만 true (/tmp 자체, '..' 포함, /tmp/ 밖은 false).
_temp_pg_path_ok() {
    local p="$1"
    [[ "$p" == /tmp/?* && "$p" != *..* ]]
}

# $1=job|orphan  $2=job_id(job 모드)
_temp_pg_scan() {
    local mode="$1" want_job="${2:-}"
    local proc_root="${TEMP_PG_PROC_ROOT:-/proc}"
    local ps_bin="${TEMP_PG_PS:-ps}" runuser_bin="${TEMP_PG_RUNUSER:-runuser}"
    local sweep_max="${TEMP_PG_SWEEP_MAX:-2}" stops=0
    local bg_re='^(checkpointer|background writer|walwriter|autovacuum launcher|logical replication launcher|archiver|io worker|walsummarizer|logger|stats collector)( |$)'
    local dir_re='(^|[[:space:]])-D[[:space:]]+([^[:space:]]+)'
    local port_re='(^|[[:space:]])(-p[[:space:]]*|--port=)([0-9]+)'
    local sock_re='(^|[[:space:]])-k[[:space:]]*(/[^[:space:]]+)'
    local snapshot pid ppid comm args rest
    local -A clients=()
    local -a pm_pids=() pm_args=()

    snapshot="$("$ps_bin" -eo pid=,ppid=,comm=,args= 2>/dev/null)" || return 0
    while read -r pid ppid comm args; do
        [[ "$pid" =~ ^[0-9]+$ && "$ppid" =~ ^[0-9]+$ && "$comm" == postgres ]] || continue
        if [[ "$args" == "postgres:"* ]]; then
            rest="${args#postgres:}"; rest="${rest# }"
            [[ "$rest" =~ $bg_re ]] || clients[$ppid]=$(( ${clients[$ppid]:-0} + 1 ))
        elif [[ "${args%% *}" == postgres || "${args%% *}" == */postgres ]] && [[ "$args" =~ $dir_re ]]; then
            pm_pids+=("$pid"); pm_args+=("$args")
        fi
    done <<< "$snapshot"

    local i dir port sock owner pgctl exe envtxt jid ids id alive target parent entry name foreign rc nclients
    for i in "${!pm_pids[@]}"; do
        pid="${pm_pids[$i]}"; args="${pm_args[$i]}"
        [[ -r "$proc_root/$pid/environ" ]] || continue
        envtxt="$(tr '\0' '\n' < "$proc_root/$pid/environ" 2>/dev/null)" || continue
        if [[ "$mode" == job ]]; then
            printf '%s\n' "$envtxt" | grep -Eq "aads-wt-${want_job}([^0-9A-Za-z_-]|\$)" || continue
            jid="$want_job"
        else
            ids="$(printf '%s\n' "$envtxt" | grep -Eo 'aads-wt-runner-[0-9A-Za-z_-]+' | sort -u)"
            [[ -n "$ids" ]] || continue
            alive=0
            while IFS= read -r id; do
                [[ -e "/tmp/$id" ]] && alive=1
            done <<< "$ids"
            (( alive )) && continue
            jid="${ids%%$'\n'*}"; jid="${jid#aads-wt-}"
        fi

        [[ "$args" =~ $dir_re ]]
        dir="${BASH_REMATCH[2]}"
        while [[ "$dir" == */ && "$dir" != "/" ]]; do dir="${dir%/}"; done

        if [[ "$dir" == /tmp ]]; then _temp_pg_log "job=$jid pid=$pid dir=$dir action=skipped:data_dir_is_tmp"; continue; fi
        if ! _temp_pg_path_ok "$dir"; then _temp_pg_log "job=$jid pid=$pid dir=$dir action=skipped:data_dir_outside_tmp"; continue; fi
        if [[ -L "$dir" ]] || ! _temp_pg_path_ok "$(readlink -f -- "$dir" 2>/dev/null)"; then
            _temp_pg_log "job=$jid pid=$pid dir=$dir action=skipped:data_dir_symlink_or_missing"; continue
        fi
        port=""
        if [[ "$args" =~ $port_re ]]; then port="${BASH_REMATCH[3]}"; fi
        if [[ -z "$port" && -r "$dir/postmaster.pid" ]]; then port="$(sed -n 4p "$dir/postmaster.pid" 2>/dev/null | tr -dc '0-9')"; fi
        if [[ -z "$port" && -r "$dir/postgresql.conf" ]]; then
            port="$(grep -E '^[[:space:]]*port[[:space:]]*=' "$dir/postgresql.conf" 2>/dev/null | tail -1 | grep -Eo '[0-9]+' | head -1)"
        fi
        port="${port:-5432}"
        if [[ "$port" == 5432 ]]; then _temp_pg_log "job=$jid pid=$pid dir=$dir action=skipped:port_5432"; continue; fi
        nclients="${clients[$pid]:-0}"
        if (( nclients > 0 )); then _temp_pg_log "job=$jid pid=$pid dir=$dir action=skipped:clients=$nclients"; continue; fi
        if [[ "${DRY_RUN:-0}" == 1 ]]; then _temp_pg_log "job=$jid pid=$pid dir=$dir action=skipped:dry_run"; continue; fi

        if [[ "$mode" == orphan ]] && (( stops >= sweep_max )); then
            _temp_pg_log "job=$jid pid=$pid dir=$dir action=skipped:sweep_limit(${sweep_max}, 다음 주기)"; continue
        fi
        pgctl="${TEMP_PG_CTL:-}"
        if [[ -z "$pgctl" ]]; then
            exe="$(readlink "$proc_root/$pid/exe" 2>/dev/null || true)"
            exe="${exe% (deleted)}"
            [[ "$exe" == /* ]] || exe="${args%% *}"
            [[ "$exe" == /* ]] && pgctl="${exe%/*}/pg_ctl"
        fi
        if [[ -z "$pgctl" || ! -x "$pgctl" ]]; then _temp_pg_log "job=$jid pid=$pid dir=$dir action=skipped:no_pg_ctl"; continue; fi
        owner="$(stat -c %U -- "$dir" 2>/dev/null)" || owner=""
        if [[ -z "$owner" || "$owner" == UNKNOWN ]]; then _temp_pg_log "job=$jid pid=$pid dir=$dir action=skipped:owner_unknown"; continue; fi

        stops=$((stops + 1))
        rc=0
        timeout 40 "$runuser_bin" -u "$owner" -- "$pgctl" stop -D "$dir" -m fast -t 30 >/dev/null 2>&1 || rc=$?
        if (( rc != 0 )); then _temp_pg_log "job=$jid pid=$pid dir=$dir action=skipped:pg_ctl_stop_failed(rc=$rc)"; continue; fi
        _temp_pg_log "job=$jid pid=$pid dir=$dir action=stopped"

        target="$dir"
        parent="${dir%/*}"
        if [[ "$parent" =~ ^/tmp/[^/]+$ && ! -L "$parent" ]]; then
            foreign=0
            while IFS= read -r -d '' entry; do
                name="${entry##*/}"
                case "$name" in data|d|log|port|*.log) ;; *) foreign=1; break ;; esac
            done < <(find "$parent" -mindepth 1 -maxdepth 1 -print0 2>/dev/null)
            (( foreign )) || target="$parent"
        fi
        if _temp_pg_path_ok "$target" && rm -rf -- "$target"; then
            _temp_pg_log "job=$jid pid=$pid dir=$dir action=removed target=$target"
        else
            _temp_pg_log "job=$jid pid=$pid dir=$dir action=skipped:remove_failed target=$target"
        fi
        if [[ "$args" =~ $sock_re ]]; then
            sock="${BASH_REMATCH[2]%/}"
            if _temp_pg_path_ok "$sock" && [[ -d "$sock" && ! -L "$sock" ]]; then
                rmdir -- "$sock" 2>/dev/null && _temp_pg_log "job=$jid pid=$pid dir=$dir action=removed target=$sock"
            fi
        fi
    done
    return 0
}

# job 하나의 임시 PG 회수. worktree 회수 직전에 호출한다. 러너 흐름을 막지 않는다.
_reap_job_temp_pg() {
    local job_id="${1:-}"
    [[ "${RUNNER_TEMP_PG_REAP:-1}" == 1 ]] || return 0
    [[ "$job_id" =~ ^runner-[0-9a-zA-Z_-]+$ ]] || return 0
    ( set +eu; _temp_pg_scan job "$job_id" ) || true
    return 0
}

# worktree 가 이미 사라진 job 의 고아 PG 스윕 (주기 회수용).
_reap_orphan_temp_pg() {
    [[ "${RUNNER_TEMP_PG_REAP:-1}" == 1 ]] || return 0
    ( set +eu; _temp_pg_scan orphan ) || true
    return 0
}
# <<< temp-pg-reap

# 종결한 job 의 단위테스트 컨테이너 회수 (AADS-RUNNER-TEST-CONTAINER-REAP-20261016, R-BG, R-ERRBOOK 3항).
# `docker run --rm` 클라이언트가 SIGKILL 로 죽어도 컨테이너는 dockerd 소유라 계속 돈다. job 종결 때 CLI 프로세스 트리를
# 죽이면(_runner_kill_tree) 클라이언트만 죽고 pytest 컨테이너가 남았다. run_unit_tests.sh 가 단 라벨로 찾아 지운다.
# 대상 판정은 오직 ① aads.runner_job=<job> 라벨 ② aads.worktree=/tmp/aads-wt-<job> 라벨 ③ (라벨 없는 옛 컨테이너)
# mount source 가 /tmp/aads-wt-<job> 인 것이다. 컨테이너 이름으로 고르지 않는다 — 운영 컨테이너는 이 셋에 걸리지 않는다.
# best effort: 실패해도 job 종결을 막지 않고 로그만 남긴다. 끄기: RUNNER_TEST_CONTAINER_REAP=0
_reap_job_test_containers() {
    local job_id="${1:-}"
    [[ "${RUNNER_TEST_CONTAINER_REAP:-1}" == 1 ]] || return 0
    [[ "$job_id" =~ ^runner-[0-9a-zA-Z_-]+$ ]] || return 0
    command -v docker >/dev/null 2>&1 || return 0
    (
        set +eu -f
        local wt="/tmp/aads-wt-${job_id}" ids all line cid tok removed=0 failed=0
        ids="$(
            timeout 20 docker ps -aq --no-trunc --filter "label=aads.runner_job=${job_id}" 2>/dev/null
            timeout 20 docker ps -aq --no-trunc --filter "label=aads.worktree=${wt}" 2>/dev/null
        )"
        all="$(timeout 20 docker ps -aq --no-trunc 2>/dev/null)"
        if [[ -n "$all" ]]; then
            # shellcheck disable=SC2086
            while IFS= read -r line; do
                [[ -n "$line" ]] || continue
                cid="${line%% *}"
                for tok in ${line#"$cid"}; do
                    if [[ "$tok" == "$wt" || "$tok" == "$wt"/* ]]; then ids+=$'\n'"$cid"; break; fi
                done
            done < <(timeout 30 docker inspect -f '{{.Id}}{{range .Mounts}} {{.Source}}{{end}}' $all 2>/dev/null)
        fi
        while IFS= read -r cid; do
            [[ "$cid" =~ ^[0-9a-f]{12,64}$ ]] || continue
            if timeout 30 docker rm -f "$cid" >/dev/null 2>&1; then removed=$((removed + 1)); else failed=$((failed + 1)); fi
        done < <(printf '%s\n' "$ids" | sort -u)
        if (( removed > 0 || failed > 0 )); then
            log "  TEST_CONTAINER_REAP job=${job_id} removed=${removed} failed=${failed} worktree=${wt}"
        fi
    ) || true
    return 0
}

# worktree 가 이미 사라진 job 의 라벨 컨테이너 스윕 (주기 회수용). 종결 경로를 못 탄 job(러너 크래시 등)의 보험이다.
# aads.worktree 가 /tmp/aads-wt-runner-* 인데 그 디렉터리가 없는 aads.unit_test 컨테이너만 지운다.
_reap_orphan_test_containers() {
    [[ "${RUNNER_TEST_CONTAINER_REAP:-1}" == 1 ]] || return 0
    command -v docker >/dev/null 2>&1 || return 0
    (
        set +eu -f
        local cid wt removed=0
        while IFS=$'\t' read -r cid wt; do
            [[ "$cid" =~ ^[0-9a-f]{12,64}$ ]] || continue
            [[ "$wt" =~ ^/tmp/aads-wt-runner-[0-9a-zA-Z_-]+$ ]] || continue
            [[ -d "$wt" ]] && continue
            timeout 30 docker rm -f "$cid" >/dev/null 2>&1 && removed=$((removed + 1))
        done < <(timeout 20 docker ps -a --no-trunc --filter "label=aads.unit_test=1" --format '{{.ID}}'$'\t''{{.Label "aads.worktree"}}' 2>/dev/null)
        (( removed > 0 )) && log "  TEST_CONTAINER_SWEEP removed=${removed} (worktree 소멸)"
    ) || true
    return 0
}

# WRAP 파일 자동 생성 (P0/P1 완료 시)
_generate_wrap() {
    local job_id="$1"
    local project="$2"
    local priority="${3:-P2}"
    local title="${4:-작업완료}"

    if [[ "$priority" != "P0" && "$priority" != "P1" ]]; then
        return 0
    fi

    local wrap_dir="/root/aads/aads-server/docs/wrap"
    local timestamp
    timestamp=$(date +%Y%m%d_%H%M%S)
    local wrap_file="${wrap_dir}/${project}-WRAP-${timestamp}_${job_id}.md"

    mkdir -p "$wrap_dir"
    cat > "$wrap_file" << EOF
# ${project} WRAP — ${title}

- Job ID: ${job_id}
- Priority: ${priority}
- Completed: $(date '+%Y-%m-%d %H:%M:%S KST')
- Status: done
EOF

    log "WRAP 파일 생성: $wrap_file"
}

# Redis 잠금 해제 헬퍼 (graceful — 실패해도 진행)
_release_work_lock() {
    local project="$1" job_id="$2" scope="${3:-}"
    local scope_param=""
    [[ -n "$scope" ]] && scope_param="&scope=${scope}"
    curl -sf -X POST -H "X-Monitor-Key: internal" "${AADS_API_URL}/api/v1/ops/locks/work/release?project=${project}&session_id=${job_id}${scope_param}" 2>/dev/null || true
}
_release_deploy_lock() {
    local project="$1" job_id="$2"
    curl -sf -X POST -H "X-Monitor-Key: internal" "${AADS_API_URL}/api/v1/ops/locks/deploy/release?project=${project}&session_id=${job_id}" 2>/dev/null || true
}
# 배포 락 TTL 갱신 — 응답 JSON 을 그대로 출력한다(무응답이면 빈 문자열). acquire 는 SET NX 라
# 홀더가 다시 불러도 TTL 이 늘지 않으므로 전용 엔드포인트를 쓴다.
_renew_deploy_lock() {
    local project="$1" job_id="$2"
    curl -sf --connect-timeout 3 --max-time 10 -X POST -H "X-Monitor-Key: internal" "${AADS_API_URL}/api/v1/ops/locks/deploy/renew?project=${project}&session_id=${job_id}" 2>/dev/null || true
}

# DB 접속 방식
DB_MODE="${DB_MODE:-auto}"
PG_CONTAINER="${PG_CONTAINER:-aads-postgres}"

_init_db_mode() {
    if [[ "$DB_MODE" == "auto" ]]; then
        if docker ps --format '{{.Names}}' 2>/dev/null | grep -q "$PG_CONTAINER"; then
            DB_MODE="docker"
        else
            DB_MODE="psql"
        fi
    fi
    log "DB_MODE=$DB_MODE host=$RUNNER_HOSTNAME"
}

_psql_cmd() {
    if [[ "$DB_MODE" == "docker" ]]; then
        docker exec -i "$PG_CONTAINER" psql -U "$PGUSER" -d "$PGDATABASE" "$@"
    else
        PGPASSWORD="$PGPASSWORD" psql -h "$PGHOST" -p "$PGPORT" -U "$PGUSER" -d "$PGDATABASE" "$@"
    fi
}

db_exec() {
    # FIX: ASCII Record Separator(0x1E)를 필드 구분자로 사용
    # instruction에 | 문자가 포함되면 IFS='|' 파싱이 깨지는 버그 수정
    # -q: UPDATE ... RETURNING 0 rows일 때 "UPDATE 0" command tag가 stdout에 섞여
    #     job_id 처리 루프를 오염시키는 문제 방지.
    # SQL은 -c 인자로 넘기지 않고 stdin으로 전달한다.
    # systemctl/ps 출력에 claim/update SQL 전문이 노출되는 운영 리스크를 막는다.
    local sql="$1"
    shift || true
    local out
    out=$(printf '%s' "$sql" | _psql_cmd -q -t -A -P footer=off -F $'\x1e' "$@" 2>&1) || {
        _notify_db_failure "$sql"
        return 1
    }
    echo "$out"
}

approved_document_runner_brief() {
    # The claimed job is the server-side tenant/project authority. No instruction text
    # or workspace display name participates in document scope resolution.
    local job_id="$1" project="$2" rows=""
    local unavailable='승인된 정본 문서 없음/조회 불가'
    [[ "$job_id" =~ ^[a-zA-Z0-9_-]+$ && "$project" =~ ^[A-Z0-9][A-Z0-9_-]{0,63}$ ]] || { printf '%s' "$unavailable"; return; }
    rows=$(db_exec "SELECT COALESCE(json_agg(json_build_object('key',d.document_key,'title',d.title,'version',d.version,'excerpt',d.excerpt))::text,'[]')
        FROM (SELECT h.document_key,r.title,r.version,left(r.content,1300) AS excerpt
              FROM pipeline_jobs p JOIN project_document_heads h
                ON h.tenant_id=p.tenant_id AND h.project_key=p.project
              JOIN project_document_revisions r ON r.id=h.approved_revision_id
                AND r.head_id=h.id AND r.tenant_id=h.tenant_id AND r.project_key=h.project_key
              WHERE p.job_id='${job_id}' AND p.tenant_id IS NOT NULL AND p.project='${project}'
                AND EXISTS (
                  SELECT 1 FROM chat_sessions s JOIN chat_workspaces w ON w.id=s.workspace_id
                  JOIN project_document_grants g ON g.tenant_id=p.tenant_id
                    AND g.project_key=p.project AND g.user_id=s.user_id::text
                    AND g.access IN ('read','write','approve')
                  WHERE s.id=p.chat_session_id AND s.tenant_id=p.tenant_id
                    AND w.tenant_id=p.tenant_id AND w.project_key=p.project)
              ORDER BY h.updated_at DESC LIMIT 8) d;" 2>/dev/null) || rows=''
    [[ -n "$rows" ]] || { printf '%s' "$unavailable"; return; }
    printf '%s' "$rows" | python3 -c '
import json, re, sys
empty = "승인된 정본 문서 없음/조회 불가"
secret = re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{16,}|AIza[0-9A-Za-z_-]{20,}|AKIA[0-9A-Z]{16})|(?i:(?:api[_-]?key|auth[_-]?token|access[_-]?token|refresh[_-]?token|password|client[_-]?secret|secret[_-]?key|private[_-]?key|database[_-]?url)[\x27\"]?\s*[:=]\s*[\x27\"]?[^\s\x27\"]+)")
try:
    rows = json.load(sys.stdin)
    parts = ["[프로젝트 승인 정본 문서]", "아래는 승인 포인터가 가리키는 문서의 발췌입니다."]
    for row in rows[:8]:
        raw_title, raw_excerpt = str(row.get("title") or ""), str(row.get("excerpt") or "")
        title, excerpt = raw_title[:120], raw_excerpt[:1200]
        if not excerpt or secret.search(raw_title) or secret.search(raw_excerpt):
            continue
        item = "\n- %s (%s): %s\n%s" % (str(row.get("key") or "")[:128], str(row.get("version") or "")[:32], title, excerpt)
        if len("\n".join(parts)) + 1 + len(item) > 3000:
            break
        parts.append(item)
    print("\n".join(parts) if len(parts) > 2 else empty)
except (ValueError, TypeError, AttributeError):
    print(empty)
' 2>/dev/null || printf '%s' "$unavailable"
}

# 실패 지점에서 오류 사전(ohvis_wiki_error_book)을 조회한다.
#
# 2026-09-14, 같은 실패를 세 세션이 "러너 계정 문제" 로 보고했다. 실제 원인은
# 호스트/컨테이너 경로 불일치였고 로그에는 Codex 시작 배너만 남아 있었다.
# 증상에서 원인으로 가는 길이 없으면 사람이 매번 처음부터 추적한다.
#
# 조회 실패는 무시한다 — 사전이 없다고 작업을 막으면 안 된다.
lookup_error_book() {
    local err_file="$1" job_id="${2:-}"
    [[ -s "$err_file" ]] || return 0
    local book="/root/aads/aads-server/scripts/error_book.py"
    [[ -x "$book" ]] || return 0
    local hit
    # --record: 사전에 없는 오류는 후보로 남긴다. 원인은 비워 두되 증상이
    # 어디에도 안 남는 일은 막는다. 다음 사람이 원인을 채워 active 로 올린다.
    # match 는 "알려진 오류 없음" 일 때 종료코드 1 을 준다. 그 경우에도 후보
    # 기록 메시지가 출력에 있으므로 종료코드로 버리면 안 된다.
    hit=$(timeout 30 "$book" match "$err_file" --bump --record --source "runner:${job_id}" 2>/dev/null || true)
    # 알려진 오류든 새 후보든 로그에 남긴다. 후보가 조용히 기록되면 운영자는
    # 새 오류가 사전에 들어온 사실 자체를 모른다.
    case "$hit" in
        *"알려진 오류:"*|*"후보로 기록:"*) ;;
        *) return 0 ;;
    esac
    while IFS= read -r line; do
        [[ -n "$line" ]] && log "  ERROR_BOOK job=${job_id} ${line}"
    done <<< "$hit"
}

db_update() {
    # psql 은 SQL 이 실패해도 종료코드 0 을 돌려준다(ON_ERROR_STOP 없을 때).
    # 여기에 stderr 까지 버리고 있었으므로 **쓰기 실패가 완전히 보이지 않았다.**
    #
    # 2026-09-16 runner-1bf4a718 (AADS-AAG-001-R2, L 사이즈 33분 작업)이 이렇게 사라졌다:
    #   06:02:05 AI_REVIEW_HOLD  → status='review_hold' UPDATE 가 적용되지 않음
    #   06:03:02 WATCHDOG_DEAD_PROCESS → status 가 아직 'running' 이라 error 로 전환
    # 행을 열어보면 review_feedback 에 [AI Reviewer] 줄이 없고 watchdog 줄만 있다.
    # result_output·git_diff 도 0바이트다 — 그 UPDATE 는 통째로 실패했다.
    # 결과: "리뷰 인프라 장애(재검수 가능)" 가 "프로세스 사망" 으로 둔갑하고
    # 33분치 산출물과 diff 가 DB 에서 사라졌다.
    #
    # 실패를 치료하지는 못해도 **보이게는 만든다.** 원인을 모르는 채 조용히
    # 지나가는 쪽이 훨씬 비싸다.
    #
    # 종료코드는 언제나 0 이다 — 이 스크립트는 `set -e` 로 돈다. 여기서
    # 실패를 반환하면 DB 한 줄 때문에 러너 전체가 죽는다.
    local _rc=0 _out="" _sql_head="" _err_tail=""
    _out=$(printf '%s' "$1" | _psql_cmd -v ON_ERROR_STOP=1 2>&1) || _rc=$?
    if (( _rc != 0 )); then
        # head -c 는 pipe 의 읽기 끝을 먼저 닫아 pipefail 환경에서 진단 자체가
        # Broken pipe 를 만들 수 있다. Bash substring 으로 잘라 원래 DB 오류만 남긴다.
        _sql_head="${1:0:160}"
        _err_tail="${_out: -400}"
        _sql_head="${_sql_head//$'\n'/ }"
        _err_tail="${_err_tail//$'\n'/ }"
        log "  DB_UPDATE_FAILED rc=${_rc} sql_head=${_sql_head} err=${_err_tail}"
    fi
    return 0
}

RUNNER_CLI_USAGE_BIN="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/runner_cli_usage.py"

# AADS-LLM-M9-COST-BASIS (2026-09-30): 러너 CLI 사용량을 oauth_usage_log 에
# job_id 와 함께 남긴다. 그동안 러너는 CLI 를 직접 띄우고 아무것도 적지 않아
# 러너 비용이 러너 작업에 귀속되지 않았다(pipeline_jobs 조인 0건).
#
# claude_cli 는 사용량을 얻으려고 --output-format json 으로 띄운다. 그러면 출력
# 파일이 JSON 원문이 되므로 되돌리기는 러너 정확성의 일부다. 그래서 둘을 나눈다
# (rework 1, 2026-09-30 리뷰 지적 1·2):
#   runner_cli_usage_ready          헬퍼·python3 가 없으면 json 으로 띄우지 않는다.
#   restore_runner_claude_output    출력 파일을 text 결과로 되돌리고 **검사한다**.
#                                   되돌리지 못하면 1 — 호출자가 시도를 실패로 본다.
#   record_runner_cli_usage         보존된 원문을 읽기만 한다. 실패해도 사용량 한
#                                   건을 잃을 뿐 출력 파일은 건드리지 않는다.
runner_cli_usage_ready() {
    [[ -f "$RUNNER_CLI_USAGE_BIN" ]] && command -v python3 >/dev/null 2>&1
}

runner_output_is_cli_result_json() {
    # CLI 결과 객체는 {"type":"result",...} 한 줄이다. 파일이 그것으로 **시작할 때만** 참이다 —
    # 되돌린 text 결과가 본문에서 이 문자열을 언급해도 실패로 오판하지 않는다.
    # grep -q 파이프는 쓰지 않는다 — 일찍 닫히면 SIGPIPE(141)가 pipefail 로 거짓이 된다.
    local f="$1" head_text=""
    [[ -s "$f" ]] || return 1
    head_text=$(head -c 256 "$f" 2>/dev/null | tr -d ' \t\r\n') || true
    [[ "$head_text" == '{"type":"result"'* ]]
}

restore_runner_claude_output() {
    local job_id="$1" output_file="$2" report_file="${3:-}"
    local restore_out="" rc=0
    local report_args=()
    [[ -z "$report_file" ]] || report_args=(--report-file "$report_file")
    restore_out=$(timeout 30 python3 "$RUNNER_CLI_USAGE_BIN" restore --output-file "$output_file" "${report_args[@]}" 2>&1) || rc=$?
    case "$restore_out" in
        report_recovered|transcript_unavailable|transcript_invalid)
            log "  RUNNER_CLAUDE_REPORT job=$job_id status=$restore_out"
            ;;
    esac
    if runner_output_is_cli_result_json "$output_file" && command -v jq >/dev/null 2>&1; then
        # 헬퍼가 실패했다(시간초과·예외). 헬퍼와 무관한 jq 로 한 번 더 되돌린다.
        [[ -s "${output_file}.usage.json" ]] || cp -f "$output_file" "${output_file}.usage.json"
        if jq -er 'select(.type == "result") | (.result // "")' "${output_file}.usage.json" > "${output_file}.tmp" 2>/dev/null; then
            mv -f "${output_file}.tmp" "$output_file"
        else
            rm -f "${output_file}.tmp"
        fi
    fi
    if runner_output_is_cli_result_json "$output_file"; then
        log "  RUNNER_CLI_JSON_RESTORE_FAILED job=$job_id rc=$rc detail='${restore_out:0:200}' → 출력이 JSON 원문이라 이 시도를 실패로 본다"
        return 1
    fi
    [[ $rc -eq 0 ]] || log "  RUNNER_CLI_JSON_RESTORE_WARN job=$job_id rc=$rc detail='${restore_out:0:200}' (출력은 text 로 확인됨)"
    return 0
}

# 실행 모델 영수증 (2026-10-02). claude_cli 를 json 으로 띄우면 CLI 가 실제로 쓴
# 모델을 modelUsage 로 보고한다. 그 메인 모델을 actual_model 로 남긴다. 근거가 없으면
# 빈 문자열 — 호출자는 unverified 를 유지한다(추측하지 않는다).
runner_claude_receipt_model() {
    local output_file="$1" m=""
    runner_cli_usage_ready || return 0
    m=$(timeout 15 python3 "$RUNNER_CLI_USAGE_BIN" model --output-file "$output_file" 2>/dev/null) || m=""
    [[ "$m" =~ ^[A-Za-z0-9._:-]{1,60}$ ]] && printf '%s' "$m"
    return 0
}

record_runner_cli_usage() {
    local job_id="$1" kind="$2" output_file="$3" slot="$4" model="$5" exit_code="$6" duration_ms="$7"
    [[ -n "$job_id" ]] || return 0
    if ! runner_cli_usage_ready; then
        log "  RUNNER_CLI_USAGE_SKIP job=$job_id reason=helper_or_python3_missing bin=$RUNNER_CLI_USAGE_BIN"
        return 0
    fi
    local usage_sql="" usage_err rc=0
    usage_err=$(mktemp 2>/dev/null || echo "/tmp/runner_cli_usage.$$.err")
    usage_sql=$(timeout 30 python3 "$RUNNER_CLI_USAGE_BIN" usage \
        --kind "$kind" --output-file "$output_file" --job-id "$job_id" \
        --slot "$slot" --model "$model" \
        --exit-code "${exit_code:-0}" --duration-ms "${duration_ms:-0}" 2>"$usage_err") || rc=$?
    if [[ $rc -ne 0 || -z "$usage_sql" ]]; then
        # 조용히 삼키지 않는다 — 사용량 누락은 비용 계측 결손이다.
        log "  RUNNER_CLI_USAGE_FAILED job=$job_id kind=$kind rc=$rc err='$(head -c 300 "$usage_err" 2>/dev/null | tr '\n' ' ')'"
    else
        db_update "$usage_sql"
    fi
    rm -f "$usage_err"
    return 0
}

record_runner_event() {
    local job_id="$1" event_type="$2" status="${3:-}" phase="${4:-}" model="${5:-}" actual_model="${6:-}" size="${7:-}" duration_ms="${8:-}"
    local metadata_json
    metadata_json="${9-}"
    [[ -z "$job_id" || -z "$event_type" ]] && return 0
    local table_exists
    table_exists=$(db_exec "SELECT to_regclass('public.pipeline_runner_events') IS NOT NULL;" 2>/dev/null | tr -d '[:space:]') || table_exists=""
    [[ "$table_exists" == "t" ]] || return 0
    [[ -n "$metadata_json" ]] || metadata_json="{}"
    [[ "$metadata_json" =~ ^[[:space:]]*\{ ]] || metadata_json="{}"
    local duration_expr="NULL"
    [[ "$duration_ms" =~ ^[0-9]+$ ]] && duration_expr="$duration_ms"
    db_update "INSERT INTO pipeline_runner_events
                 (job_id, tenant_id, project, event_type, status, phase, model, actual_model, size, duration_ms, metadata)
               SELECT job_id, tenant_id, project,
                      $(sql_escape "$event_type"),
                      COALESCE(NULLIF($(sql_escape "$status"), ''), status),
                      COALESCE(NULLIF($(sql_escape "$phase"), ''), phase),
                      COALESCE(NULLIF($(sql_escape "$model"), ''), NULLIF(model, '')),
                      COALESCE(NULLIF($(sql_escape "$actual_model"), ''), NULLIF(actual_model, '')),
                      COALESCE(NULLIF($(sql_escape "$size"), ''), NULLIF(size, '')),
                      ${duration_expr},
                      $(sql_escape "$metadata_json")::jsonb
               FROM pipeline_jobs
               WHERE job_id='${job_id}';" 2>/dev/null || true
}

# ── 실행 위치 receipt · 작업별 CPU-seconds · 우선순위 nice (AADS-RUNNER-LR01-RECEIPT-20261010) ──
# 새 테이블 없이 pipeline_runner_events.metadata 를 재사용한다. 모든 헬퍼는 계측 실패가
# 작업을 막지 않도록 항상 0 으로 끝난다(set -e 환경). 환경변수·SQL·토큰은 담지 않는다.

# JSON 문자열 값으로 안전하게 넣을 수 있도록 따옴표·역슬래시·제어문자를 제거한다.
_receipt_json_str() {
    printf '%s' "${1:-}" | tr -d '"\\' | tr -d '\000-\037' | head -c "${2:-200}" || true
}

# /proc/<pid>/stat 22번째 필드(starttime, clock ticks). comm 에 공백이 있어도 마지막 ') ' 뒤에서 센다.
runner_proc_start_ticks() {
    local _s _f=()
    _s=$(cat "/proc/${1:-0}/stat" 2>/dev/null) || return 0
    _s="${_s##*) }"
    read -r -a _f <<< "$_s" || true
    [[ "${_f[19]:-}" =~ ^[0-9]+$ ]] && printf '%s' "${_f[19]}"
    return 0
}

runner_cgroup_path() {
    local _l=""
    _l=$(grep -m1 '^0::' /proc/self/cgroup 2>/dev/null) || _l=$(head -n1 /proc/self/cgroup 2>/dev/null) || _l=""
    _receipt_json_str "${_l#*:*:}" 200
    return 0
}

runner_db_target() {
    if [[ "${DB_MODE:-}" == "docker" ]]; then
        printf 'docker-exec:%s' "$(_receipt_json_str "${PG_CONTAINER:-}" 80)"
    else
        printf '%s:%s' "$(_receipt_json_str "${PGHOST:-}" 120)" "$(_receipt_json_str "${PGPORT:-}" 10)"
    fi
    return 0
}

# 현재 셸이 wait 로 거둔 자식들의 누적 CPU(utime+stime, RUSAGE_CHILDREN 과 같은 값)를 ms 로
# RUNNER_CPU_MS 에 둔다. 측정 실패 시 빈 값. 반드시 run_job 서브셸에서 직접 호출해야 한다 —
# $(...) 안에서 부르면 새로 fork 된 서브셸이라 자식 시간이 0 이다.
runner_children_cpu_ms() {
    RUNNER_CPU_MS=""
    local _f="${ARTIFACT_DIR:-/tmp}/.cpu_times.${BASHPID}" _own="" _kids=""
    times >"$_f" 2>/dev/null || { rm -f "$_f" 2>/dev/null || true; return 0; }
    { read -r _own || true; read -r _kids || true; } < "$_f"
    rm -f "$_f" 2>/dev/null || true
    [[ "$_kids" =~ ^([0-9]+)m([0-9]+)\.([0-9]{3})s[[:space:]]+([0-9]+)m([0-9]+)\.([0-9]{3})s$ ]] || return 0
    RUNNER_CPU_MS=$(( (10#${BASH_REMATCH[1]} * 60 + 10#${BASH_REMATCH[2]}) * 1000 + 10#${BASH_REMATCH[3]} \
                    + (10#${BASH_REMATCH[4]} * 60 + 10#${BASH_REMATCH[5]}) * 1000 + 10#${BASH_REMATCH[6]} ))
    return 0
}

# $1=시작 ms, $2=종료 ms → JSON 숫자 "12.345" 또는 null
runner_cpu_seconds_json() {
    local _a="${1:-}" _b="${2:-}" _d
    if [[ "$_a" =~ ^[0-9]+$ && "$_b" =~ ^[0-9]+$ ]] && (( _b >= _a )); then
        _d=$((_b - _a))
        printf '%d.%03d' $((_d / 1000)) $((_d % 1000))
    else
        printf 'null'
    fi
    return 0
}

runner_json_int_or_null() {
    if [[ "${1:-}" =~ ^[0-9]+$ ]]; then printf '%s' "$1"; else printf 'null'; fi
    return 0
}

# 지시서 PRIORITY: P0/P1 → 0, 그 외 → RUNNER_LOW_PRIORITY_NICE(기본 10, 0 이면 비활성, 최대 19).
# claim 순서가 쓰는 PRIORITY 표기와 같은 형식이다. cgroup quota/CPUWeight 는 건드리지 않는다.
runner_worker_nice_value() {
    local _n="${RUNNER_LOW_PRIORITY_NICE:-10}"
    [[ "$_n" =~ ^[0-9]+$ ]] || _n=10
    (( _n > 19 )) && _n=19
    # 장중 입장 제한 중이면 긴급(URGENT_HOTFIX/P0)이 아닌 작업은 P1 이어도 19 — 긴급은 아래 기존 규칙 그대로.
    if [[ "${RUNNER_MARKET_HOURS_GATE:-0}" == "1" ]] && runner_market_hours_active_now \
        && ! runner_market_hours_is_urgent "${1:-}" && command -v nice >/dev/null 2>&1; then
        printf '19'
    elif (( _n == 0 )) || ! command -v nice >/dev/null 2>&1; then
        printf '0'
    elif [[ "${1:-}" =~ (^|[[:space:]])PRIORITY:[[:space:]]*P[01]([^0-9]|$) ]]; then
        printf '0'
    else
        printf '%s' "$_n"
    fi
    return 0
}

# job_started 이벤트용 receipt 조각(중괄호 제외). 인자: 러너 서브셸 PID, 소스 SHA, nice, queue_wait_s
runner_job_receipt_fields() {
    local _pid="${1:-0}" _sha="${2:-}" _nice="${3:-0}" _qw="${4:-}"
    printf '"control_host":"%s","executor_host":"%s","runner_pid":%s,"runner_start_ticks":%s,"cgroup":"%s","source_sha":"%s","runner_script_sha256":"%s","db_target":"%s","queue_wait_s":%s,"nice":%s' \
        "$(_receipt_json_str "${RUNNER_HOST_NAME:-}" 80)" \
        "$(_receipt_json_str "${RUNNER_HOSTNAME:-}" 80)" \
        "$(runner_json_int_or_null "$_pid")" \
        "$(runner_json_int_or_null "$(runner_proc_start_ticks "$_pid")")" \
        "$(runner_cgroup_path)" \
        "$(_receipt_json_str "$_sha" 64)" \
        "$(_receipt_json_str "${RUNNER_SELF_FINGERPRINT:-}" 64)" \
        "$(runner_db_target)" \
        "$(runner_json_int_or_null "$_qw")" \
        "$(runner_json_int_or_null "$_nice")"
    return 0
}

# ── 서버별 정책(runner_host_policy) · 무거운 명령 lane (AADS-RUNNER-LR04-HEAVY-LANE-20261010) ──
# 행이 없거나 조회가 실패하면 지금까지의 env 동작 그대로다. 작업 동시 수 상한을 줄이는 코드가 아니다:
# CPU 큰 명령(pytest/npm/npx/tsc/next/build 형 node/run_unit_tests.sh)만 서버별 flock 슬롯으로 직렬화한다.
# 실행 중인 작업은 종료하지 않는다. 모든 헬퍼는 실패해도 0 으로 끝난다(set -e 환경).
RUNNER_HEAVY_DIR="${RUNNER_HEAVY_DIR:-/run/aads-runner-heavy}"
RUNNER_POLICY_REFRESH_SEC="${RUNNER_POLICY_REFRESH_SEC:-15}"
RUNNER_POLICY_BASE_SET=0
RUNNER_POLICY_LAST_EPOCH=0
RUNNER_POLICY_ENV_MAX_SERVER=""
RUNNER_POLICY_ENV_MAX_GLOBAL=""
RUNNER_POLICY_ENV_NICE=""
RUNNER_POLICY_APPLIED_SIG="|||||"
RUNNER_POLICY_WARNED=""
RUNNER_POLICY_FAIL_LOGGED=0

# ── 장중 입장 제한 (AADS-RUNNER-MARKET-HOURS-ADMISSION-20261015) ──────────────────────────────
# RUNNER_MARKET_HOURS_GATE=1 인 호스트만 켜진다(기본 0 = 이전 동작과 바이트 단위로 같다). 켜지면 KST 평일
# [START,END) 에 ① 새 claim 은 긴급이 아닌 작업을 RUNNER_MARKET_HOURS_MAX_CONCURRENT(기본 1)건까지만, ②
# heavy 명령(shim 분류 그대로)은 긴급이 아니면 창이 끝날 때까지 대기, ③ 비긴급 작업 nice 19. 실행 중인 작업은
# 죽이지도 줄이지도 않는다. 휴장일은 RUNNER_MARKET_HOLIDAY_FILE(한 줄에 YYYYMMDD 또는 YYYY-MM-DD)로만 판정하고,
# 파일이 없거나 올해 날짜가 하나도 없으면 "판정 실패" — 보수적으로 장중으로 본다. 헬퍼는 실패해도 0 으로 끝난다.

# 현재 시각(epoch). 시험에서만 RUNNER_MARKET_HOURS_TEST_NOW_EPOCH 로 고정한다.
runner_market_hours_now_epoch() {
    printf '%s' "${RUNNER_MARKET_HOURS_TEST_NOW_EPOCH:-${EPOCHSECONDS:-$(date +%s)}}"
    return 0
}

# $1=YYYYMMDD → holiday | trading | unknown
runner_market_holiday_kind() {
    local ymd="${1:-}" f="${RUNNER_MARKET_HOLIDAY_FILE:-}" line="" have_year=0
    if [[ -z "$f" || ! -r "$f" || ! "$ymd" =~ ^[0-9]{8}$ ]]; then
        printf 'unknown'
        return 0
    fi
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line%%#*}"
        line="${line//[[:space:]]/}"
        line="${line//-/}"
        [[ "$line" =~ ^[0-9]{8}$ ]] || continue
        [[ "${line:0:4}" == "${ymd:0:4}" ]] && have_year=1
        if [[ "$line" == "$ymd" ]]; then
            printf 'holiday'
            return 0
        fi
    done < "$f"
    if (( have_year == 1 )); then printf 'trading'; else printf 'unknown'; fi
    return 0
}

# 장중 여부를 다시 계산해 RUNNER_MH_ACTIVE(0/1) · RUNNER_MH_UNTIL(창 종료 epoch) · RUNNER_MH_REASON 을 정한다.
runner_market_hours_evaluate() {
    local was_active="${RUNNER_MH_ACTIVE:-0}"
    RUNNER_MH_ACTIVE=0
    RUNNER_MH_UNTIL=0
    RUNNER_MH_REASON="gate_off"
    if [[ "${RUNNER_MARKET_HOURS_GATE:-0}" != "1" ]]; then
        RUNNER_MH_RESUME_HHMM=""
        return 0
    fi
    local start="${RUNNER_MARKET_HOURS_START:-0900}" end="${RUNNER_MARKET_HOURS_END:-1530}"
    local re='^([01][0-9]|2[0-3])[0-5][0-9]$'
    if [[ ! "$start" =~ $re || ! "$end" =~ $re ]] || (( 10#$start >= 10#$end )); then
        log "  MARKET_HOURS_CONFIG_INVALID start='${start}' end='${end}' — 0900/1530 으로 대체"
        start=0900
        end=1530
    fi
    RUNNER_MH_RESUME_HHMM="${end:0:2}:${end:2:2}"
    local now dow hhmm ymd kind="" fields=""
    now=$(runner_market_hours_now_epoch)
    if ! fields=$(TZ=Asia/Seoul date -d "@${now}" '+%u %H%M %Y%m%d' 2>/dev/null) || [[ -z "$fields" ]]; then
        # 시각 판정 실패 — 보수적으로 장중. 다음 refresh 에서 다시 판정한다.
        RUNNER_MH_ACTIVE=1
        RUNNER_MH_UNTIL=$(( now + 600 ))
        RUNNER_MH_REASON="clock_unknown"
    else
        read -r dow hhmm ymd <<< "$fields"
        if (( 10#$dow >= 6 )); then
            RUNNER_MH_REASON="weekend"
        elif (( 10#$hhmm < 10#$start || 10#$hhmm >= 10#$end )); then
            RUNNER_MH_REASON="outside_window"
        else
            kind=$(runner_market_holiday_kind "$ymd")
            if [[ "$kind" == "holiday" ]]; then
                RUNNER_MH_REASON="krx_holiday"
            else
                local rem_min=$(( (10#${end:0:2} * 60 + 10#${end:2:2}) - (10#${hhmm:0:2} * 60 + 10#${hhmm:2:2}) ))
                RUNNER_MH_ACTIVE=1
                RUNNER_MH_UNTIL=$(( now - now % 60 + rem_min * 60 ))
                if [[ "$kind" == "trading" ]]; then RUNNER_MH_REASON="window"; else RUNNER_MH_REASON="holiday_unknown"; fi
            fi
        fi
    fi
    if [[ "$was_active" != "$RUNNER_MH_ACTIVE" ]]; then
        if [[ "$RUNNER_MH_ACTIVE" == "1" ]]; then
            log "  MARKET_HOURS_ENTER host=${RUNNER_HOST_NAME:-?} reason=${RUNNER_MH_REASON} until=${RUNNER_MH_RESUME_HHMM}KST max_concurrent=${RUNNER_MARKET_HOURS_MAX_CONCURRENT:-1} — 새 비긴급 claim 제한, heavy 명령 대기"
        else
            log "  MARKET_HOURS_EXIT host=${RUNNER_HOST_NAME:-?} reason=${RUNNER_MH_REASON} — 대기 작업 재개"
            RUNNER_MH_DEFERRED_SEEN_KEYS=""
        fi
    fi
    return 0
}

# 캐시된 판정이 지금도 유효한 장중이면 0.
runner_market_hours_active_now() {
    [[ "${RUNNER_MARKET_HOURS_GATE:-0}" == "1" && "${RUNNER_MH_ACTIVE:-0}" == "1" ]] || return 1
    (( $(runner_market_hours_now_epoch) < ${RUNNER_MH_UNTIL:-0} )) || return 1
    return 0
}

# 장중 입장 제한의 긴급 판정(지시서 본문). URGENT_HOTFIX:true · PRIORITY: P0. P1 은 RUNNER_MARKET_HOURS_URGENT_P1=1 일 때만.
# 최근 7일 지시서의 83% 가 P0/P1 이라 P1 까지 통과시키면 제한이 거의 걸리지 않는다.
runner_market_hours_is_urgent() {
    local t="${1:-}"
    t="${t,,}"
    [[ "$t" =~ (^|[[:space:]])urgent_hotfix:[[:space:]]*true([^[:alnum:]]|$) ]] && return 0
    [[ "$t" =~ (^|[[:space:]])priority:[[:space:]]*p0([^0-9]|$) ]] && return 0
    if [[ "${RUNNER_MARKET_HOURS_URGENT_P1:-0}" == "1" && "$t" =~ (^|[[:space:]])priority:[[:space:]]*p1([^0-9]|$) ]]; then
        return 0
    fi
    return 1
}

# 위 판정의 SQL 판. $1=instruction 컬럼 식. 같은 정규식을 쓴다.
runner_market_hours_urgent_sql() {
    local col="${1:-instruction}" sql=""
    sql="COALESCE(${col},'') ~* '(^|[[:space:]])URGENT_HOTFIX:[[:space:]]*true([^[:alnum:]]|\$)'"
    sql+=" OR COALESCE(${col},'') ~* '(^|[[:space:]])PRIORITY:[[:space:]]*P0([^0-9]|\$)'"
    if [[ "${RUNNER_MARKET_HOURS_URGENT_P1:-0}" == "1" ]]; then
        sql+=" OR COALESCE(${col},'') ~* '(^|[[:space:]])PRIORITY:[[:space:]]*P1([^0-9]|\$)'"
    fi
    printf '(%s)' "$sql"
    return 0
}

# 대기 중인 비긴급 queued 작업에 MARKET_HOURS_DEFERRED 를 작업당 한 번 남긴다(창마다 초기화).
# 상태 문구는 event metadata 의 wait_reason/status_text 로 노출한다 — heavy lane 대기 이벤트와 같은 모양.
runner_market_hours_note_deferred() {
    local filter="${1:-}" rows="" jid="" resume="${RUNNER_MH_RESUME_HHMM:-15:30}" text=""
    text="장중 대기, ${resume} 이후 시작"
    rows=$(db_exec "SELECT p.job_id FROM pipeline_jobs p
                    WHERE p.status='queued' AND p.phase IN ('queued','coding') ${filter}
                      AND NOT $(runner_market_hours_urgent_sql p.instruction)
                    ORDER BY p.created_at ASC LIMIT 20;" 2>/dev/null) || return 0
    while IFS= read -r jid; do
        jid="${jid//[[:space:]]/}"
        [[ "$jid" =~ ^[A-Za-z0-9_-]+$ ]] || continue
        [[ " ${RUNNER_MH_DEFERRED_SEEN_KEYS:-} " == *" ${jid} "* ]] && continue
        RUNNER_MH_DEFERRED_SEEN_KEYS+="${RUNNER_MH_DEFERRED_SEEN_KEYS:+ }${jid}"
        log "  MARKET_HOURS_DEFERRED job=${jid} resume_at=${resume}KST — ${text}"
        record_runner_event "$jid" "market_hours_deferred" "" "" "" "" "" "" \
            "{\"reason\":\"MARKET_HOURS_DEFERRED\",\"wait_reason\":\"market_hours_deferred\",\"status_text\":\"${text}\",\"resume_at_kst\":\"${resume}\",\"max_concurrent\":${RUNNER_MARKET_HOURS_MAX_CONCURRENT:-1},\"runner_host\":\"$(_receipt_json_str "${RUNNER_HOST_NAME:-}" 80)\"}"
    done <<< "$rows"
    return 0
}

# claim 직전에 호출한다. 장중이고 비긴급 실행 수가 상한 이상이면 RUNNER_MH_CLAIM_EXTRA 에 "긴급만" 조건을 넣는다.
# 인자: project_filter. 아무것도 죽이거나 되돌리지 않는다 — claim 조건만 좁힌다.
runner_market_hours_claim_extra() {
    local filter="${1:-}" cap="${RUNNER_MARKET_HOURS_MAX_CONCURRENT:-1}" scope="" n=""
    RUNNER_MH_CLAIM_EXTRA=""
    runner_market_hours_active_now || return 0
    [[ "$cap" =~ ^[0-9]{1,3}$ ]] || cap=1
    if [[ -n "${MAX_CONCURRENT_SERVER:-}" ]]; then
        scope="$filter"
    else
        scope="AND runner_host=$(sql_escape "${RUNNER_HOST_NAME:-}")"
    fi
    n=$(db_exec "SELECT count(*) FROM pipeline_jobs
                 WHERE status IN ('running','claimed') ${scope}
                   AND NOT $(runner_market_hours_urgent_sql instruction);" 2>/dev/null) || n=""
    n="${n//[[:space:]]/}"
    if [[ ! "$n" =~ ^[0-9]+$ ]] || (( 10#$n >= 10#$cap )); then
        # 세지 못했을 때도 보수적으로 긴급만 통과시킨다.
        RUNNER_MH_CLAIM_EXTRA="AND $(runner_market_hours_urgent_sql p.instruction)"
        runner_market_hours_note_deferred "$filter" || true
    fi
    return 0
}

# $1=값 $2=최소 $3=최대 — 정수이고 범위 안이면 0
runner_policy_int_in_range() {
    [[ "${1:-}" =~ ^[0-9]{1,6}$ ]] || return 1
    (( 10#$1 >= $2 && 10#$1 <= $3 )) || return 1
    return 0
}

# 범위 밖 값은 무시하고 revision 당 한 번만 로그를 남긴다.
runner_policy_warn_once() {
    local key="${1}:${2}"
    [[ ",${RUNNER_POLICY_WARNED}," == *",${key},"* ]] && return 0
    RUNNER_POLICY_WARNED+="${RUNNER_POLICY_WARNED:+,}${key}"
    log "  HOST_POLICY_IGNORED host=${RUNNER_HOST_NAME} revision=${1} field=${2} value='${3}' reason=${4}"
    return 0
}

# 정책 값을 현재 셸에 적용한다. 인자: revision max_concurrent heavy_slots urgent_reserved nice
# revision 이 비면 "행 없음" — baseline(env)으로 되돌린다.
runner_host_policy_apply() {
    local rev="${1:-}" maxc="${2:-}" heavy="${3:-}" urgent="${4:-}" nice_v="${5:-}"
    RUNNER_POLICY_LAST_ROW="${rev}|${maxc}|${heavy}|${urgent}|${nice_v}"
    local mh_until=0 mh_wait=1800
    if [[ "${RUNNER_MARKET_HOURS_GATE:-0}" == "1" ]] && runner_market_hours_active_now; then
        mh_until="$RUNNER_MH_UNTIL"
        mh_wait="${RUNNER_MARKET_HOURS_HOLD_MAX_WAIT_SEC:-1800}"
        [[ "$mh_wait" =~ ^[0-9]{1,6}$ ]] || mh_wait=1800
    fi
    local sig="${rev}|${maxc}|${heavy}|${urgent}|${nice_v}|${mh_until}" first=0
    if (( RUNNER_POLICY_BASE_SET == 0 )); then
        first=1
        RUNNER_POLICY_ENV_MAX_SERVER="${MAX_CONCURRENT_SERVER:-}"
        RUNNER_POLICY_ENV_MAX_GLOBAL="${MAX_CONCURRENT_GLOBAL:-}"
        RUNNER_POLICY_ENV_NICE="${RUNNER_LOW_PRIORITY_NICE:-}"
        RUNNER_POLICY_BASE_SET=1
    fi
    # 첫 호출은 같은 값이어도 끝까지 간다 — 재기동 사이에 정책 행이 사라졌다면 남은 policy 파일을 지워야 한다.
    [[ "$sig" == "$RUNNER_POLICY_APPLIED_SIG" && $first -eq 0 ]] && return 0

    local use_maxc="" use_heavy=0 use_urgent=0 use_nice=""
    if [[ -n "$rev" ]]; then
        if [[ -n "$maxc" ]]; then
            if runner_policy_int_in_range "$maxc" 1 200; then use_maxc=$((10#$maxc))
            else runner_policy_warn_once "$rev" max_concurrent "$maxc" "out_of_range_1_200"; fi
        fi
        if [[ -n "$heavy" ]]; then
            if runner_policy_int_in_range "$heavy" 0 64; then use_heavy=$((10#$heavy))
            else runner_policy_warn_once "$rev" heavy_slots "$heavy" "out_of_range_0_64"; fi
        fi
        if [[ -n "$urgent" ]]; then
            if runner_policy_int_in_range "$urgent" 0 64; then use_urgent=$((10#$urgent))
            else runner_policy_warn_once "$rev" urgent_reserved_slots "$urgent" "out_of_range_0_64"; fi
        fi
        if [[ -n "$nice_v" ]]; then
            if runner_policy_int_in_range "$nice_v" 0 19; then use_nice=$((10#$nice_v))
            else runner_policy_warn_once "$rev" low_priority_nice "$nice_v" "out_of_range_0_19"; fi
        fi
    fi

    # 작업 동시 수. MAX_CONCURRENT_SERVER 를 쓰는 호스트는 그 값을, 레거시(GLOBAL) 호스트는 GLOBAL 을 대체한다.
    # 모드를 바꾸지 않는다 — 레거시 호스트에 SERVER 모드를 켜면 claim 필터 요구사항이 달라진다.
    MAX_CONCURRENT_SERVER="$RUNNER_POLICY_ENV_MAX_SERVER"
    MAX_CONCURRENT_GLOBAL="$RUNNER_POLICY_ENV_MAX_GLOBAL"
    if [[ -n "$use_maxc" ]]; then
        if [[ -n "$RUNNER_POLICY_ENV_MAX_SERVER" ]]; then MAX_CONCURRENT_SERVER="$use_maxc"
        else MAX_CONCURRENT_GLOBAL="$use_maxc"; fi
    fi
    if [[ -n "$use_nice" ]]; then RUNNER_LOW_PRIORITY_NICE="$use_nice"; else RUNNER_LOW_PRIORITY_NICE="$RUNNER_POLICY_ENV_NICE"; fi
    [[ -n "$RUNNER_LOW_PRIORITY_NICE" ]] || unset RUNNER_LOW_PRIORITY_NICE
    [[ -n "$MAX_CONCURRENT_GLOBAL" ]] || unset MAX_CONCURRENT_GLOBAL

    (( use_urgent > use_heavy )) && use_urgent=$use_heavy
    if (( use_heavy > 0 && use_urgent >= use_heavy )); then
        log "  HOST_POLICY_WARN host=${RUNNER_HOST_NAME} revision=${rev} urgent_reserved_slots=${use_urgent} >= heavy_slots=${use_heavy} — 일반 작업은 슬롯을 못 잡고 대기 상한 후 실행된다"
    fi
    runner_heavy_publish_policy "$use_heavy" "$use_urgent" "${rev:-0}" "$mh_until" "$mh_wait" || true

    local prev_sig="$RUNNER_POLICY_APPLIED_SIG"
    RUNNER_POLICY_APPLIED_SIG="$sig"
    if [[ "$sig" == "$prev_sig" ]]; then
        :
    elif [[ -n "$rev" ]]; then
        log "  HOST_POLICY_APPLIED host=${RUNNER_HOST_NAME} revision=${rev} max_concurrent=${use_maxc:-env} heavy_slots=${use_heavy} urgent_reserved=${use_urgent} nice=${use_nice:-env}"
    elif (( mh_until == 0 )); then
        log "  HOST_POLICY_CLEARED host=${RUNNER_HOST_NAME} — 정책 행 없음, env 설정으로 복귀"
    fi
    if (( mh_until > 0 )) && [[ "$sig" != "$prev_sig" ]]; then
        log "  MARKET_HOURS_POLICY host=${RUNNER_HOST_NAME} hold_until_epoch=${mh_until} heavy_slots=${use_heavy} urgent_reserved=${use_urgent} hold_max_wait_s=${mh_wait}"
    fi
    return 0
}

# DB 조회가 실패한 사이클에 장중 hold 상태만 반영한다. 게이트가 꺼져 있으면 아무것도 하지 않는다(기존 동작).
runner_market_hours_reapply_last() {
    [[ "${RUNNER_MARKET_HOURS_GATE:-0}" == "1" ]] || return 0
    local last="${RUNNER_POLICY_LAST_ROW:-|||| }" rev maxc heavy urgent nice_v
    IFS='|' read -r rev maxc heavy urgent nice_v <<< "$last"
    rev="${rev// /}"
    nice_v="${nice_v// /}"
    runner_host_policy_apply "$rev" "$maxc" "$heavy" "$urgent" "$nice_v"
    return 0
}

# 사이클마다 호출한다(RUNNER_POLICY_REFRESH_SEC 로 간격 제한). 조회 실패는 마지막 값을 유지한다.
runner_host_policy_refresh() {
    local now="${EPOCHSECONDS:-$(date +%s)}"
    (( now - RUNNER_POLICY_LAST_EPOCH >= RUNNER_POLICY_REFRESH_SEC )) || return 0
    RUNNER_POLICY_LAST_EPOCH=$now
    local ready="" row="" rev="" maxc="" heavy="" urgent="" nice_v=""
    # 장중 입장 제한은 정책 행과 무관하다 — DB 조회가 실패해도 마지막 행 값으로 hold 만 갱신한다.
    if [[ "${RUNNER_MARKET_HOURS_GATE:-0}" == "1" ]]; then runner_market_hours_evaluate || true; fi
    if ! ready=$(db_exec "SELECT to_regclass('public.runner_host_policy') IS NOT NULL;" 2>/dev/null); then
        if (( RUNNER_POLICY_FAIL_LOGGED == 0 )); then
            log "  HOST_POLICY_READ_FAILED host=${RUNNER_HOST_NAME} — 마지막 값 유지(없으면 env)"
            RUNNER_POLICY_FAIL_LOGGED=1
        fi
        if [[ "${RUNNER_MARKET_HOURS_GATE:-0}" == "1" ]]; then runner_market_hours_reapply_last || true; fi
        return 0
    fi
    ready="${ready//[[:space:]]/}"
    if [[ "$ready" == "t" ]]; then
        if ! row=$(db_exec "SELECT revision, COALESCE(max_concurrent::text,''), COALESCE(heavy_slots::text,''),
                                   COALESCE(urgent_reserved_slots::text,''), COALESCE(low_priority_nice::text,'')
                            FROM runner_host_policy WHERE host=$(sql_escape "$RUNNER_HOST_NAME");" 2>/dev/null); then
            if (( RUNNER_POLICY_FAIL_LOGGED == 0 )); then
                log "  HOST_POLICY_READ_FAILED host=${RUNNER_HOST_NAME} — 마지막 값 유지(없으면 env)"
                RUNNER_POLICY_FAIL_LOGGED=1
            fi
            if [[ "${RUNNER_MARKET_HOURS_GATE:-0}" == "1" ]]; then runner_market_hours_reapply_last || true; fi
            return 0
        fi
        row="${row//$'\n'/}"
        IFS=$'\x1e' read -r rev maxc heavy urgent nice_v <<< "$row" || true
        [[ "$rev" =~ ^[0-9]+$ ]] || rev=""
    fi
    RUNNER_POLICY_FAIL_LOGGED=0
    runner_host_policy_apply "$rev" "$maxc" "$heavy" "$urgent" "$nice_v"
    return 0
}

# shim 이 읽는 policy 파일을 쓰거나(슬롯>0 또는 장중 hold) 지운다(둘 다 없음 → shim 은 그대로 통과).
# 인자: heavy urgent revision [market_hold_until_epoch market_hold_max_wait_s]
runner_heavy_publish_policy() {
    local heavy="${1:-0}" urgent="${2:-0}" rev="${3:-0}" hold="${4:-0}" hold_wait="${5:-1800}" f="$RUNNER_HEAVY_DIR/policy" tmp=""
    [[ "$hold" =~ ^[0-9]+$ ]] || hold=0
    [[ "$hold_wait" =~ ^[0-9]+$ ]] || hold_wait=1800
    if (( heavy <= 0 && hold <= 0 )); then
        rm -f "$f" "$RUNNER_HEAVY_DIR/reuse" 2>/dev/null || true
        return 0
    fi
    if ! runner_heavy_install_shims; then
        log "  HEAVY_LANE_DISABLED dir=${RUNNER_HEAVY_DIR} — shim 설치 실패, 제한 없이 실행"
        rm -f "$f" "$RUNNER_HEAVY_DIR/reuse" 2>/dev/null || true
        return 0
    fi
    # LR02: 결과 재사용·single-flight 는 heavy lane 이 켜진 호스트에서만, RUNNER_RESULT_REUSE=0 이면 전체 비활성.
    # 장중 hold 만을 위해 만든 policy(슬롯 0)에서는 켜지 않는다 — 슬롯 0 이면 shim 은 hold 뒤 곧바로 exec 한다.
    if (( heavy > 0 )) && [[ "${RUNNER_RESULT_REUSE:-1}" != "0" ]]; then
        mkdir -p "${AADS_RESULT_DIR:-/var/cache/aads-runner/results}" 2>/dev/null || true
        : > "$RUNNER_HEAVY_DIR/reuse" 2>/dev/null || true
    else
        rm -f "$RUNNER_HEAVY_DIR/reuse" 2>/dev/null || true
    fi
    tmp="${f}.tmp.$$"
    {
        printf 'slots=%s\nurgent=%s\nrevision=%s\n' "$heavy" "$urgent" "$rev"
        (( hold > 0 )) && printf 'market_hold_until=%s\nmarket_hold_max_wait=%s\n' "$hold" "$hold_wait"
        true
    } > "$tmp" 2>/dev/null && mv -f "$tmp" "$f" 2>/dev/null || {
        rm -f "$tmp" 2>/dev/null || true
        log "  HEAVY_LANE_DISABLED dir=${RUNNER_HEAVY_DIR} — policy 파일 기록 실패"
    }
    return 0
}

# PATH 앞에 둘 shim 디렉터리를 만든다. 스크립트 한 벌만 동기화되는 호스트에서도 동작하도록 본문을 여기에 내장한다.
# 본문은 4칸 들여써 두었다 — 설치할 때 벗긴다(함수 끝 '}' 를 줄 첫 칸에 두지 않기 위함).
runner_heavy_install_shims() {
    local bin="$RUNNER_HEAVY_DIR/bin" core tmp n
    core="$bin/.aads-heavy-shim"
    mkdir -p "$bin" "$RUNNER_HEAVY_DIR/events" 2>/dev/null || return 1
    tmp="$core.tmp.$$"
    { printf '#!/bin/bash\n'; sed 's/^    //' <<'EOF_AADS_HEAVY_SHIM'
    # AADS runner heavy-lane shim (AADS-RUNNER-LR04-HEAVY-LANE-20261010)
    self_raw=$(dirname -- "$0")
    self_real=$(cd -- "$self_raw" 2>/dev/null && pwd -P)
    name=$(basename -- "$0")
    lane=${AADS_HEAVY_LANE_DIR:-/run/aads-runner-heavy}

    find_real() {
        local d IFS=:
        for d in $PATH; do
            [ -n "$d" ] || continue
            [ "$d" = "$self_raw" ] && continue
            [ "$d" = "$self_real" ] && continue
            if [ -x "$d/$1" ] && [ ! -d "$d/$1" ]; then printf '%s' "$d/$1"; return 0; fi
        done
        return 1
    }

    is_heavy() {
        case "$name" in
            pytest|py.test|tsc|next|npx) return 0 ;;
            python|python3|python3.*)
                # worktree 에서 도는 비교용 검증(python3 -m pytest)도 heavy 다 — 앞쪽 몇 인자 안의 '-m pytest' 만 본다.
                local a prev="" n=0
                for a in "$@"; do
                    n=$((n + 1)); [ "$n" -le 8 ] || break
                    if [ "$prev" = "-m" ]; then
                        case "$a" in pytest|py.test) return 0 ;; esac
                        return 1
                    fi
                    case "$a" in -c|-) return 1 ;; esac
                    prev=$a
                done
                return 1 ;;
            npm)
                local a skip=0
                for a in "$@"; do
                    if [ "$skip" = 1 ]; then skip=0; continue; fi
                    case "$a" in
                        --prefix|--workspace|-w|--cwd|--userconfig|--cache) skip=1 ;;
                        -*) ;;
                        run|run-script|rum|urun|test|tst|t|ci|install|i|add|exec|x|rebuild|build) return 0 ;;
                        *) return 1 ;;
                    esac
                done
                return 1 ;;
            node)
                local a n=0 tool=0 build=0
                for a in "$@"; do
                    n=$((n + 1)); [ "$n" -le 8 ] || break
                    case "$a" in
                        */next/dist/bin/next|*/.bin/next|*/bin/next|next) tool=1 ;;
                        */typescript/bin/tsc|*/typescript/lib/tsc.js|*/.bin/tsc|*/bin/tsc|tsc) tool=2 ;;
                        build) build=1 ;;
                    esac
                done
                [ "$tool" = 2 ] && return 0
                [ "$tool" = 1 ] && [ "$build" = 1 ] && return 0
                return 1 ;;
            bash)
                case "${1:-}" in */run_unit_tests.sh|run_unit_tests.sh) return 0 ;; esac
                case "${2:-}" in */run_unit_tests.sh|run_unit_tests.sh) return 0 ;; esac
                return 1 ;;
        esac
        return 1
    }

    real=$(find_real "$name") || { echo "$name: command not found" >&2; exit 127; }

    # 이미 슬롯을 쥔 명령의 자식(npm test -> pytest 등)은 다시 기다리지 않는다.
    [ -z "${AADS_HEAVY_HELD:-}" ] || exec "$real" "$@"
    is_heavy "$@" || exec "$real" "$@"
    [ -r "$lane/policy" ] || exec "$real" "$@"

    # ── 장중 입장 제한 (AADS-RUNNER-MARKET-HOURS-ADMISSION-20261015) ──
    # policy 에 market_hold_until(epoch)이 미래이고 긴급(AADS_MARKET_URGENT=1)이 아니면 창이 끝날 때까지 기다린다.
    # 러너가 hold 를 지우거나 시각이 지나면 즉시 풀린다. 대기 상한을 넘으면 슬롯 없이 실행하지 않고 75 로 끝낸다
    # (장중에 몰래 실행하면 제한이 무의미하고, 작업 MAX_RUNTIME 을 넘기면 좀비로 오진된다).
    mh_until=0; mh_max=1800
    read_policy_hold() {
        mh_until=0; mh_max=1800
        [ -r "$lane/policy" ] || return 0
        local k v
        while IFS='=' read -r k v; do
            case "$k" in market_hold_until) mh_until=$v ;; market_hold_max_wait) mh_max=$v ;; esac
        done < "$lane/policy"
        case "$mh_until" in ''|*[!0-9]*) mh_until=0 ;; esac
        case "$mh_max" in ''|*[!0-9]*) mh_max=1800 ;; esac
    }
    mh_emit() {
        local jid=${AADS_HEAVY_JOB_ID:-nojob} resume="" nxt
        case "$jid" in ''|*[!A-Za-z0-9_-]*) jid=nojob ;; esac
        resume=$(TZ=Asia/Seoul date -d "@$mh_until" +%H:%M 2>/dev/null) || resume=""
        nxt=$(date -u -d "@$(( $(date +%s) + mh_poll_int ))" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null) || nxt=""
        mkdir -p "$lane/events" 2>/dev/null || return 0
        printf '%s\t{"event":"%s","wait_reason":"market_hours_deferred","reason":"MARKET_HOURS_DEFERRED","status_text":"장중 대기, %s 이후 시작","resume_at_kst":"%s","command":"%s","urgent":0,"waited_s":%s,"max_wait_s":%s,"next_check_at":"%s","shim_pid":%s,"ts":"%s"}\n' \
            "$1" "$1" "$resume" "$resume" "$name" "$2" "$mh_max" "$nxt" "$$" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
            >> "$lane/events/$jid.jsonl" 2>/dev/null || true
    }
    market_hold() {
        local t0 now waited last=-1 mh_poll=${AADS_HEAVY_POLL_SEC:-2} mh_evt=${AADS_HEAVY_EVENT_INTERVAL_SEC:-60}
        case "$mh_evt" in ''|*[!0-9]*) mh_evt=60 ;; esac
        mh_poll_int=${mh_poll%%.*}; case "$mh_poll_int" in ''|*[!0-9]*) mh_poll_int=1 ;; esac
        [ "$mh_poll_int" -ge 1 ] || mh_poll_int=1
        t0=$(date +%s)
        while :; do
            now=$(date +%s); waited=$((now - t0))
            [ "$mh_until" -gt "$now" ] || return 0
            if [ "$waited" -ge "$mh_max" ]; then
                mh_emit heavy_lane_market_hours_refused "$waited"
                echo "[aads-heavy] MARKET_HOURS_DEFERRED: $name 은(는) 장중 입장 제한으로 ${waited}s 대기 후에도 시작하지 못해 실행하지 않았습니다(종료코드 75). 창 종료 후 다시 실행하세요 — 이 검증은 수행되지 않았습니다." >&2
                exit 75
            fi
            if [ "$last" -lt 0 ] || [ $((now - last)) -ge "$mh_evt" ]; then
                mh_emit heavy_lane_market_hours_deferred "$waited"
                last=$now
            fi
            sleep "$mh_poll"
            read_policy_hold
        done
    }
    read_policy_hold
    if [ "$mh_until" -gt "$(date +%s)" ] && [ "${AADS_MARKET_URGENT:-0}" != 1 ]; then
        market_hold
    fi

    command -v flock >/dev/null 2>&1 || exec "$real" "$@"

    slots=""; urgent_n=0; rev=""
    while IFS='=' read -r k v; do
        case "$k" in slots) slots=$v ;; urgent) urgent_n=$v ;; revision) rev=$v ;; esac
    done < "$lane/policy"
    case "$slots" in ''|*[!0-9]*) exec "$real" "$@" ;; esac
    [ "$slots" -gt 0 ] || exec "$real" "$@"
    case "$urgent_n" in ''|*[!0-9]*) urgent_n=0 ;; esac
    case "$rev" in ''|*[!0-9]*) rev=0 ;; esac
    [ "$urgent_n" -le "$slots" ] || urgent_n=$slots
    [ -d "$lane" ] && [ -w "$lane" ] || exec "$real" "$@"

    general=$((slots - urgent_n))
    order=""
    if [ "${AADS_HEAVY_URGENT:-0}" = 1 ]; then
        i=$slots
        while [ "$i" -gt 0 ]; do i=$((i - 1)); order="$order $i"; done
    else
        i=0
        while [ "$i" -lt "$general" ]; do order="$order $i"; i=$((i + 1)); done
    fi

    max=${AADS_HEAVY_MAX_WAIT_SEC:-1200}; case "$max" in ''|*[!0-9]*) max=1200 ;; esac
    poll=${AADS_HEAVY_POLL_SEC:-2}
    evt=${AADS_HEAVY_EVENT_INTERVAL_SEC:-60}; case "$evt" in ''|*[!0-9]*) evt=60 ;; esac
    poll_int=${poll%%.*}; case "$poll_int" in ''|*[!0-9]*) poll_int=1 ;; esac
    [ "$poll_int" -ge 1 ] || poll_int=1
    urgent_flag=0; [ "${AADS_HEAVY_URGENT:-0}" = 1 ] && urgent_flag=1

    emit() {
        local jid=${AADS_HEAVY_JOB_ID:-nojob} nxt
        case "$jid" in ''|*[!A-Za-z0-9_-]*) jid=nojob ;; esac
        nxt=$(date -u -d "@$(( $(date +%s) + poll_int ))" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null) || nxt=""
        mkdir -p "$lane/events" 2>/dev/null || return 0
        printf '%s\t{"event":"%s","wait_reason":"heavy_slot_busy","command":"%s","urgent":%s,"waited_s":%s,"max_wait_s":%s,"next_check_at":"%s","heavy_slots":%s,"urgent_reserved":%s,"policy_revision":%s,"shim_pid":%s,"ts":"%s"}\n' \
            "$1" "$1" "$name" "$urgent_flag" "$2" "$max" "$nxt" "$slots" "$urgent_n" "$rev" "$$" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
            >> "$lane/events/$jid.jsonl" 2>/dev/null || true
    }

    try_acquire() {
        local i
        for i in $order; do
            if { exec 200>>"$lane/slot-$i"; } 2>/dev/null; then
                if flock -n 200; then held="slot-$i"; return 0; fi
                exec 200>&-
            fi
        done
        return 1
    }

    # ── LR02: single-flight 합류 + 동일 입력 결과 재사용 (AADS-RUNNER-LR02-SINGLEFLIGHT-REUSE-20261010) ──
    # 검증 명령(pytest·run_unit_tests.sh·tsc --noEmit·npm test/lint)에만 적용한다. 설치·빌드는 산출물이 작업트리에
    # 남아야 하므로 합류도 재사용도 하지 않는다. lane 에 reuse 표식이 있고 RUNNER_RESULT_REUSE!=0 일 때만 동작한다.
    rr_dir=${AADS_RESULT_DIR:-/var/cache/aads-runner/results}
    rr_ttl=${AADS_RESULT_TTL_SEC:-21600}; case "$rr_ttl" in ''|*[!0-9]*) rr_ttl=21600 ;; esac
    rr_max=${AADS_RESULT_MAX_BYTES:-268435456}; case "$rr_max" in ''|*[!0-9]*) rr_max=268435456 ;; esac
    rr_join_max=${AADS_RESULT_JOIN_MAX_SEC:-3600}; case "$rr_join_max" in ''|*[!0-9]*) rr_join_max=3600 ;; esac
    rr_tail=65536
    rr_owner=0; rr_miss=""; rr_key=""; rr_top=""; rr_tree=""; rr_age=0; rr_join_note=""
    rr_my_ticks=0; rr_interrupted=0; rr_child=0; lp=""; lt=""

    emit_raw() {
        local jid=${AADS_HEAVY_JOB_ID:-nojob}
        case "$jid" in ''|*[!A-Za-z0-9_-]*) jid=nojob ;; esac
        mkdir -p "$lane/events" 2>/dev/null || return 0
        printf '%s\t{"event":"%s","command":"%s","shim_pid":%s,"ts":"%s"%s}\n' \
            "$1" "$1" "$name" "$$" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${2:+,$2}" \
            >> "$lane/events/$jid.jsonl" 2>/dev/null || true
    }

    reusable() {
        local a sub="" script="" first="" skip=0 noemit=0 build=0 tool=0
        for a in "$@"; do
            case "$a" in
                --noEmit|--noemit) noemit=1 ;;
                -b|--build) build=1 ;;
                --junitxml*|--junit-xml*|--cov*|--html*|--report-log*|--resultlog*|--result-log*|--basetemp*|--watch|--watchAll|--updateSnapshot|--update-snapshots|--fix|--write) return 1 ;;
            esac
        done
        case "$name" in
            pytest) return 0 ;;
            tsc) [ "$noemit" = 1 ] && [ "$build" = 0 ] ;;
            npx)
                for a in "$@"; do case "$a" in -*) ;; *) first=$a; break ;; esac; done
                case "$first" in
                    tsc) [ "$noemit" = 1 ] && [ "$build" = 0 ] ;;
                    jest|vitest|eslint|pytest) return 0 ;;
                    *) return 1 ;;
                esac ;;
            npm)
                for a in "$@"; do
                    if [ "$skip" = 1 ]; then skip=0; continue; fi
                    case "$a" in
                        --prefix|--workspace|-w|--cwd|--userconfig|--cache) skip=1; continue ;;
                        -*) continue ;;
                    esac
                    if [ -z "$sub" ]; then sub=$a; else script=$a; break; fi
                done
                case "$sub" in
                    test|tst|t) return 0 ;;
                    run|run-script|rum|urun)
                        case "$script" in
                            test|test:*|lint|lint:*|typecheck|typecheck:*|type-check|check|tsc) return 0 ;;
                        esac
                        return 1 ;;
                esac
                return 1 ;;
            node)
                for a in "$@"; do
                    case "$a" in */typescript/bin/tsc|*/typescript/lib/tsc.js|*/.bin/tsc|*/bin/tsc|tsc) tool=1 ;; esac
                done
                [ "$tool" = 1 ] && [ "$noemit" = 1 ] && [ "$build" = 0 ] ;;
            bash)
                case "${1:-}" in */run_unit_tests.sh|run_unit_tests.sh) return 0 ;; esac
                case "${2:-}" in */run_unit_tests.sh|run_unit_tests.sh) return 0 ;; esac
                return 1 ;;
        esac
        return 1
    }

    proc_ticks() {
        local s r
        s=$(cat "/proc/$1/stat" 2>/dev/null) || return 1
        r=${s##*) }
        set -- $r
        printf '%s' "${20}"
    }

    rr_alive() {
        local cur
        cur=$(proc_ticks "$1") || return 1
        [ "$cur" = "$2" ]
    }

    rr_read_lease() {
        local p="" t=""
        read -r p t < "$rr_dir/S-$rr_key" 2>/dev/null || return 1
        case "$p" in ''|*[!0-9]*) return 1 ;; esac
        case "$t" in ''|*[!0-9]*) return 1 ;; esac
        lp=$p; lt=$t
        return 0
    }

    rr_emit_miss() {
        local mode=direct
        [ "$rr_owner" = 1 ] && mode=owner
        emit_raw heavy_lane_result_miss "\"miss_reason\":\"${rr_miss:-unknown}\",\"mode\":\"$mode\",\"key\":\"${rr_key:0:16}\""
    }

    # 임시 index + 임시 object 디렉터리로 미커밋 변경까지 포함한 작업트리 tree 해시를 만든다. 실제 index/object 는 건드리지 않는다.
    rr_tree_hash() {
        local d objs n
        d=$(mktemp -d "${TMPDIR:-/tmp}/aads-rr-tree.XXXXXX" 2>/dev/null) || { rr_miss=tmp_unavailable; return 1; }
        objs=$(cd -- "$rr_top" 2>/dev/null && cd -- "$(git rev-parse --git-path objects 2>/dev/null)" 2>/dev/null && pwd -P)
        [ -n "$objs" ] || { rm -rf "${d:?}"; rr_miss=objects_dir_unknown; return 1; }
        mkdir -p "$d/obj" 2>/dev/null
        git -C "$rr_top" ls-files -z -m -o -d --exclude-standard > "$d/list" 2>/dev/null || { rm -rf "${d:?}"; rr_miss=tree_hash_failed; return 1; }
        n=$(tr -cd '\0' < "$d/list" | wc -c)
        [ "$n" -le 5000 ] || { rm -rf "${d:?}"; rr_miss=tree_too_large; return 1; }
        rr_tree=$(
            { export GIT_INDEX_FILE="$d/index" GIT_OBJECT_DIRECTORY="$d/obj" GIT_ALTERNATE_OBJECT_DIRECTORIES="$objs"
              cd -- "$rr_top" &&
              git read-tree HEAD &&
              { [ "$n" -eq 0 ] || git update-index --add --remove -z --stdin < "$d/list"; } &&
              git write-tree; } 2>/dev/null
        ) || rr_tree=""
        rm -rf "${d:?}" 2>/dev/null
        [ "${#rr_tree}" -ge 40 ] || { rr_miss=tree_hash_failed; return 1; }
        return 0
    }

    rr_compute_key() {
        local project common prefix argh rt f n
        command -v git >/dev/null 2>&1 || { rr_miss=no_git; return 1; }
        command -v sha256sum >/dev/null 2>&1 || { rr_miss=no_sha256sum; return 1; }
        rr_top=$(git rev-parse --show-toplevel 2>/dev/null) || { rr_miss=not_git_worktree; return 1; }
        prefix=$(git rev-parse --show-prefix 2>/dev/null)
        git -C "$rr_top" rev-parse --verify -q HEAD >/dev/null 2>&1 || { rr_miss=no_head; return 1; }
        project=${AADS_HEAVY_PROJECT:-}
        if [ -z "$project" ]; then
            common=$(cd -- "$(git rev-parse --git-common-dir 2>/dev/null)" 2>/dev/null && pwd -P)
            project=$(basename -- "$(dirname -- "$common")")
        fi
        project=${project//[!A-Za-z0-9._-]/_}
        rr_tree_hash || return 1
        argh=$(printf '%s\0' "$name" "$@" | sha256sum | cut -c1-64)
        rt=$( {
            python3 --version 2>&1
            n=$(find_real node) && "$n" --version 2>&1
            for f in "$rr_top"/requirements*.txt "$rr_top/package-lock.json" "$rr_top/poetry.lock" \
                     "$PWD"/requirements*.txt "$PWD/package-lock.json" "$PWD/poetry.lock"; do
                [ -f "$f" ] && printf '%s=%s\n' "${f##*/}" "$(sha256sum < "$f" | cut -c1-64)"
            done
            true
        } 2>/dev/null )
        rr_key=$(printf '%s\0%s\0%s\0%s\0%s' "$project" "$rr_tree" "$prefix" "$argh" "$rt" | sha256sum | cut -c1-64)
        [ "${#rr_key}" -eq 64 ] || { rr_key=""; rr_miss=key_failed; return 1; }
        return 0
    }

    rr_prune() {
        local now v
        now=$(date +%s)
        find "$rr_dir" -maxdepth 1 -type f -name 'R-*' ! -newermt "@$((now - rr_ttl))" -delete 2>/dev/null
        find "$rr_dir" -maxdepth 1 -type f \( -name 'F-*' -o -name '*.tmp.*' \) ! -newermt "@$((now - 600))" -delete 2>/dev/null
        find "$rr_dir" -maxdepth 1 -type d -name 'tmp.*' ! -newermt "@$((now - 21600))" -exec rm -rf {} + 2>/dev/null
        find "$lane/events" -maxdepth 1 -type f -name '.plan-*' ! -newermt "@$((now - 86400))" -delete 2>/dev/null
        for v in $(find "$rr_dir" -maxdepth 1 -type f -name 'L-*' ! -newermt "@$((now - 2 * rr_ttl))" 2>/dev/null); do
            ( flock -n 9 && rm -f -- "${v:?}" ) 9< "$v" 2>/dev/null
        done
        find "$rr_dir" -maxdepth 1 -type f \( -name 'R-*' -o -name 'F-*' \) -printf '%T@ %s %f\n' 2>/dev/null \
            | LC_ALL=C sort -n \
            | awk -v max="$rr_max" '
                { n[NR] = $3; sz[$3] = $2; tot += $2 }
                END {
                    for (i = 1; i <= NR && tot > max; i++) {
                        f = n[i]; if (f in gone) continue
                        print f; gone[f] = 1; tot -= sz[f]
                        s = f
                        if (s ~ /^R-.*\.meta$/) sub(/\.meta$/, ".out", s)
                        else if (s ~ /^R-.*\.out$/) sub(/\.out$/, ".meta", s)
                        else s = ""
                        if (s != "" && (s in sz) && !(s in gone)) { print s; gone[s] = 1; tot -= sz[s] }
                    }
                }' \
            | while IFS= read -r v; do [ -n "$v" ] && rm -f -- "${rr_dir:?}/${v:?}"; done
        return 0
    }

    rr_hit() {
        local m="$rr_dir/R-$rr_key.meta" o="$rr_dir/R-$rr_key.out" k v rc="" ts=""
        [ -f "$m" ] || { rr_miss=no_entry; return 1; }
        while IFS='=' read -r k v; do
            case "$k" in rc) rc=$v ;; ts) ts=$v ;; esac
        done < "$m"
        case "$ts" in ''|*[!0-9]*) rr_miss=entry_invalid; return 1 ;; esac
        if [ "$rc" != 0 ] || [ ! -f "$o" ]; then rm -f "$m" "$o" 2>/dev/null; rr_miss=entry_invalid; return 1; fi
        rr_age=$(( $(date +%s) - ts ))
        if [ "$rr_age" -ge "$rr_ttl" ]; then rm -f "$m" "$o" 2>/dev/null; rr_miss=expired; return 1; fi
        return 0
    }

    rr_serve_hit() {
        emit_raw heavy_lane_result_hit "\"key\":\"${rr_key:0:16}\",\"age_s\":$rr_age,\"ttl_s\":$rr_ttl"
        echo "[aads-result] 동일 입력 결과 재사용: $name (${rr_age}s 전 종료코드 0 — 출력은 마지막 ${rr_tail}B)" >&2
        cat -- "$rr_dir/R-$rr_key.out" 2>/dev/null
        exit 0
    }

    rr_serve_flight() {
        local rc=""
        read -r rc < "$1.rc" 2>/dev/null
        case "$rc" in ''|*[!0-9]*) rc=1 ;; esac
        emit_raw heavy_lane_result_join "\"key\":\"${rr_key:0:16}\",\"outcome\":\"shared\",\"rc\":$rc,\"waited_s\":$2"
        echo "[aads-result] 같은 입력 실행에 합류: $name (대기 ${2}s, 종료코드 $rc)" >&2
        cat -- "$1.out" 2>/dev/null
        exit "$rc"
    }

    rr_become_owner() {
        local tk tmp="$rr_dir/S-$rr_key.tmp.$$"
        rm -f "$rr_dir/S-$rr_key" 2>/dev/null
        tk=$(proc_ticks "$$") || tk=0
        if printf '%s %s\n' "$$" "$tk" > "$tmp" 2>/dev/null && mv -f "$tmp" "$rr_dir/S-$rr_key" 2>/dev/null; then
            rr_my_ticks=$tk
            rr_owner=1
            [ -z "$rr_join_note" ] || rr_miss=$rr_join_note
        else
            rm -f "$tmp" 2>/dev/null
            exec 201>&-
            rr_miss=lease_write_failed
        fi
        rr_emit_miss
        return 0
    }

    rr_flow() {
        local fb start now nolease=0 w
        { mkdir -p "$rr_dir" && [ -w "$rr_dir" ]; } 2>/dev/null || { rr_miss=cache_dir_unwritable; rr_emit_miss; return 0; }
        rr_prune
        start=$(date +%s)
        while :; do
            if rr_hit; then rr_serve_hit; fi
            { exec 201>>"$rr_dir/L-$rr_key"; } 2>/dev/null || { rr_miss=lock_open_failed; rr_emit_miss; return 0; }
            if flock -n 201; then
                if rr_hit; then rr_serve_hit; fi
                rr_become_owner
                return 0
            fi
            if ! rr_read_lease; then
                nolease=$((nolease + 1))
                if [ "$nolease" -ge 25 ]; then rr_miss=lease_missing; rr_emit_miss; return 0; fi
                sleep 0.2
                continue
            fi
            fb="$rr_dir/F-$rr_key-$lp-$lt"
            while :; do
                if [ -f "$fb.rc" ]; then now=$(date +%s); rr_serve_flight "$fb" $((now - start)); fi
                if flock -n 201; then break; fi
                if ! rr_alive "$lp" "$lt"; then
                    sleep 0.3
                    if [ -f "$fb.rc" ]; then now=$(date +%s); rr_serve_flight "$fb" $((now - start)); fi
                    if flock -n 201; then break; fi
                    w="$lp-$lt"
                    if rr_read_lease && [ "$lp-$lt" != "$w" ]; then
                        fb="$rr_dir/F-$rr_key-$lp-$lt"
                        continue
                    fi
                    rm -f "$rr_dir/S-$rr_key" 2>/dev/null
                    rr_miss=lease_owner_dead; rr_emit_miss; return 0
                fi
                now=$(date +%s)
                if [ $((now - start)) -ge "$rr_join_max" ]; then rr_miss=join_timeout; rr_emit_miss; return 0; fi
                sleep "$poll"
            done
            if [ -f "$fb.rc" ]; then now=$(date +%s); rr_serve_flight "$fb" $((now - start)); fi
            if rr_hit; then rr_serve_hit; fi
            rr_join_note=join_owner_gone
            rr_become_owner
            return 0
        done
    }

    # 변경 파일 → 테스트 목록은 기존 scripts/pre_commit_test_map.py 를 그대로 쓴다(새 매핑 없음). 기록만 하고 실행 범위는 줄이지 않는다.
    rr_test_plan() {
        local jid=${AADS_HEAVY_JOB_ID:-nojob} changed mapped t a covered sig mark nc=0 nm=0 ni=0 nd=0 inj="" dfj="" haspath=0
        [ -f "$rr_top/scripts/pre_commit_test_map.py" ] && command -v python3 >/dev/null 2>&1 || return 0
        case "$jid" in ''|*[!A-Za-z0-9_-]*) jid=nojob ;; esac
        changed=$( { git -C "$rr_top" -c core.quotepath=off diff --name-only HEAD; git -C "$rr_top" -c core.quotepath=off ls-files -o --exclude-standard; } 2>/dev/null | LC_ALL=C sort -u | head -2000 )
        [ -n "$changed" ] && nc=$(printf '%s\n' "$changed" | wc -l)
        mapped=$(printf '%s\n' "$changed" | { cd -- "$rr_top" && timeout 20 python3 scripts/pre_commit_test_map.py; } 2>/dev/null | cut -f2 | LC_ALL=C sort -u)
        for a in "$@"; do case "$a" in */*|*.py) haspath=1 ;; esac; done
        for t in $mapped; do
            case "$t" in ''|*[!A-Za-z0-9_./-]*) continue ;; esac
            nm=$((nm + 1))
            covered=0
            if [ "$haspath" = 0 ]; then covered=1; else
                for a in "$@"; do
                    a=${a%%::*}
                    if [ "$a" = "$t" ]; then covered=1; break; fi
                    case "$a" in */|tests|tests/*) case "$t" in "${a%/}"/*) covered=1; break ;; esac ;; esac
                done
            fi
            if [ "$covered" = 1 ]; then
                ni=$((ni + 1)); [ "$ni" -gt 40 ] || inj="${inj:+$inj,}\"$t\""
            else
                nd=$((nd + 1)); [ "$nd" -gt 40 ] || dfj="${dfj:+$dfj,}\"$t\""
            fi
        done
        sig=$(printf '%s\n%s\n' "$changed" "$*" | sha256sum | cut -c1-16)
        mark="$lane/events/.plan-$jid"
        mkdir -p "$lane/events" 2>/dev/null || return 0
        [ "$(cat "$mark" 2>/dev/null)" = "$sig" ] && return 0
        printf '%s' "$sig" > "$mark" 2>/dev/null
        emit_raw heavy_lane_test_plan "\"changed_files\":$nc,\"mapped_tests\":$nm,\"in_command_count\":$ni,\"deferred_count\":$nd,\"in_command\":[$inj],\"deferred\":[$dfj],\"full_validation_at_release\":\"kept\""
        return 0
    }

    rr_unlease() {
        rm -f "$rr_dir/S-$rr_key" 2>/dev/null
        return 0
    }

    # 소유자: 명령을 자식으로 돌리며 출력 꼬리(최대 64KB)를 잡는다. 종료코드 0 이고 트리가 그대로일 때만 저장한다.
    rr_run_owner() {
        local t="" child tp p1 p2 rc fb ts tree0 sz
        t=$(mktemp -d "$rr_dir/tmp.XXXXXX" 2>/dev/null) || t=""
        if [ -z "$t" ] || ! mkfifo "$t/o" "$t/e" "$t/t" 2>/dev/null || ! { exec 9<>"$t/t"; } 2>/dev/null; then
            [ -z "$t" ] || rm -rf "${t:?}" 2>/dev/null
            rr_unlease; exec 201>&-
            rr_miss=capture_unavailable; rr_owner=0; rr_emit_miss
            exec "$real" "$@"
        fi
        # fd 9 는 꼬리 FIFO 의 자리표시 writer 다. 두 tee 가 모두 열기 전에 한쪽이 먼저 끝나 tail 이 EOF 를 보는 경쟁을 막는다.
        tail -c "$rr_tail" < "$t/t" > "$t/tail" 9>&- 200>&- 201>&- &
        tp=$!
        tee "$t/t" < "$t/o" 9>&- 200>&- 201>&- &
        p1=$!
        tee "$t/t" < "$t/e" >&2 9>&- 200>&- 201>&- &
        p2=$!
        "$real" "$@" <&0 > "$t/o" 2> "$t/e" 9>&- 201>&- &
        child=$!
        rr_child=$child
        trap 'rr_interrupted=1; kill -TERM "$rr_child" 2>/dev/null' TERM INT HUP
        wait "$child"; rc=$?
        while [ "$rr_interrupted" = 1 ] && kill -0 "$child" 2>/dev/null; do wait "$child"; rc=$?; done
        wait "$p1" "$p2" 2>/dev/null
        exec 9>&-
        wait "$tp" 2>/dev/null
        trap - TERM INT HUP
        if [ "$rr_interrupted" = 1 ]; then
            rm -rf "${t:?}" 2>/dev/null; rr_unlease
            emit_raw heavy_lane_result_not_stored "\"key\":\"${rr_key:0:16}\",\"reason\":\"interrupted\",\"rc\":$rc"
            exit "$rc"
        fi
        fb="$rr_dir/F-$rr_key-$$-$rr_my_ticks"
        sz=$(wc -c < "$t/tail" 2>/dev/null); case "$sz" in ''|*[!0-9]*) sz=0 ;; esac
        if [ "$rc" = 0 ]; then
            tree0=$rr_tree
            if rr_tree_hash && [ "$rr_tree" = "$tree0" ]; then
                ts=$(date +%s)
                if cp -- "$t/tail" "$rr_dir/R-$rr_key.out.tmp.$$" 2>/dev/null \
                   && mv -f "$rr_dir/R-$rr_key.out.tmp.$$" "$rr_dir/R-$rr_key.out" 2>/dev/null \
                   && printf 'rc=0\nts=%s\ncmd=%s\nbytes=%s\ntree=%s\n' "$ts" "$name" "$sz" "$tree0" > "$rr_dir/R-$rr_key.meta.tmp.$$" 2>/dev/null \
                   && mv -f "$rr_dir/R-$rr_key.meta.tmp.$$" "$rr_dir/R-$rr_key.meta" 2>/dev/null; then
                    emit_raw heavy_lane_result_stored "\"key\":\"${rr_key:0:16}\",\"bytes\":$sz,\"ttl_s\":$rr_ttl"
                else
                    rm -f "$rr_dir/R-$rr_key.out.tmp.$$" "$rr_dir/R-$rr_key.meta.tmp.$$" "$rr_dir/R-$rr_key.out" "$rr_dir/R-$rr_key.meta" 2>/dev/null
                    emit_raw heavy_lane_result_not_stored "\"key\":\"${rr_key:0:16}\",\"reason\":\"store_failed\",\"rc\":0"
                fi
            else
                emit_raw heavy_lane_result_not_stored "\"key\":\"${rr_key:0:16}\",\"reason\":\"tree_changed_during_run\",\"rc\":0"
            fi
        else
            emit_raw heavy_lane_result_not_stored "\"key\":\"${rr_key:0:16}\",\"reason\":\"nonzero_exit\",\"rc\":$rc"
        fi
        if cp -- "$t/tail" "$fb.out.tmp.$$" 2>/dev/null && mv -f "$fb.out.tmp.$$" "$fb.out" 2>/dev/null \
           && printf '%s\n' "$rc" > "$fb.rc.tmp.$$" 2>/dev/null && mv -f "$fb.rc.tmp.$$" "$fb.rc" 2>/dev/null; then :; else
            rm -f "$fb.out.tmp.$$" "$fb.rc.tmp.$$" "$fb.out" "$fb.rc" 2>/dev/null
        fi
        rm -rf "${t:?}" 2>/dev/null
        rr_unlease
        rr_prune
        exit "$rc"
    }

    if [ -e "$lane/reuse" ] && [ "${RUNNER_RESULT_REUSE:-1}" != 0 ] && reusable "$@"; then
        if rr_compute_key "$@"; then
            rr_test_plan "$@"
            rr_flow
        else
            rr_emit_miss
        fi
    fi

    held=""; start=$(date +%s); last_evt=-1; waited=0
    while :; do
        if try_acquire; then break; fi
        now=$(date +%s); waited=$((now - start))
        if [ "$waited" -ge "$max" ]; then
            emit heavy_lane_wait_timeout "$waited"
            echo "[aads-heavy] $name: ${waited}s 대기 후에도 heavy 슬롯을 못 잡아 슬롯 없이 실행합니다(대기 상한 ${max}s)" >&2
            held=bypass
            break
        fi
        if [ "$last_evt" -lt 0 ] || [ $((now - last_evt)) -ge "$evt" ]; then
            emit heavy_lane_wait "$waited"
            last_evt=$now
        fi
        sleep "$poll"
    done
    if [ "$held" != bypass ] && [ "$last_evt" -ge 0 ]; then
        emit heavy_lane_acquired "$(( $(date +%s) - start ))"
    fi
    export AADS_HEAVY_HELD="$held"
    if [ "$rr_owner" = 1 ]; then rr_run_owner "$@"; fi
    exec "$real" "$@"
EOF_AADS_HEAVY_SHIM
    } > "$tmp" 2>/dev/null || { rm -f "$tmp" 2>/dev/null; return 1; }
    if ! cmp -s "$tmp" "$core" 2>/dev/null; then
        chmod 755 "$tmp" 2>/dev/null && mv -f "$tmp" "$core" 2>/dev/null || { rm -f "$tmp" 2>/dev/null; return 1; }
    else
        rm -f "$tmp" 2>/dev/null || true
    fi
    for n in pytest py.test python python3 python3.11 npm npx node tsc next bash; do
        [[ "$(readlink "$bin/$n" 2>/dev/null)" == ".aads-heavy-shim" ]] || ln -sfn .aads-heavy-shim "$bin/$n" 2>/dev/null || return 1
    done
    return 0
}

# 작업(run_job 서브셸)이 시작될 때 호출한다. 정책에 heavy 슬롯이 있을 때만 PATH 앞에 shim 을 둔다 —
# 정책이 없으면 PATH·환경이 한 글자도 바뀌지 않는다. 인자: instruction job_id [project]
runner_heavy_job_env() {
    local instruction="${1:-}" job_id="${2:-}" project_name="${3:-}"
    [[ -r "$RUNNER_HEAVY_DIR/policy" && -x "$RUNNER_HEAVY_DIR/bin/.aads-heavy-shim" ]] || return 0
    export AADS_HEAVY_LANE_DIR="$RUNNER_HEAVY_DIR"
    export AADS_HEAVY_JOB_ID="$job_id"
    if [[ "$project_name" =~ ^[A-Za-z0-9._-]+$ ]]; then export AADS_HEAVY_PROJECT="$project_name"; else unset AADS_HEAVY_PROJECT; fi
    if [[ "$instruction" =~ (^|[[:space:]])PRIORITY:[[:space:]]*P[01]([^0-9]|$) ]]; then
        export AADS_HEAVY_URGENT=1
    else
        export AADS_HEAVY_URGENT=0
    fi
    unset AADS_HEAVY_HELD
    if [[ "${RUNNER_MARKET_HOURS_GATE:-0}" == "1" ]]; then
        if runner_market_hours_is_urgent "$instruction"; then export AADS_MARKET_URGENT=1; else export AADS_MARKET_URGENT=0; fi
    fi
    [[ ":$PATH:" == ":$RUNNER_HEAVY_DIR/bin:"* ]] || export PATH="$RUNNER_HEAVY_DIR/bin:$PATH"
    return 0
}

# 대기 중 CPU 맥락: aads-cpu snapshot 의 신선도·cpu.valid 와 러너 cgroup cpu.pressure.
# invalid/unavailable 은 여유로 간주하지도, 차단 근거로 쓰지도 않는다 — 기록만 한다.
runner_cpu_context_json() {
    timeout 20 python3 - "${AADS_CPU_BIN:-aads-cpu}" 2>/dev/null <<'PY_CPU_CONTEXT' || printf '{"snapshot_status":"unavailable","cpu_valid":null,"source":"aads-cpu"}'
import json, subprocess, sys
out = {"snapshot_status": "unavailable", "snapshot_age_s": None, "cpu_valid": None, "source": "aads-cpu"}
try:
    p = subprocess.run([sys.argv[1], "snapshot"], capture_output=True, text=True, timeout=10)
    d = json.loads(p.stdout)
    s = d.get("sample") or {}
    out["snapshot_status"] = d.get("status", "unknown")
    out["snapshot_age_s"] = d.get("sample_age_s")
    out["cpu_valid"] = (s.get("cpu") or {}).get("valid")
    out["host_psi_cpu_some_avg10"] = ((s.get("psi") or {}).get("cpu") or {}).get("some", {}).get("avg10")
except Exception as e:
    out["error"] = type(e).__name__
try:
    cg = ""
    for line in open("/proc/self/cgroup"):
        if line.startswith("0::"):
            cg = line[3:].strip()
    vals = {}
    for line in open("/sys/fs/cgroup" + cg + "/cpu.pressure"):
        parts = line.split()
        for kv in parts[1:]:
            k, v = kv.split("=")
            if k in ("avg10", "avg60"):
                vals[parts[0] + "_" + k] = float(v)
    out["runner_cgroup"] = cg
    out["runner_cpu_pressure"] = vals
except Exception:
    out["runner_cpu_pressure"] = None
print(json.dumps(out))
PY_CPU_CONTEXT
    return 0
}

# shim 이 남긴 대기 이벤트(events/<job_id>.jsonl, 줄 형식: 이벤트명<TAB>JSON)를 runner event 로 옮긴다.
# 매 사이클 호출 — 파일이 없으면 디렉터리 존재 확인 한 번으로 끝난다.
runner_heavy_flush_events() {
    local dir="$RUNNER_HEAVY_DIR/events" f jid tmp line ev meta body cpu=""
    [[ -d "$dir" ]] || return 0
    for f in "$dir"/*.jsonl; do
        [[ -f "$f" ]] || continue
        jid="${f##*/}"; jid="${jid%.jsonl}"
        tmp="${f}.flush.$$"
        mv -f "$f" "$tmp" 2>/dev/null || continue
        [[ -n "$cpu" ]] || cpu=$(runner_cpu_context_json)
        while IFS= read -r line || [[ -n "$line" ]]; do
            ev="${line%%$'\t'*}"; meta="${line#*$'\t'}"
            [[ "$ev" =~ ^heavy_lane_[a-z_]+$ && "$meta" == \{*\} ]] || continue
            body="${meta%\}}"
            meta="${body},\"runner_host\":\"$(_receipt_json_str "${RUNNER_HOST_NAME:-}" 80)\",\"cpu_context\":${cpu}"
            meta+="}"
            if [[ "$ev" == "heavy_lane_wait_timeout" ]]; then
                log "  HEAVY_LANE_WAIT_TIMEOUT job=${jid} — 대기 상한 후 슬롯 없이 실행"
            elif [[ "$ev" == heavy_lane_market_hours_* ]]; then
                log "  MARKET_HOURS_DEFERRED job=${jid} event=${ev} — 장중 입장 제한으로 heavy 명령 대기"
            else
                log "  HEAVY_LANE job=${jid} event=${ev}"
            fi
            record_runner_event "$jid" "$ev" "" "" "" "" "" "" "$meta"
        done < "$tmp"
        rm -f "$tmp" 2>/dev/null || true
    done
    return 0
}

# R-001 (2026-10-08 개정): 작업 결과를 핸드오버 DB 에 upsert 하고 같은 entry_key 를 다시 읽어 확인한다.
# 쓰기는 app.services.handover_store(scripts/runner_handover_write.py)를 그대로 쓴다 — 새 쓰기 경로 없음.
# app/ 이 없는 원격 러너(contabo14 등)는 헬퍼가 POST $AADS_API_URL/api/v1/handovers 로 폴백한다 —
# 인증은 러너 EnvironmentFile 의 AADS_HANDOVER_WRITE_KEY(x-handover-key, 이 POST 하나만 허용·관리자 권한 없음)를 먼저,
# 없으면 AADS_MONITOR_KEY(x-monitor-key). 둘 다 없으면 reason=http_fallback_unconfigured. 키 값은 로그·이벤트에 남기지 않는다.
# 실패해도 작업을 실패시키지 않는다(보수적 단계): runner_event(handover_db_write_failed)와
# review_feedback 의 "핸드오버 DB 미기록" 표시만 남긴다. 끄는 법: RUNNER_HANDOVER_DB_WRITE=0
runner_handover_record() {
    local job_id="$1" stage="${2:-awaiting_approval}"
    [[ "${RUNNER_HANDOVER_DB_WRITE:-1}" == "1" ]] || return 0
    [[ "$job_id" =~ ^runner-[0-9a-zA-Z_-]+$ ]] || return 0
    local helper repo_root payload="" out="" rc=0 last="" reason=""
    helper="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/runner_handover_write.py"
    repo_root="$(dirname "$(dirname "$helper")")"
    payload=$(db_exec "SELECT json_build_object('tenant_id', tenant_id, 'project', project, 'job_id', job_id,
                              'stage', $(sql_escape "$stage")::text,
                              'job', json_build_object('instruction', left(COALESCE(instruction,''), 4000),
                                  'commit_hash', commit_hash, 'status', status,
                                  'review_verdict', review_verdict, 'review_score', review_score,
                                  'result_output', left(COALESCE(result_output,''), 6000),
                                  'changed_files', COALESCE(actual_changed_files, '[]'::jsonb)))::text
                       FROM pipeline_jobs WHERE job_id='${job_id}';" 2>/dev/null) || payload=""
    if [[ -z "${payload//[[:space:]]/}" ]]; then
        reason="job_row_unavailable"
    elif [[ ! -f "$helper" ]]; then
        reason="helper_missing"
    elif [[ "$DB_MODE" == "docker" ]]; then
        local container=""
        container=$(docker ps --format '{{.Names}}' 2>/dev/null | grep -E '^aads-server(-blue|-green)?$' | head -1) || container=""
        if [[ -z "$container" ]]; then
            reason="aads_server_container_not_found"
        else
            out=$(printf '%s' "$payload" | timeout 60 docker exec -i -w /app "$container" python3 -c "$(cat "$helper")" 2>&1) || rc=$?
        fi
    else
        out=$(cd "$repo_root" && printf '%s' "$payload" | AADS_API_URL="$AADS_API_URL" PGHOST="$PGHOST" PGPORT="${PGPORT:-5432}" PGUSER="$PGUSER" PGPASSWORD="$PGPASSWORD" PGDATABASE="$PGDATABASE" timeout 60 python3 "$helper" 2>&1) || rc=$?
    fi
    if [[ -z "$reason" ]]; then
        last=$(printf '%s\n' "$out" | sed '/^[[:space:]]*$/d' | tail -n1)
        if [[ "$rc" -eq 0 && "$last" == *'"ok": true'* ]]; then
            local revision=""
            revision=$(printf '%s' "$last" | sed -n 's/.*"revision": \([0-9][0-9]*\).*/\1/p')
            log "  HANDOVER_DB_WRITTEN job=$job_id stage=$stage entry_key=runner:${job_id} revision=${revision:-?}"
            record_runner_event "$job_id" "handover_db_written" "info" "" "" "" "" "" "{\"stage\":\"${stage}\",\"entry_key\":\"runner:${job_id}\",\"revision\":${revision:-0}}" >/dev/null 2>&1 || true
            return 0
        fi
        reason=$(printf '%s' "${last:-rc=${rc}}" | tr -d '"\\\n\r' | head -c 200)
    fi
    log "  HANDOVER_DB_WRITE_FAILED job=$job_id stage=$stage reason=${reason} — 작업은 계속"
    record_runner_event "$job_id" "handover_db_write_failed" "info" "" "" "" "" "" "{\"stage\":\"${stage}\",\"entry_key\":\"runner:${job_id}\",\"reason\":\"$(printf '%s' "$reason" | tr -d '"\\' | head -c 200)\"}" >/dev/null 2>&1 || true
    db_update "UPDATE pipeline_jobs SET review_feedback=COALESCE(review_feedback,'') || E'\n' || $(sql_escape "[Runner] 핸드오버 DB 미기록 (stage=${stage}): ${reason}"), updated_at=NOW() WHERE job_id='${job_id}';" >/dev/null 2>&1 || true
    return 0
}

runner_job_touch() {
    local _jid="$1"
    [[ "$_jid" =~ ^[A-Za-z0-9_-]+$ ]] || return 0
    db_update "UPDATE pipeline_jobs SET updated_at=NOW() WHERE job_id='${_jid}' AND status='running';" || true
}

# CLI 가 도는 동안 updated_at 이 멈추면 stuck 복구(60분)가 살아 있는 작업을 회수한다
# (runner.stale_recovered_kills_live_worker, 2026-10-07). CLI 와 이 함수의 소유 셸
# 어느 쪽이든 죽으면 스스로 끝난다 — 고아 루프를 남기지 않는다(R-BG).
# RUNNER_CLI_HEARTBEAT_SEC: 갱신 간격(초, 기본 300). 0 이면 끈다.
_cli_heartbeat_loop() {
    local _jid="$1" _cli_pid="$2" _owner_pid="$3" _interval="${RUNNER_CLI_HEARTBEAT_SEC:-300}" _waited=0
    [[ "$_interval" =~ ^[1-9][0-9]*$ ]] || _interval=300
    while kill -0 "$_cli_pid" 2>/dev/null && kill -0 "$_owner_pid" 2>/dev/null; do
        sleep 1
        _waited=$((_waited + 1))
        if (( _waited >= _interval )); then
            _waited=0
            runner_job_touch "$_jid"
        fi
    done
}

wait_runner_cli_process() {
    local job_id="$1" pid="$2" output_file="$3" err_file="$4" model="$5" actual_model="$6" size="$7"
    local attempt_no="$8" total_attempts="$9" cycle_num="${10}" runner_kind="${11}" started_ms="${12}" retry_no="${13:-0}"
    local first_stdout_ms="" first_stderr_ms="" now_ms elapsed_ms proc_stat hb_pid="" owner_pid="$BASHPID"

    if [[ "${RUNNER_CLI_HEARTBEAT_SEC:-300}" != "0" ]]; then
        # BASHPID 를 인자로 직접 넘기면 & 가 만든 자식 안에서 전개되어 자기 PID 가 된다.
        _cli_heartbeat_loop "$job_id" "$pid" "$owner_pid" &
        hb_pid=$!
    fi

    local cw_pid="" cw_marker="${output_file}.cancel_fired"
    RUNNER_CANCEL_LATCH=""
    rm -f "$cw_marker" 2>/dev/null || true
    if [[ "${RUNNER_CANCEL_POLL_SEC:-15}" != "0" ]]; then
        _cli_cancel_watch_loop "$job_id" "$pid" "$owner_pid" "$cw_marker" &
        cw_pid=$!
    fi

    while true; do
        proc_stat=$(ps -p "$pid" -o stat= 2>/dev/null || true)
        [[ -z "$proc_stat" || "$proc_stat" == *Z* ]] && break
        if [[ -z "$first_stdout_ms" && -s "$output_file" ]]; then
            now_ms=$(date +%s%3N 2>/dev/null || date +%s000)
            elapsed_ms=$((now_ms - started_ms))
            first_stdout_ms="$elapsed_ms"
            record_runner_event "$job_id" "cli_first_stdout" "running" "claude_code_work" "$model" "$actual_model" "$size" "$elapsed_ms" "{\"attempt\":${attempt_no},\"total_attempts\":${total_attempts},\"cycle\":${cycle_num},\"runner_kind\":\"${runner_kind}\",\"pid\":${pid},\"retry\":${retry_no}}"
        fi
        if [[ -z "$first_stderr_ms" && -s "$err_file" ]]; then
            now_ms=$(date +%s%3N 2>/dev/null || date +%s000)
            elapsed_ms=$((now_ms - started_ms))
            first_stderr_ms="$elapsed_ms"
            record_runner_event "$job_id" "cli_first_stderr" "running" "claude_code_work" "$model" "$actual_model" "$size" "$elapsed_ms" "{\"attempt\":${attempt_no},\"total_attempts\":${total_attempts},\"cycle\":${cycle_num},\"runner_kind\":\"${runner_kind}\",\"pid\":${pid},\"retry\":${retry_no}}"
        fi
        sleep 1
    done

    if [[ -n "$hb_pid" ]]; then
        kill "$hb_pid" 2>/dev/null || true
        wait "$hb_pid" 2>/dev/null || true
    fi
    if [[ -n "$cw_pid" ]]; then
        if [[ ! -e "$cw_marker" ]]; then
            kill "$cw_pid" 2>/dev/null || true
        fi
        # 발화했다면 SIGKILL 단계(grace 한도)까지 끝내고 나온다.
        wait "$cw_pid" 2>/dev/null || true
        # 감시자가 취소를 확인해 모델을 죽였다면 그 사실을 래치로 남긴다. 호출부의 다음 DB 조회가
        # 실패해도(빈 값) 취소가 풀리지 않는다 — 종료 코드만으로는 취소와 일반 실패를 구분할 수 없다.
        if [[ -e "$cw_marker" ]]; then
            RUNNER_CANCEL_LATCH=$(head -n1 "$cw_marker" 2>/dev/null | tr -d '[:space:]')
            RUNNER_CANCEL_LATCH="${RUNNER_CANCEL_LATCH:-cancelled}"
        fi
        rm -f "$cw_marker" 2>/dev/null || true
    fi

    if [[ -z "$first_stdout_ms" && -s "$output_file" ]]; then
        now_ms=$(date +%s%3N 2>/dev/null || date +%s000)
        elapsed_ms=$((now_ms - started_ms))
        record_runner_event "$job_id" "cli_first_stdout" "running" "claude_code_work" "$model" "$actual_model" "$size" "$elapsed_ms" "{\"attempt\":${attempt_no},\"total_attempts\":${total_attempts},\"cycle\":${cycle_num},\"runner_kind\":\"${runner_kind}\",\"pid\":${pid},\"retry\":${retry_no},\"captured_after_exit\":true}"
    fi
    if [[ -z "$first_stderr_ms" && -s "$err_file" ]]; then
        now_ms=$(date +%s%3N 2>/dev/null || date +%s000)
        elapsed_ms=$((now_ms - started_ms))
        record_runner_event "$job_id" "cli_first_stderr" "running" "claude_code_work" "$model" "$actual_model" "$size" "$elapsed_ms" "{\"attempt\":${attempt_no},\"total_attempts\":${total_attempts},\"cycle\":${cycle_num},\"runner_kind\":\"${runner_kind}\",\"pid\":${pid},\"retry\":${retry_no},\"captured_after_exit\":true}"
    fi

    wait "$pid"
}

get_job_status() {
    local _job_id="$1"
    [[ -z "$_job_id" ]] && { echo ""; return 0; }
    local _output="" _line="" _status="" _row_count=0
    # Capture stdout and db_exec's exit status together. Partial output from a
    # failed query must never be interpreted as a current job status.
    if ! _output=$(db_exec "SELECT status FROM pipeline_jobs WHERE job_id='${_job_id}' LIMIT 1;" 2>/dev/null); then
        printf '\n'
        return 0
    fi
    while IFS= read -r _line || [[ -n "$_line" ]]; do
        # PostgreSQL's CLI may emit CRLF. Strip only spaces, tabs and CR at
        # the row edges; internal whitespace remains significant.
        while [[ "$_line" == ' '* || "$_line" == $'\t'* || "$_line" == $'\r'* ]]; do
            _line="${_line:1}"
        done
        while [[ "$_line" == *' ' || "$_line" == *$'\t' || "$_line" == *$'\r' ]]; do
            _line="${_line:0:${#_line}-1}"
        done
        [[ -z "$_line" ]] && continue
        case "$_line" in
            queued|claimed|running|awaiting_approval|approved|deploying|rolling_back|review_hold|rejected|rejected_done|completed|done|error|cancelled) ;;
            # db_exec callers can emit phase/event diagnostics on stdout.
            # They are not job status rows and must not hide one valid row.
            *) continue ;;
        esac
        _row_count=$((_row_count + 1))
        _status="$_line"
    done <<< "$_output"
    [[ "$_row_count" -eq 1 ]] && printf '%s\n' "$_status" || printf '\n'
}

# ── 원격 종료 자기 감시 BEGIN (AADS-RUNNER-REMOTE-TERMINATE-CANCEL-POLL-20261013) ──
# 원격 러너(contabo14 등)는 terminate_task 가 PID 를 죽일 수 없다. DB 를 error 로 바꿔도
# 래퍼가 살아남아 claude 가 죽자 codex 로 폴백해 작업을 다시 시작했다(runner-9b415884).
# 그래서 러너가 스스로 상태를 보고 끝난다. SSH kill 에 의존하지 않는다.
# 판정 규칙: 상태를 읽었고(빈 값 아님) running 이 아닐 때만 취소다.
# DB 조회 실패(빈 문자열)는 취소가 아니다 — 일시적 DB 장애로 정상 작업을 죽이지 않는다.
# 조회는 시간 제한을 둔다(_get_job_status_bounded) — 멈춘 DB 연결이 감시와 MAX_RUNTIME 상한 확인을 같이 멈추게 하면 안 된다.
job_cancelled_status() {
    local _st
    _st=$(_get_job_status_bounded "$1")
    [[ -n "$_st" && "$_st" != "running" ]] || return 1
    printf '%s' "$_st"
}

_get_job_status_bounded() {
    local _jid="$1" _limit="${RUNNER_CANCEL_QUERY_TIMEOUT_SEC:-10}" _tmp _qpid _deadline _out=""
    [[ "$_limit" =~ ^[1-9][0-9]*$ ]] || _limit=10
    _tmp=$(mktemp "${TMPDIR:-/tmp}/runner_jobstatus.XXXXXX" 2>/dev/null) || { echo ""; return 0; }
    ( get_job_status "$_jid" ) > "$_tmp" 2>/dev/null &
    _qpid=$!
    _deadline=$((SECONDS + _limit))
    while kill -0 "$_qpid" 2>/dev/null; do
        if (( SECONDS >= _deadline )); then
            _runner_kill_tree "$_qpid" 1
            wait "$_qpid" 2>/dev/null || true
            rm -f "$_tmp" 2>/dev/null || true
            echo ""
            return 0
        fi
        sleep 0.2
    done
    wait "$_qpid" 2>/dev/null || true
    _out=$(head -n1 "$_tmp" 2>/dev/null | tr -d '[:space:]')
    rm -f "$_tmp" 2>/dev/null || true
    echo "$_out"
}

_runner_pid_running() {
    local _s
    _s=$(ps -p "$1" -o stat= 2>/dev/null) || return 1
    [[ -n "$_s" && "$_s" != *Z* ]]
}

# 루트 PID 와 모든 후손 PID (timeout → claude/codex → 하위 pytest 까지). setsid 로 갈라진 자식도 PPID 로 잡는다.
_runner_process_tree() {
    ps -eo pid=,ppid= 2>/dev/null | awk -v root="$1" '
        { kids[$2] = kids[$2] " " $1 }
        END {
            n = 1; q[1] = root; seen[root] = 1
            for (i = 1; i <= n; i++) {
                print q[i]
                c = split(kids[q[i]], a, " ")
                for (j = 1; j <= c; j++) if (!(a[j] in seen)) { seen[a[j]] = 1; q[++n] = a[j] }
            }
        }'
}

# SIGTERM → grace 초 대기 → 남은 것에 SIGKILL. 루트가 먼저 죽어 고아가 된 후손도 처음 잡은 목록으로 끝까지 쫓는다.
_runner_kill_tree() {
    local root="$1" grace="${2:-10}" pids p alive waited=0
    [[ "$root" =~ ^[0-9]+$ ]] && (( root > 1 )) || return 0
    pids=$(_runner_process_tree "$root")
    for p in $pids; do kill -TERM "$p" 2>/dev/null || true; done
    while (( waited < grace )); do
        alive=0
        for p in $pids; do _runner_pid_running "$p" && { alive=1; break; }; done
        (( alive == 0 )) && return 0
        sleep 1
        waited=$((waited + 1))
    done
    pids="$pids $(_runner_process_tree "$root")"
    for p in $pids; do
        _runner_pid_running "$p" && kill -KILL "$p" 2>/dev/null || true
    done
    return 0
}

# 모델 프로세스가 도는 동안 상태를 본다. 모델이 끝나거나 소유 셸이 죽거나 상한(MAX_RUNTIME+120s)을 넘으면 스스로 끝난다(R-BG).
# 발화하면 marker 파일을 먼저 만든다 — 소유 쪽이 SIGKILL 단계가 끝날 때까지 기다리게 하기 위함이다.
_cli_cancel_watch_loop() {
    local _jid="$1" _cli_pid="$2" _owner_pid="$3" _marker="$4"
    local _interval="${RUNNER_CANCEL_POLL_SEC:-15}" _grace="${RUNNER_CANCEL_KILL_GRACE_SEC:-10}"
    local _limit=$(( ${MAX_RUNTIME:-7200} + 120 )) _waited=0 _started=$SECONDS _st
    [[ "$_interval" =~ ^[1-9][0-9]*$ ]] || _interval=15
    [[ "$_grace" =~ ^[0-9]+$ ]] || _grace=10
    while kill -0 "$_cli_pid" 2>/dev/null && kill -0 "$_owner_pid" 2>/dev/null; do
        sleep 1
        _waited=$((_waited + 1))
        (( SECONDS - _started >= _limit )) && return 0
        (( _waited >= _interval )) || continue
        _waited=0
        if _st=$(job_cancelled_status "$_jid"); then
            printf '%s' "$_st" > "$_marker" 2>/dev/null || true
            log "  CANCEL_WATCH_FIRED job=$_jid status=$_st pid=$_cli_pid — SIGTERM → ${_grace}s → SIGKILL"
            _runner_kill_tree "$_cli_pid" "$_grace"
            return 0
        fi
    done
}

# 모델 시도 사이의 취소 확인. 취소면 0 을 돌려주고(호출부가 return 1), 작업 폴더는 시작 전 거부 경로와 같은 규칙으로 회수한다.
_cancel_abort_if_terminal() {
    local job_id="$1" project="$2" parallel_group="${3:-}" _cur="${RUNNER_CANCEL_LATCH:-}"
    [[ -n "$_cur" ]] || _cur=$(job_cancelled_status "$job_id") || return 1
    RUNNER_CANCEL_LATCH=""
    _abort_job_terminal_before_work "$job_id" "$project" "$parallel_group" "CANCELLED_BY_STATUS" "cancelled_by_status" "$_cur"
    rm -f "${ARTIFACT_DIR:-/nonexistent}/.litellm_instr_${job_id}.txt" \
          "/root/aads/aads-server/app/data/.litellm_instr_${job_id}.txt" \
          "/root/aads/aads-server/scripts/.litellm_instr_${job_id}.txt" 2>/dev/null || true
    return 0
}
# ── 원격 종료 자기 감시 END ──

# DB에서 size별 모델 우선순위 조회 (CEO 대시보드 runner_model_config 연동)
get_db_model_cycle() {
    local size="$1"
    local result
    result=$(db_exec "WITH candidates AS (
        SELECT 0 AS group_order, m.value, m.ord
        FROM runner_model_config c,
             jsonb_array_elements_text(c.models) WITH ORDINALITY m(value, ord)
        WHERE c.size='${size}'
        UNION ALL
        SELECT 1 AS group_order, m.value, m.ord
        FROM runner_model_config c,
             jsonb_array_elements_text(c.models) WITH ORDINALITY m(value, ord)
        WHERE c.size='AI_REVIEW'
          AND '${size}' <> 'AI_REVIEW'
        UNION ALL
        SELECT 2 AS group_order,
               CASE
                 WHEN provider IN ('codex','openai') AND model_id LIKE 'gpt-%' THEN 'codex:' || model_id
                 WHEN provider = 'anthropic' THEN model_id
                 WHEN provider IN ('gemini','google','deepseek','kimi','minimax','qwen','groq','openrouter','litellm') THEN 'litellm:' || model_id
                 WHEN position(':' in model_id) > 0 THEN model_id
                 ELSE provider || ':' || model_id
               END AS value,
               row_number() OVER (PARTITION BY route_key ORDER BY is_default DESC, display_order ASC, provider ASC, model_id ASC) AS ord
        FROM model_routing_preferences mrp
        -- 일반 chat llm 라우트에는 PC/Vision 등 코드 러너와 호환되지 않는
        -- 모델도 포함된다. 러너는 검증된 runner_llm 라우트만 폴백한다.
        WHERE mrp.route_key = 'runner_llm'
          AND mrp.is_enabled = TRUE
          -- codex 실행 가드: codex 로 해석되는 행은 llm_models is_executable=TRUE 만 통과.
          -- Python 대응: app/services/pipeline_runner_service.py 의 codex_executable 가드
          -- (Python 은 provider=openai 만, 여기선 codex 로 해석되는 codex/openai 전체 — 실행 경로가 같은 codex CLI 이므로).
          -- group_order 0/1 (CEO 지정 runner_model_config) 에는 걸지 않는다.
          AND (
            NOT (mrp.provider IN ('codex','openai') AND mrp.model_id LIKE 'gpt-%')
            OR EXISTS (
              SELECT 1 FROM llm_models lm
              WHERE lm.provider = 'codex'
                AND lm.model_id = mrp.model_id
                AND lm.is_executable = TRUE
            )
          )
    ), ranked AS (
        SELECT value, MIN(group_order * 1000 + ord) AS rank
        FROM candidates
        WHERE COALESCE(value, '') <> ''
        GROUP BY value
    )
    SELECT value FROM ranked ORDER BY rank;" 2>/dev/null) || return 1
    [[ -z "$result" ]] && return 1
    while IFS= read -r model; do
        normalize_runner_model "$model"
    done <<< "$result"
}

append_model_for_attempts() {
    local model
    model=$(normalize_runner_model "${1:-}")
    [[ -z "$model" || "$model" == "auto" ]] && return 0
    # Anthropic CLI can use two OAuth slots. Codex/LiteLLM do not benefit from
    # duplicate same-model attempts, so keep them single-pass for faster fallback.
    local max_attempts=1 current_count=0 existing
    if [[ "$model" == claude-* ]]; then
        max_attempts=2
    fi
    for existing in "${MODEL_CYCLE[@]:-}"; do
        [[ "$existing" == "$model" ]] && current_count=$((current_count + 1))
    done
    while [[ $current_count -lt $max_attempts ]]; do
        MODEL_CYCLE+=("$model")
        current_count=$((current_count + 1))
    done
}

dedupe_model_cycle_for_attempt_caps() {
    local original=("${MODEL_CYCLE[@]:-}")
    MODEL_CYCLE=()
    local model max_attempts current_count existing
    for model in "${original[@]}"; do
        model=$(normalize_runner_model "$model")
        [[ -z "$model" || "$model" == "auto" ]] && continue
        max_attempts=1
        if [[ "$model" == claude-* ]]; then
            max_attempts=2
        fi
        current_count=0
        for existing in "${MODEL_CYCLE[@]:-}"; do
            [[ "$existing" == "$model" ]] && current_count=$((current_count + 1))
        done
        [[ $current_count -lt $max_attempts ]] && MODEL_CYCLE+=("$model")
    done
}

normalize_runner_model() {
    local model="${1:-}"
    case "$model" in
        antigravity:*)
            echo "$model"
            ;;
        # Antigravity(agy) 모델 id 는 정확 일치로만 고른다(app/services/model_selector.py _ANTIGRAVITY_MODELS 와 같은 집합).
        # gemini-* 일반 규칙보다 먼저 와야 LiteLLM 으로 새지 않는다. claude-*-high/medium/low 는 Claude 계약이 어차피 거절하는 id 라 Antigravity 로 보낸다. 운영 `agy models` 에서 사라진 id 도 여기로 보내 relay 가 명시 오류로 거절하게 한다.
        antigravity|antigravity-pro|antigravity-flash|gemini-4-argon-high|gemini-4-argon-medium|gemini-4-argon-low|\
        gemini-3.8-flash-high|gemini-3.8-flash-medium|gemini-3.8-flash-low|gpt-oss-120b-medium|\
        claude-opus-5-5-high|claude-opus-5-5-medium|claude-opus-5-5-low|\
        claude-sonnet-5-5-high|claude-sonnet-5-5-medium|claude-sonnet-5-5-low|\
        gemini-3.7-flash-high|gemini-3.7-flash-medium|gemini-3.7-flash-low|\
        gemini-3.6-flash-high|gemini-3.6-flash-medium|gemini-3.6-flash-low|\
        gemini-3.1-pro-high|gemini-3.1-pro-low)
            echo "antigravity:${model}"
            ;;
        claude-*|opus|sonnet|haiku)
            # Keep invalid IDs unchanged for explicit launch rejection below;
            # do not crash the polling runner while building its model cycle.
            python3 "$CLAUDE_MODEL_CONTRACT" "$model" || printf '%s\n' "$model"
            ;;
        groq-*|minimax-*|kimi-*|qwen*|deepseek-*|gemini-*|dashscope-*|openrouter-*|glm-*)
            # AADS-RUNNER-LITELLM-PREFIX (2026-09-17)
            # runner_model_config 의 AI_REVIEW 목록은 provider 정보 없이 원시 id 를
            # 담는다("groq-gpt-oss-120b"). 접두사가 없으면 러너가 이를 Claude CLI
            # 모델로 해석해 MODEL_CONTRACT_REJECTED 로 통째로 건너뛴다.
            # 2026-09-17 실측: ACCT 러너에서 Claude 주간한도·Gemini 키
            # 정지·kimi/minimax 한도·deepseek 잔액부족으로 20개 사다리가 전멸했는데,
            # 유일하게 200 을 돌려주던 groq 두 개가 바로 이 이유로 시도조차 되지 않았다.
            echo "litellm:${model}"
            ;;
        "")
            echo "auto"
            ;;
        *)
            echo "$model"
            ;;
    esac
}

normalize_claude_cli_model() {
    python3 "$CLAUDE_MODEL_CONTRACT" "${1:-}"
}

# Claude 실행 허용 스냅샷 (DB llm_models 의 anthropic is_executable 행).
# 마지막 "성공" 결과만 파일에 보존한다: db_exec 실패·파싱 불가 출력은 기존 파일을 건드리지 않는다.
# 성공 응답 [] 는 그대로 [] 로 교체(전부 차단, API 와 동일). 파일이 없을 때만 코드 폴백.
CLAUDE_EXEC_SNAPSHOT_FILE="${CLAUDE_EXEC_SNAPSHOT_FILE:-/tmp/aads-claude-exec-snapshot.$$}"

refresh_claude_execution_snapshot() {
    local f="$CLAUDE_EXEC_SNAPSHOT_FILE" out normalized tmp
    out=$(PGCONNECT_TIMEOUT=5 db_exec "SET statement_timeout = '5s';
        SELECT COALESCE(jsonb_agg(jsonb_build_object(
            'model_id', model_id, 'execution_model_id',
            COALESCE(NULLIF(execution_model_id, ''), metadata->>'execution_model_id', model_id)
        )), '[]'::jsonb)
        FROM llm_models WHERE provider = 'anthropic' AND is_executable = TRUE;" 2>/dev/null) || return 1
    # 마지막 비어있지 않은 줄이 JSON 배열일 때만 성공으로 본다(psql 태그 잡음 허용).
    normalized=$(printf '%s' "$out" | python3 -c '
import json, sys
lines = [l.strip() for l in sys.stdin.read().splitlines() if l.strip()]
v = json.loads(lines[-1])
if not isinstance(v, list):
    sys.exit(1)
print(json.dumps(v, separators=(",", ":")))' 2>/dev/null) || return 1
    [[ -n "$normalized" ]] || return 1
    tmp=$(mktemp "${f}.XXXXXX" 2>/dev/null) || return 1
    if printf '%s\n' "$normalized" > "$tmp" && mv -f "$tmp" "$f"; then
        return 0
    fi
    rm -f "$tmp"
    return 1
}

# 스냅샷 파일 있음 → 그 기준 판정([] 면 차단). 없음 → 코드 폴백(stdin 비움).
authorize_claude_model() {
    local f="$CLAUDE_EXEC_SNAPSHOT_FILE"
    if [[ -s "$f" ]]; then
        python3 "$CLAUDE_MODEL_CONTRACT" --authorize "${1:-}" < "$f"
    else
        python3 "$CLAUDE_MODEL_CONTRACT" --authorize "${1:-}" < /dev/null
    fi
}

# 사이클의 모든 후보가 Anthropic 인증을 필요로 할 때만 0. 빈 사이클도 필요한 쪽으로 본다.
model_cycle_requires_anthropic_auth() {
    local candidate
    for candidate in "$@"; do
        model_requires_anthropic_auth "$candidate" || return 1
    done
    return 0
}

# 모델 하나의 인증 필요 판정은 여기 한 곳에만 둔다. 실행 분기에서 확인한 근거:
#   codex:*       codex CLI 가 CODEX_HOME 의 ChatGPT 로그인을 쓴다(gpt-* 는 codex: 로 정규화된다).
#   antigravity:* Google OAuth·relay 인증만 쓴다.
#   litellm:*     litellm_runner.py 가 LITELLM_BASE_URL·LITELLM_MASTER_KEY 만 읽는다.
# 그 밖의 이름은 Claude CLI 분기로 가므로 필요로 본다.
model_requires_anthropic_auth() {
    case "${1:-}" in
        antigravity:*|codex:*|gpt-*|litellm:*) return 1 ;;
    esac
    return 0
}

# 쓸 인증이 없을 때만 부른다. 기존 환경값은 지우지 않고 runner.env 의 새 값만 받는다.
# TOKEN_1·TOKEN_2 는 run_job 의 지역 변수다(동적 범위).
runner_refresh_fixed_tokens() {
    [[ -r /root/scripts/runner.env ]] || return 0
    # shellcheck disable=SC1091
    source /root/scripts/runner.env 2>/dev/null || true
    TOKEN_1="${ANTHROPIC_AUTH_TOKEN:-}"
    TOKEN_2="${ANTHROPIC_AUTH_TOKEN_2:-}"
    [[ -n "$TOKEN_1" ]] || TOKEN_1="$TOKEN_2"
}

runner_anthropic_auth_available() {
    local slot
    [[ -z "$TOKEN_1" && -z "$TOKEN_2" ]] || return 0
    for slot in 1 2 3 4 5; do
        slot_credentials_file "$slot" >/dev/null 2>&1 && return 0
        leased_slot_token "$slot" >/dev/null 2>&1 && return 0
    done
    return 1
}

# 임시 인증이 갱신되는 몇 분의 공백을 기다린다. 0=인증 확보, 1=상한 도달, 2=취소(마감은 이미 끝났다).
# 러너 종료: run_job 은 백그라운드 서브셸이라 cleanup 의 kill 로 바로 끝나고 _shutdown_finalize_job 이 재큐잉한다.
# 그래서 여기에 TERM trap 을 두지 않는다 — 두면 종료가 sleep 이 끝날 때까지 늦어진다.
runner_wait_for_anthropic_auth() {
    local max_wait="${AADS_RUNNER_AUTH_WAIT_SEC:-720}" started=$SECONDS outcome="timeout" remaining rc=1
    [[ "$max_wait" =~ ^[0-9]{1,5}$ ]] || max_wait=720
    max_wait=$((10#$max_wait))
    (( max_wait > 0 )) || return 1
    log "  AUTH_WAIT job=$job_id Anthropic 인증 없음 — 최대 ${max_wait}초 대기"
    record_runner_event "$job_id" "auth_wait_started" "running" "claude_code_work" "$job_model" "" "$job_size" "" "{\"max_wait_sec\":${max_wait}}" || true
    while (( (remaining = max_wait - (SECONDS - started)) > 0 )); do
        (( remaining <= 15 )) || remaining=15
        sleep "$remaining" || true
        if _cancel_abort_if_terminal "$job_id" "$project" "$parallel_group"; then
            outcome="cancelled"; rc=2; break
        fi
        runner_refresh_fixed_tokens
        if runner_anthropic_auth_available; then
            outcome="available"; rc=0; break
        fi
    done
    log "  AUTH_WAIT_END job=$job_id outcome=$outcome"
    record_runner_event "$job_id" "auth_wait_finished" "running" "claude_code_work" "$job_model" "" "$job_size" "" "{\"outcome\":\"${outcome}\"}" || true
    return "$rc"
}

# 슬롯 자격증명 경로를 stdout 으로 돌려준다.
# 쓸 수 없으면 아무것도 출력하지 않고 1 을 반환해 호출측이 고정 토큰으로 폴백한다.
# accessToken 만 있고 refreshToken 이 없는 파일은 갱신이 불가능하므로 거부한다.
slot_credentials_file() {
    local slot="${1:-1}"
    [[ "$RUNNER_USE_SLOT_CREDENTIALS" == "1" ]] || return 1
    [[ -x "$CLAUDE_SLOT_CREDENTIAL_WRAPPER" ]] || return 1
    command -v flock >/dev/null 2>&1 || return 1
    local cred="${CLAUDE_RELAY_SLOT_HOME_ROOT}/slot${slot}/.claude/.credentials.json"
    [[ -f "$cred" ]] || return 1
    python3 - "$cred" <<'PY' || return 1
import json
import sys

try:
    with open(sys.argv[1], "r", encoding="utf-8") as handle:
        payload = json.load(handle)
except Exception:
    raise SystemExit(1)
oauth = payload.get("claudeAiOauth", payload)
if not isinstance(oauth, dict):
    raise SystemExit(1)
for field in ("accessToken", "refreshToken"):
    value = oauth.get(field)
    if not isinstance(value, str) or not value:
        raise SystemExit(1)
PY
    printf '%s' "$cred"
}

# contabo116 이 10분마다 배달하는 읽기 전용 단기 lease. 원격 서버에는
# refresh token을 복사하지 않으므로 서버 간 회전 경합이 없다. 만료 5분 이내
# 토큰은 거부해 실행 중 401이 나는 것을 막는다. stdout은 토큰 전용이며 로그하지 않는다.
leased_slot_token() {
    local slot="${1:-1}"
    local cred="${CLAUDE_LEASE_SLOT_HOME_ROOT}/slot${slot}/.claude/.credentials.json"
    [[ -f "$cred" ]] || return 1
    python3 - "$cred" <<'PY' || return 1
import json
import sys
import time

try:
    with open(sys.argv[1], "r", encoding="utf-8") as handle:
        payload = json.load(handle)
except Exception:
    raise SystemExit(1)
oauth = payload.get("claudeAiOauth", payload)
token = oauth.get("accessToken") if isinstance(oauth, dict) else None
expires_at = oauth.get("expiresAt") if isinstance(oauth, dict) else None
try:
    expires_at = float(expires_at)
    if expires_at > 100_000_000_000:
        expires_at /= 1000.0
except (TypeError, ValueError):
    raise SystemExit(1)
if not isinstance(token, str) or not token or expires_at <= time.time() + 300:
    raise SystemExit(1)
sys.stdout.write(token)
PY
}

# DB(llm_api_keys) 기반 Anthropic 계정 사다리 (AADS-RUNNER-SLOT4, 2026-09-19)
#
# 왜 필요한가. 여기는 오래도록 `i % 2 + 1` 로 계정1·2만 돌았다. 그런데 대표님
# 계정은 DB 에 4개가 등록돼 있고 우선순위 1번(슬롯4)은 한도가 남아 있었다.
# 2026-09-19 05:36~05:44 KST 실측: 계정1·2 가 동시에 주간한도(해제 09-19 23:59 /
# 09-23 02:59 KST)에 걸린 동안 사다리 15칸 중 claude 8칸이 전부 헛시도로 탔고,
# 슬롯3·4 는 단 한 번도 시도되지 않았다. 한도가 남았는데 러너만 멈춰 있었다.
#
# 규칙 셋.
#  1. rate_limited_until 이 지난/비어 있는 계정만 돌려준다 — 죽은 계정을 때리지 않는다.
#  2. priority 오름차순 — 대표님이 대시보드에서 정한 순서가 그대로 사다리가 된다.
#  3. 실제로 쓸 수 있는 슬롯만 남긴다. 중앙은 refresh 가능 자격증명을,
#     원격 서버는 contabo116이 배달한 4개 단기 lease를 사용한다.
# 조회 실패 시 아무것도 출력하지 않고 1 을 반환해 호출측이 기존 2슬롯 경로로 폴백한다.
get_db_anthropic_slots() {
    local rows
    rows=$(db_exec "SELECT CASE key_name
                             WHEN 'ANTHROPIC_AUTH_TOKEN'   THEN '1'
                             WHEN 'ANTHROPIC_AUTH_TOKEN_2' THEN '2'
                             WHEN 'ANTHROPIC_AUTH_TOKEN_3' THEN '3'
                             WHEN 'ANTHROPIC_AUTH_TOKEN_4' THEN '4'
                             WHEN 'ANTHROPIC_AUTH_TOKEN_5' THEN '5'
                             ELSE '' END AS slot
                    FROM llm_api_keys
                    WHERE provider='anthropic'
                      AND is_active = TRUE
                      AND (rate_limited_until IS NULL OR rate_limited_until <= NOW())
                    ORDER BY priority ASC, id ASC;" 2>/dev/null) || return 1
    [[ -z "$rows" ]] && return 1
    local slot out=""
    while IFS= read -r slot; do
        slot="${slot//[^0-9]/}"
        [[ -z "$slot" ]] && continue
        if [[ -n "$(slot_credentials_file "$slot" || true)" ]]; then
            out+="${slot}"$'\n'
        elif leased_slot_token "$slot" >/dev/null 2>&1; then
            out+="${slot}"$'\n'
        elif [[ "$slot" == "1" && -n "${ANTHROPIC_AUTH_TOKEN:-}" ]]; then
            out+="${slot}"$'\n'
        elif [[ "$slot" == "2" && -n "${ANTHROPIC_AUTH_TOKEN_2:-}" ]]; then
            out+="${slot}"$'\n'
        fi
    done <<< "$rows"
    [[ -z "$out" ]] && return 1
    printf '%s' "$out"
}

# 한도가 남은 Codex 계정의 홈 디렉터리를 stdout 으로 돌려준다.
#
# 전역 쿨다운 마커(/tmp/aads-codex-auth-disabled-until) 하나가 codex 전체를
# 막고 있었다. 2026-09-19 실측: CODEX_OAUTH_JINAH(priority 1)는 한도가 남아
# 있는데도 MAIN 계정이 터뜨린 마커 때문에 사다리의 codex 6칸이 통째로 skip 됐다.
# 계정 홈은 materialize_codex_accounts.py 가 만들어 두고, CODEX_HOME 으로
# 계정을 고르는 방식은 codex_usage.py 가 이미 쓰고 있는 것과 같다.
#
# 2026-10-20: state.json 은 116 의 codex_usage.py --sync 가 만들어 원격으로 배포한다(codex_auth_sync.sh
# --push-state). 배포가 끊긴 원격(contabo14)은 9/19 사본을 한 달 가까이 읽어, 꺼 둔 JINAH 를 계속 골라 401 이
# 났다(codex.remote_state_json_stale). payload.updated_at 이 AADS_CODEX_STATE_MAX_AGE_SEC(기본 3600)보다
# 오래됐거나 없거나 못 읽으면 낡은 것으로 보고 고르지 않는다 → 호출부가 기본 CODEX_HOME 을 쓴다.
codex_pick_account_home() {
    local state="${AADS_CODEX_ACCOUNTS_STATE:-/root/.codex-accounts/state.json}"
    [[ -f "$state" ]] || return 1
    local max_age="${AADS_CODEX_STATE_MAX_AGE_SEC:-3600}" _out="" _rc=0
    [[ "$max_age" =~ ^[0-9]+$ ]] || max_age=3600
    _out="$(python3 - "$state" "$max_age" <<'PY'
import json
import os
import re
import sys
import time
from datetime import datetime

try:
    with open(sys.argv[1], "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError("payload")
except Exception:
    raise SystemExit(1)

now = time.time()
age = None
try:
    stamp = datetime.fromisoformat(str(payload.get("updated_at")))
    if stamp.tzinfo is not None:
        age = now - stamp.timestamp()
except (TypeError, ValueError):
    pass
if age is None or age > int(sys.argv[2]):
    print("unknown" if age is None else int(age))
    raise SystemExit(2)
prefix = os.environ.get("AADS_CODEX_REVOKED_MARKER_PREFIX") or "/tmp/aads-codex-revoked-"
best = None
for acct in payload.get("accounts", []):
    if not isinstance(acct, dict):
        continue
    if not acct.get("is_active") or not acct.get("has_auth"):
        continue
    # 서버측 폐기(401 token_revoked)는 로컬 만료와 무관하다. codex_usage.py 가 state.json 에
    # 내려주는 auth_usable 이 false 면 건너뛴다. 필드가 없으면(옛 state.json) 쓸 수 있는 것으로 본다.
    if acct.get("auth_usable") is False:
        continue
    until = acct.get("rate_limited_until_epoch")
    try:
        if until is not None and float(until) > now:
            continue
    except (TypeError, ValueError):
        continue
    try:
        prio = int(acct.get("priority", 9999))
    except (TypeError, ValueError):
        prio = 9999
    name = acct.get("key_name") or ""
    if not name:
        continue
    # 러너가 401 을 직접 본 계정의 계정별 마커(mark_codex_account_revoked). 전역 마커가 아니다.
    marker = prefix + re.sub(r"[^A-Za-z0-9_.-]", "_", name)
    try:
        with open(marker, "r", encoding="utf-8") as handle:
            if float(handle.read().strip() or 0) > now:
                continue
        os.unlink(marker)
    except (OSError, ValueError):
        pass
    if best is None or prio < best[0]:
        best = (prio, name)

if best is None:
    raise SystemExit(1)
home = os.path.join(os.path.dirname(os.path.abspath(sys.argv[1])), best[1])
if not os.path.isdir(home):
    raise SystemExit(1)
print(home)
PY
)" || _rc=$?
    if [[ $_rc -eq 2 ]]; then
        log "CODEX_STATE_STALE age=${_out}s max=${max_age}s state=${state} — 기본 CODEX_HOME 사용" >&2
        return 1
    fi
    [[ $_rc -eq 0 && -n "$_out" ]] || return 1
    printf '%s\n' "$_out"
}

# 시도마다 계정 홈을 고른다. 결과는 CODEX_PICKED_HOME(전역)에 둔다 — $(...) 로 부르면 export 가 서브셸에서 사라진다.
# 피커가 실패(낡은 state.json·후보 없음)하면 이전 시도에서 우리가 export 한 CODEX_HOME 을 되돌려 기본 홈으로 복귀한다.
# 안 되돌리면 낡은/폐기 계정 홈이 그대로 남아 "기본 CODEX_HOME 사용" 이 거짓이 된다(codex.remote_state_json_stale).
# 러너가 시작 전에 받은 CODEX_HOME 은 우리가 만든 값이 아니므로 최초 export 직전에 기억했다가 그대로 복원한다.
codex_restore_home() {
    if [[ -n "${_CODEX_HOME_EXPORTED:-}" && "${CODEX_HOME:-}" == "$_CODEX_HOME_EXPORTED" ]]; then
        if [[ "${_CODEX_HOME_ORIG_SET:-0}" == "1" ]]; then
            export CODEX_HOME="${_CODEX_HOME_ORIG:-}"
        else
            unset CODEX_HOME
        fi
    fi
    _CODEX_HOME_EXPORTED=""
}

codex_select_account_home() {
    local picked=""
    picked="$(codex_pick_account_home || true)"
    CODEX_PICKED_HOME="$picked"
    if [[ -n "$picked" ]]; then
        if [[ -z "${_CODEX_HOME_EXPORTED:-}" ]]; then
            if [[ -n "${CODEX_HOME+x}" ]]; then
                _CODEX_HOME_ORIG="$CODEX_HOME"; _CODEX_HOME_ORIG_SET=1
            else
                _CODEX_HOME_ORIG=""; _CODEX_HOME_ORIG_SET=0
            fi
        fi
        export CODEX_HOME="$picked"
        _CODEX_HOME_EXPORTED="$picked"
    else
        codex_restore_home
    fi
    return 0
}

# 읽기전용은 앞 20줄(헤더) 안의 명시 표기로만 판정한다. 본문 자연어는 보지 않는다.
#   ① 줄 전체가 `MODE: READ_ONLY` (READ-ONLY·READONLY 표기 허용, 대소문자 무시, 앞뒤 공백 허용)
#   ② 첫 번째 비어있지 않은 줄이 READ_ONLY/READ-ONLY 토큰으로 시작한다 (예: "[READ-ONLY] 검증")
#   ③ TITLE:/제목:/TYPE:/유형:/모드: 머리표의 값이 토큰으로 *시작*한다 (예: "TITLE: [READ-ONLY] …"). 값 중간 토큰은 무시한다
# READ_ONLY_FILES(범위 선언 머리표)·READ_ONLY_PLUS 같은 합성어는 토큰이 아니다.
# app/services/pipeline_runner_service.py 의 _is_read_only_instruction 과 같은 규칙이다 — 한쪽만 고치지 마라.
# 2026-10-03 실측: 본문 자연어("수정하지", "read-only" 등)로 판정하던 때 새 파일만 만든 작업
# (runner-4bc5f67e, runner-cb6d75c2)이 읽기전용으로 오판돼 done 처리 후 worktree 째 소실됐다.
# 2026-10-22 실측: READ-ONLY 검증(runner-f3303c56)이 `MODE:` 줄이 없다는 이유로 diff 0건 cancelled 로 종결돼
# 판정 보고가 채팅에 전달되지 않았다.
_RO_TOKEN_ERE='READ[-_]?ONLY([^A-Za-z0-9_]|$)'
_RO_SCOPE_ERE='READ[-_]?ONLY[-_]?FILES'
_RO_LEAD_ERE='^[[:space:]#>*[(`-]*'"$_RO_TOKEN_ERE"
_RO_HEADER_ERE='^[[:space:]#>*`-]*(TITLE|SUBJECT|TYPE|TASK_TYPE|KIND|제목|유형|작업유형|모드)[[:space:]*`]*[:：][[:space:]*`#>[(-]*'"$_RO_TOKEN_ERE"
is_read_only_instruction() {
    local instruction="${1:-}" head20 first_line
    head20=$(printf '%s' "$instruction" | head -20)
    printf '%s\n' "$head20" | grep -qiE '^[[:space:]]*MODE[[:space:]]*:[[:space:]]*READ[-_]?ONLY[[:space:]]*$' && return 0
    first_line=$(printf '%s\n' "$head20" | grep -m1 -E '[^[:space:]]') || first_line=""
    if [[ -n "$first_line" ]] && printf '%s\n' "$first_line" | grep -viE "$_RO_SCOPE_ERE" | grep -qiE "$_RO_LEAD_ERE"; then
        return 0
    fi
    printf '%s\n' "$head20" | grep -viE "$_RO_SCOPE_ERE" | grep -qiE "$_RO_HEADER_ERE" && return 0
    return 1
}

# stdin: NUL 구분 경로 목록. $1: git add 플래그(-N 기본, 무시된 파일 복구는 -fN).
# ls-files 결과를 줄 단위로 xargs 에 넘기면 core.quotePath 때문에 한글 파일명이
# "d/\352\270\260...md" 로 따옴표·8진수 출력돼 pathspec 불일치로 명령 전체가 실패(rc=123)하고,
# ASCII 파일까지 하나도 intent-to-add 되지 않았다. 일괄 실패 시 파일별로 재시도하고 결과를 log 로 남긴다.
_intent_to_add_nul() {
    local _flag="${1:--N}" _p="" _total=0 _failed=0 _rc=0
    local -a _paths=()
    while IFS= read -r -d '' _p; do
        [[ -n "$_p" ]] && _paths+=("$_p")
    done
    _total=${#_paths[@]}
    [[ $_total -eq 0 ]] && return 0
    printf '%s\0' "${_paths[@]}" | xargs -0 -r git add "$_flag" -- 2>/dev/null
    _rc=$?
    if [[ $_rc -ne 0 ]]; then
        for _p in "${_paths[@]}"; do
            git add "$_flag" -- "$_p" 2>/dev/null || _failed=$((_failed + 1))
        done
        log "  INTENT_TO_ADD_BATCH_FAILED flag=$_flag batch_rc=$_rc files=$_total failed=$_failed — 파일별 재시도"
    fi
    return 0
}

is_deploy_only_instruction() {
    local instruction="${1:-}"
    # DEPLOY_ONLY_HEADER_SQL 과 같은 규칙이다 — 한쪽만 고치지 마라.
    head -20 <<< "$instruction" | grep -E '^[[:space:]]*DEPLOY_ONLY[[:space:]]*:[[:space:]]*true([^[:alnum:]_]|$)' >/dev/null
}

# VERIFY_ONLY:true — 읽기 전용 검증 작업. 헤더만 인정한다: 지시서 맨 앞부터 첫 빈 줄 또는
# 첫 `## ` 줄 직전까지. 대소문자 무시, 앞뒤 공백 허용. 본문 산문·코드블록·빈 줄 뒤의 독립 줄은 불인정.
is_verify_only_instruction() {
    local instruction="${1:-}"
    printf '%s\n' "$instruction" | awk '
        /^[[:space:]]*$/ { exit }
        /^##[[:space:]]/ { exit }
        /^[[:space:]]*(```|~~~)/ { fence = !fence; next }
        fence { next }
        tolower($0) ~ /^[[:space:]]*verify_only[[:space:]]*:[[:space:]]*true[[:space:]]*$/ { found = 1 }
        END { exit(found ? 0 : 1) }'
}

# '## 검증 명령'/'## 검증' 절(또는 '검증 명령:' 목록)의 명령 항목 수를 센다 — 출력: "N disallowed duplicate".
# N 은 비어 있지 않은 항목 전부다(R3-1): 중복을 합치지 않고, 명령어 허용 목록으로 거르지 않는다.
# 한 줄에 백틱 명령이 여러 개면 각각 1건, 백틱이 없으면 목록 기호를 뗀 줄 전체가 1건이다.
# disallowed = self_verify_extract 가 실행하지 않을 항목 수(허용 접두어 밖·메타문자·파싱 불가),
# duplicate = N 에서 서로 다른 항목 수를 뺀 값(self_verify_extract 는 같은 항목을 한 번만 실행한다).
verify_only_count_detail() {
    python3 -c '
import re, shlex, sys
lines = sys.stdin.read().splitlines()
header = re.compile(r"^#{2,3}[ \t]*검증(?:[ \t]*명령)?(?:[ \t]*\(.*\))?[ \t]*$")
plain = re.compile(r"^검증[ \t]*명령(?:[ \t]*\([^\n]*\))?[ \t]*:?[ \t]*$")
item = re.compile(r"^\s*(?:[-*+]|\d+[.)])[ \t]+")
skip = re.compile(r"^\s*(?:REWORK_OF:|RESUBMIT_OF:|AUTO_REWORK_OF:|RETRY_OF_LINK:|배경)")
prefix = re.compile(r"^(?:bash scripts/run_unit_tests\.sh|scripts/run_unit_tests\.sh|pytest|python(?:3)? -m pytest|npx vitest run|npm test|npm run test|(?:npx )?tsc|ruff check)(?:\s|$)")
fence = re.compile(r"^\s*(?:```|~~~)")
active = list_only = infence = False
cmds = []
for line in lines:
    if fence.match(line):
        # R4-1: 코드펜스 구분자 줄은 세지 않는다. 안쪽 줄은 목록 기호 없이도 1건씩 센다.
        infence = not infence
        continue
    if infence and active and line.lstrip().startswith("#"): continue  # 펜스 안 # 줄 = 셸 주석
    if infence and not active: continue
    if not infence and header.match(line): active, list_only = True, False; continue
    if not infence and plain.fullmatch(line): active, list_only = True, True; continue
    if not infence and line.startswith("#"): active = False; continue
    if not active or not line.strip(): continue
    if list_only and not infence and not item.match(line): active = False; continue
    if not infence and skip.match(line): continue  # R5-1: 메타 줄 제외는 펜스 밖에서만
    chunks = re.findall(r"`([^`\n]+)`", line)
    backticked = bool(chunks)
    if not chunks:
        chunks = [re.sub(r"^(?:[-*+]|\d+[.)])[ \t]+", "", line.strip())]
    for c in chunks:
        c = c.strip()
        if not backticked and item.match(line):
            c = re.sub(r"[ \t]+\([^()\n]*\)[ \t]*$", "", c).rstrip()
        if c:
            cmds.append(c)
def allowed(c):
    if any(ch in c for ch in ";&|><$`\\"): return False
    try:
        if not shlex.split(c): return False
    except ValueError:
        return False
    return bool(prefix.match(c))
n = len(cmds)
print(n, sum(1 for c in cmds if not allowed(c)), n - len(set(cmds)))
'
}

# R4-2: NO_CHANGES 분기 error_detail 조립. 인자: detail reason. reason 이 있으면 "<detail> (<reason>)", 500자 절단.
verify_only_error_detail() {
    local detail="${1:-no_changes: verify_only_unverified}" reason="${2:-}" out
    if [[ -n "$reason" ]]; then out="${detail} (${reason})"; else out="$detail"; fi
    printf '%s' "${out:0:500}"
}

runner_codex_git_notice() {
    [[ "${1:-}" == codex:* ]] || return 0
    cat <<'NOTICE'
   [Codex Git 안내] 이 작업 폴더의 .git은 읽기 전용입니다. git cherry-pick --no-commit, git checkout <커밋> -- <파일>, git apply --index, git apply --3way처럼 인덱스를 쓰는 명령은 index.lock 오류로 실패합니다.
   지시서가 이런 명령으로 이전 커밋을 가져오라고 해도 그것만으로 중단하지 않는다. 같은 변경을 대체 방법으로 적용하는 것은 지시 위반이 아닙니다.
   작업 폴더 최상위에서 git diff --binary <sha>^ <sha> | git apply 를 실행하세요. 일부 파일만 적용하려면 git diff 명령 끝에 -- <경로>를 붙이세요.
   하위 폴더에서 실행하면 rc=0이어도 아무것도 적용되지 않습니다. 적용 뒤 git status --short -uall에 변경 파일이 0개면 성공이 아니라 실패로 보고 최상위에서 다시 실행하세요.
   추가 편집을 하기 전에 원래 커밋과 같은지 비교하세요. 최상위에서 git diff --binary <sha>^ <sha> | git apply --reverse --check 가 rc=0이고, git status --short -uall의 파일 목록이 git diff --name-only <sha>^ <sha> 와 같아야 합니다. 일부 파일만 적용했으면 두 git diff 명령에 같은 -- <경로>를 붙이세요. 비교 결과를 RESULT에 적으세요.
   충돌(rc=1)이면 git show <sha>:<경로>를 읽고 필요한 변경만 직접 편집하세요. 지시서가 직접 재작성을 금지했으면 충돌 파일과 오류를 적고 중단하세요.
   커밋 객체가 없을 때의 중단 조건과 지시서의 파일 범위는 그대로 지키세요.
NOTICE
}

# 기존 사유가 있으면 보존하고, 마지막으로 실행한 워커의 출력만 판정한다.
# 근거는 둘 다 필요하다: 명령 기록(stderr)에 git 이 낸 index.lock 오류 줄이 있고, 최종 보고도 그것을 원인으로 든다.
# 보고문의 단어만으로 판정하면 정상적인 변경 없음과 섞인다.
runner_no_changes_reason() {
    local model="${1:-}" output_file="${2:-}" err_file="${3:-}" reason="${4:-}"
    if [[ -z "$reason" && "$model" == codex:* && -f "$output_file" && -f "$err_file" ]] \
        && grep -qE "^fatal: Unable to create '.*/index\.lock': Read-only file system" "$err_file" \
        && grep -qiE 'index\.lock|read-only|읽기 전용' "$output_file"; then
        reason="git_index_readonly"
    fi
    printf '%s' "$reason"
}

# 호환용: 항목 수 N 만 출력한다.
verify_only_count_commands() {
    local n _rest
    read -r n _rest < <(verify_only_count_detail) || true
    printf '%s\n' "${n:-0}"
}

# NO_CHANGES 분기 분류(순수 판정). 인자: verify_only(0|1) self_verify_rc ran bad n_cmds unsafe [disallowed duplicate]
# 출력: "status|phase|error_detail|reason" (error_detail 비면 NULL). VERIFY_ONLY 아니면 빈 출력 = 기존 동작.
# done 조건: N>=1, 상한(3) 이내, 실행·pass 수 == N, bad 0, skipped_unsafe 0, 허용목록 밖 0. 어긋나면 fail-closed.
verify_only_no_changes_outcome() {
    local vo="${1:-0}" svrc="${2:-1}" ran="${3:-0}" bad="${4:-0}" n="${5:-0}" unsafe="${6:-0}" dis="${7:-0}" dup="${8:-0}" reason=""
    [[ "$vo" == 1 ]] || return 0
    [[ "$n" =~ ^[0-9]+$ ]] || n=0
    [[ "$ran" =~ ^[0-9]+$ ]] || ran=0
    [[ "$unsafe" =~ ^[0-9]+$ ]] || unsafe=0
    [[ "$dis" =~ ^[0-9]+$ ]] || dis=0
    [[ "$dup" =~ ^[0-9]+$ ]] || dup=0
    if [[ "$svrc" == 0 && "$n" -ge 1 && "$n" -le 3 && "$ran" == "$n" && "$bad" == 0 && "$unsafe" == 0 && "$dis" == 0 && "$dup" == 0 ]]; then
        printf 'done|verify_only_passed||'
        return 0
    fi
    (( n == 0 )) && reason+="no_commands,"
    [[ "$svrc" != 0 ]] && reason+="self_verify_rc=${svrc},"
    (( unsafe > 0 )) && reason+="skipped_unsafe=${unsafe},"
    (( n > 3 )) && reason+="cap_exceeded(n=${n}>3),"
    (( n > 0 && ran < n )) && reason+="executed_pass=${ran}/${n},not_executed=$((n - ran)),"
    (( dis > 0 )) && reason+="disallowed=${dis},"
    (( dup > 0 )) && reason+="duplicate=${dup},"
    [[ "$bad" != 0 ]] && reason+="bad=${bad},"
    printf 'cancelled|no_changes|no_changes: verify_only_unverified|%s' "${reason%,}"
}

# NO_CHANGES 의 VERIFY_ONLY 판정 전체(R3-3). 인자: instruction worktree [job_id] [session_id]
# 실제로 pre_review_self_verify 를 실행하고 verify_only_count_detail 로 N 을 산정해 outcome 을 낸다.
# 출력: "status|phase|error_detail|reason|n|ran". VERIFY_ONLY 가 아니면 빈 출력(rc 0).
verify_only_decide_no_changes() {
    local inst="${1:-}" dir="${2:-}" jid="${3:-verify-only}" sid="${4:-}" svrc=1 n=0 dis=0 dup=0 outcome
    is_verify_only_instruction "$inst" || return 0
    # 변경 없음 분기는 지시서에 명시된 검증 명령의 결과만 센다.
    SELF_VERIFY_NO_FAIL_JOB=1 PIPELINE_SELF_VERIFY_RELATED_MAX=0 pre_review_self_verify "$jid" "$sid" "$dir" "$inst" && svrc=0 || svrc=$?
    read -r n dis dup < <(printf '%s\n' "$inst" | verify_only_count_detail) || true
    outcome=$(verify_only_no_changes_outcome 1 "$svrc" "${SELF_VERIFY_RAN:-0}" "${SELF_VERIFY_BAD:-1}" "${n:-0}" "${SELF_VERIFY_UNSAFE:-0}" "${dis:-0}" "${dup:-0}")
    printf '%s|%s|%s' "$outcome" "${n:-0}" "${SELF_VERIFY_RAN:-0}"
}

# is_deploy_only_instruction(셸)과 같은 규칙의 SQL 표현(별칭 p 고정). 앞 20줄 안에서
# 줄 시작이 `DEPLOY_ONLY: true` 인 잡만 릴리스잡이다. 본문 산문의 언급은 릴리스잡이 아니다.
# 경고: 두 판정은 반드시 같이 고쳐라. 한쪽만 고치면 러너는 릴리스잡으로 보는데 가드는 취소하는 괴리가 생긴다.
# (tests/check_deploy_only_guard.sh R3 가 두 판정의 일치를 검사한다.)
# 2026-09-30 실측: ILIKE '%DEPLOY_ONLY%' 본문 매칭이 일반 코드잡 runner-6a9a2950 을
# 릴리스잡으로 오탐해 취소·해제 분기를 모두 우회, 큐가 2시간 40분 멈췄다.
DEPLOY_ONLY_HEADER_SQL="array_to_string((string_to_array(p.instruction, chr(10)))[1:20], chr(10)) ~ '(^|\\n)[[:space:]]*DEPLOY_ONLY[[:space:]]*:[[:space:]]*true\\y'"
# PostgreSQL ARE의 (?n)은 주석의 .* 이 다음 지시 줄까지 넘어가지 않게 한다.
PUSH_ONLY_VALUE_END_SQL="[[:blank:]]*(\\(.*\\))?[[:blank:]]*\\r?$"
PUSH_ONLY_HEADER_SQL="array_to_string((string_to_array(p.instruction, chr(10)))[1:20], chr(10)) ~ '(?n)^[[:blank:]]*(PUSH_ONLY[[:blank:]]*:[[:blank:]]*true|DEPLOY_POLICY[[:blank:]]*:[[:blank:]]*push_only)$PUSH_ONLY_VALUE_END_SQL'"

# P1: DB 연결 실패 감지 및 텔레그램 알림
_notify_db_failure() {
    local err_msg="$1"
    local bot="${TELEGRAM_BOT_TOKEN:-}" chat="${TELEGRAM_CHAT_ID:-}"
    [[ -z "$bot" || -z "$chat" ]] && return 0
    local COOLDOWN="/tmp/pipeline-db-fail.lock" now last=0
    now=$(date +%s)
    [[ -f "$COOLDOWN" ]] && last=$(cat "$COOLDOWN" 2>/dev/null || echo 0)
    if (( now - last > 300 )); then
        echo "$now" > "$COOLDOWN"
        log "❌ DB 연결 실패: $err_msg"
        curl -sf -X POST "https://api.telegram.org/bot${bot}/sendMessage" \
            -d chat_id="$chat" \
            -d text="🚨 [Pipeline Runner] DB 연결 실패 ($(hostname)): $err_msg" \
            -d parse_mode=HTML >/dev/null 2>&1 || true
    fi
}

# C1: SQL 안전 — dollar-quoting (내부에 $esc$가 없는 한 안전)
sql_escape() {
    local val="$1"
    # 모델 출력과 diff 를 byte 단위(head -c)로 제한하면 마지막 UTF-8 문자가
    # 중간에서 잘릴 수 있다. PostgreSQL은 그 한 바이트 때문에 UPDATE 전체를
    # 거부한다(runner-a6626b7f). DB 경계에서 유효한 UTF-8만 통과시킨다.
    val=$(printf '%s' "$val" | iconv -f UTF-8 -t UTF-8 -c 2>/dev/null) || true
    # $esc$ 토큰이 포함되면 제거 (인젝션 방지)
    val="${val//\$esc\$/}"
    echo "\$esc\$${val}\$esc\$"
}

looks_like_git_diff() {
    local content="$1"
    # 공백 여부 판정에 ${content//[[:space:]]/} 를 쓰면 43KB diff 하나에 11.3초가
    # 걸린다(2026-09-17 실측). =~ 는 첫 비공백 문자에서 멈춘다 — 0.013초.
    [[ "$content" =~ [^[:space:]] ]] || return 1

    # grep 을 파이프로 먹이지 않는다. `printf | grep -q` 는 grep 이 첫 줄에서
    # 매치하고 즉시 빠져나가므로, 아직 50KB 를 쓰고 있던 printf 가 EPIPE/SIGPIPE
    # 로 죽는다(종료코드 141). 이 스크립트는 `set -o pipefail` 이라 그 141 이
    # 파이프라인 결과가 되고, **유효한 diff 인데 INVALID_GIT_DIFF 로 반려**된다.
    # 2026-09-17 runner-5b77fc1f 가 그렇게 죽었다 — 저장된 git_diff 43,837자는
    # 정상 diff 였고 테스트·gitleaks 도 통과한 상태였다.
    # here-string 은 파이프라인이 아니므로 grep 자신의 종료코드만 남는다.
    if grep -q '^diff --git a/.* b/.*$' <<< "$content"; then
        return 0
    fi

    if grep -q '^--- ' <<< "$content" \
        && grep -q '^+++ ' <<< "$content" \
        && grep -q '^@@ ' <<< "$content"; then
        return 0
    fi

    # 대용량 순삭제만 있는 변경은 본문 없이 이 한 줄로만 표현된다(capture_job_diff_text).
    if grep -q '^# \[stat-only\] ' <<< "$content"; then
        return 0
    fi

    return 1
}

json_array_from_lines() {
    if command -v jq >/dev/null 2>&1; then
        jq -R -s 'split("\n") | map(select(length > 0))'
    else
        python3 -c 'import json,sys; print(json.dumps([line.strip() for line in sys.stdin if line.strip()]))'
    fi
}

record_actual_changed_files() {
    local job_id="$1" files_text="${2:-}" worktree_path="${3:-}" parallel_group="${4:-}"
    local files_json
    files_json=$(printf '%s\n' "$files_text" | json_array_from_lines 2>/dev/null) || files_json="[]"
    local files_json_sql
    files_json_sql=$(sql_escape "$files_json")
    db_update "UPDATE pipeline_jobs
               SET actual_changed_files=${files_json_sql}::jsonb,
                   logs=COALESCE(logs, '[]'::jsonb) || jsonb_build_array(jsonb_build_object(
                       'ts', NOW()::text,
                       'event', 'actual_changed_files_recorded',
                       'files', ${files_json_sql}::jsonb,
                       'worktree_path', $(sql_escape "$worktree_path"),
                       'parallel_group', $(sql_escape "$parallel_group")
                   )),
                   updated_at=NOW()
               WHERE job_id='${job_id}';" 2>/dev/null || true
}

is_remote_project() {
    case "$1" in
        GO100|KIS|SF|NTV2) return 0 ;;
        *) return 1 ;;
    esac
}

is_git_workdir() {
    local repo="$1"
    [[ -n "$repo" ]] && git -C "$repo" rev-parse --is-inside-work-tree >/dev/null 2>&1
}

git_dirty_count() {
    local repo="$1"
    git -C "$repo" status --porcelain 2>/dev/null | wc -l | tr -d ' '
}

git_ahead_behind_counts() {
    local repo="$1" base_ref="${2:-origin/main}"
    git -C "$repo" rev-list --left-right --count "${base_ref}...HEAD" 2>/dev/null | awk '{print $2" "$1}'
}

mask_git_diagnostics() {
    sed -E \
        -e 's#(https?://)[^/@[:space:]]+@#\1***@#g' \
        -e 's#(oauth2:|x-access-token:)[^@[:space:]]+#\1***#g' \
        -e 's#(sk-(ant-)?[A-Za-z0-9_-]{8})[A-Za-z0-9_-]*#\1***#g' \
        -e 's#([?&](access_token|token|auth)=)[^&[:space:]]+#\1***#Ig' \
        | head -c 6000
}

record_git_diagnostics() {
    local job_id="$1" event="$2" repo="$3" exit_code="$4" stdout_text="${5:-}" stderr_text="${6:-}"
    local branch head_sha origin_url safe_status diagnostics diagnostics_sql
    branch=$(git -C "$repo" symbolic-ref --short -q HEAD 2>/dev/null || echo "DETACHED")
    head_sha=$(git -C "$repo" rev-parse HEAD 2>/dev/null || echo "unknown")
    origin_url=$(git -C "$repo" remote get-url origin 2>/dev/null || echo "unknown")
    safe_status=$(git -C "$repo" status --short --branch --untracked-files=no 2>/dev/null | head -50 || true)
    diagnostics=$(printf 'event=%s\nexit_code=%s\nbranch=%s\nhead_sha=%s\norigin_url=%s\nstatus=%s\nstdout=%s\nstderr=%s\n' \
        "$event" "$exit_code" "$branch" "$head_sha" "$origin_url" "$safe_status" "$stdout_text" "$stderr_text" \
        | mask_git_diagnostics)
    diagnostics_sql=$(sql_escape "$diagnostics")
    db_update "UPDATE pipeline_jobs
               SET logs=COALESCE(logs, '[]'::jsonb) || jsonb_build_array(jsonb_build_object(
                       'ts', NOW()::text, 'event', $(sql_escape "$event"),
                       'exit_code', ${exit_code:-999}, 'diagnostics', ${diagnostics_sql}
                   )), updated_at=NOW()
               WHERE job_id='${job_id}';" 2>/dev/null || true
    printf '%s' "$diagnostics"
}

# ── push 대상 조상관계 사전 판별 (AADS-RUNNER-PUSH-STALE-BASE) ──────────
# origin/main 과 승인 SHA 의 조상 관계로 push 가능 여부를 미리 가른다.
#   already_present : 승인 SHA 가 이미 origin/main 에 포함 → push 불필요(멱등)
#   fast_forward    : origin/main 이 승인 SHA 의 조상 → 정상 push 가능
#   stale_base      : 어느 쪽도 조상이 아님 → base 가 낡음(non-fast-forward)
#   fetch_fail      : 원격 조회 실패 → 판별 불가, 기존 push 경로로 진행
# force push 는 어떤 경우에도 하지 않는다. stale_base 는 재작업/재승인 대상이다.
classify_push_state() {
    local repo="$1" sha="$2" remote_branch="${3:-main}"
    local remote_sha=""
    [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || { echo "fetch_fail"; return 0; }
    remote_sha=$(git -C "$repo" ls-remote origin "refs/heads/${remote_branch}" 2>/dev/null | awk 'NR==1{print $1}') || true
    if [[ ! "$remote_sha" =~ ^[0-9a-f]{40}$ ]]; then
        echo "fetch_fail"
        return 0
    fi
    if ! git -C "$repo" cat-file -e "${remote_sha}^{commit}" 2>/dev/null; then
        git -C "$repo" fetch --quiet origin "${remote_branch}" 2>/dev/null || true
    fi
    if ! git -C "$repo" cat-file -e "${remote_sha}^{commit}" 2>/dev/null; then
        echo "fetch_fail"
        return 0
    fi
    if git -C "$repo" merge-base --is-ancestor "$sha" "$remote_sha" 2>/dev/null; then
        echo "already_present"
    elif git -C "$repo" merge-base --is-ancestor "$remote_sha" "$sha" 2>/dev/null; then
        echo "fast_forward"
    else
        echo "stale_base"
    fi
}

# ── stale_base 자동 rebase (AADS-RUNNER-PUSH-AUTO-REBASE) ──────────────
# 2026-09-16 하루에 같은 원인으로 세 건이 멈췄다(cd394808 외). 승인과 push
# 사이에 origin/main 이 전진하면 승인 SHA 는 non-fast-forward 가 된다.
# force push 는 금지이고, "사람이 그때그때 rebase 한다" 는 규칙으로만 남는다 —
# 규칙으로만 남은 것은 또 일어난다(R-ERRBOOK).
#
# 다만 **양쪽이 건드린 파일이 하나도 겹치지 않으면** 옮겨 붙이는 것은 안전하다.
# 겹치면 사람의 명시 확인(review_feedback 의 `[REBASE-ATTESTED]`)이 있을 때만
# 시도한다. 텍스트로 안 겹쳐도 같은 파일이면 의미가 충돌할 수 있고, 그 판단은
# 사람 몫이기 때문이다. 확인이 있어도 실제 충돌·비FF 는 여전히 막는다.
#
# 예외 하나 더 — **추가 전용 허용 목록**(기본 HANDOVER.md, AUTO_REBASE_APPEND_ONLY_FILES
# 로 공백 구분 확장). 겹친 파일이 전부 허용 목록에 속하고, 이 잡의 그 파일 변경
# (base..sha)이 삭제 줄 0 이면 사람 확인 없이 시도한다. 2026-10-08 병행 러너 8건 중
# 6건이 HANDOVER.md 를 건드려 거의 항상 겹쳤고, 텍스트 충돌은 0 이었다.
# 시도한 뒤에는 허용 목록 밖 경로의 내용이 승인 SHA 와 같은지 다시 검증하고,
# 다르면 원래 SHA 로 되돌린다. 실제 텍스트 충돌은 여전히 AUTO_REBASE_FAIL 이다.
#
# 성공하면 새 SHA 를 stdout 으로 돌려주고 0, 그 외에는 1 을 돌려준다.
# 내부 로그는 전부 stderr 로 보낸다 — stdout 은 SHA 전용이다.
# 실패해도 워크트리는 원래 SHA 로 되돌린다.
auto_rebase_append_only_defaults() {
    printf '%s' 'HANDOVER.md .gitignore'
}

attempt_stale_base_rebase() {
    local repo="$1" sha="$2" job_id="$3" remote_branch="${4:-main}"
    local remote_sha="" base="" job_files="" inc_files="" overlap="" new_sha="" n_commits="" attested=""
    local overlap_all="" append_list="" other_overlap="" append_overlap="" append_note="" append_mode="false"
    local append_f="" numstat="" n_add="" n_del="" want_hash="" got_hash=""
    local -a append_extra=() append_excl=()

    [[ "${AUTO_REBASE_STALE_BASE:-1}" == "0" ]] && return 1

    # 격리 워크트리에서만 한다. 라이브 저장소를 rebase 하면 다른 세션 작업이 날아간다.
    [[ "$repo" == "/tmp/aads-wt-${job_id}" ]] || return 1
    [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || return 1

    remote_sha=$(git -C "$repo" ls-remote origin "refs/heads/${remote_branch}" 2>/dev/null | awk 'NR==1{print $1}') || true
    [[ "$remote_sha" =~ ^[0-9a-f]{40}$ ]] || return 1
    git -C "$repo" fetch --quiet origin "${remote_branch}" 2>/dev/null || true
    git -C "$repo" cat-file -e "${remote_sha}^{commit}" 2>/dev/null || return 1

    base=$(git -C "$repo" merge-base "$sha" "$remote_sha" 2>/dev/null) || return 1
    [[ -n "$base" ]] || return 1

    # 옮겨 붙일 커밋 수가 많으면 하지 않는다 — 그 규모는 사람이 봐야 한다.
    n_commits=$(git -C "$repo" rev-list --count "${base}..${sha}" 2>/dev/null || echo 999)
    [[ "$n_commits" -ge 1 && "$n_commits" -le 3 ]] || return 1

    job_files=$(git -C "$repo" diff --name-only "$base" "$sha" 2>/dev/null | sort -u)
    inc_files=$(git -C "$repo" diff --name-only "$base" "$remote_sha" 2>/dev/null | sort -u)
    [[ -n "$job_files" ]] || return 1
    overlap_all=$(comm -12 <(printf '%s\n' "$job_files") <(printf '%s\n' "$inc_files"))
    overlap=$(printf '%s\n' "$overlap_all" | head -5 | grep . || true)
    if [[ -n "$overlap" ]]; then
        # 추가 전용 허용 목록 — 형식이 이상한 항목은 버린다(경로 지정자·JSON 에 들어간다).
        read -r -a append_extra <<< "${AUTO_REBASE_APPEND_ONLY_FILES:-}" || true
        for append_f in $(auto_rebase_append_only_defaults) ${append_extra[@]+"${append_extra[@]}"}; do
            [[ "$append_f" =~ ^[A-Za-z0-9._][A-Za-z0-9._/-]*$ && "$append_f" != *..* ]] || continue
            append_list+="${append_f}"$'\n'
        done
        append_list=$(printf '%s' "$append_list" | sort -u)
        other_overlap=$(comm -23 <(printf '%s\n' "$overlap_all") <(printf '%s\n' "$append_list"))
        append_overlap=$(comm -12 <(printf '%s\n' "$overlap_all") <(printf '%s\n' "$append_list"))
        if [[ -z "$other_overlap" && -n "$append_overlap" ]]; then
            append_mode="true"
            while IFS= read -r append_f; do
                [[ -n "$append_f" ]] || continue
                numstat=$(git -C "$repo" diff --no-renames --numstat "$base" "$sha" -- ":(literal)${append_f}" 2>/dev/null | head -1)
                read -r n_add n_del _ <<< "$numstat" || true
                if [[ ! "$n_add" =~ ^[0-9]+$ || "$n_del" != "0" ]]; then
                    append_mode="false"
                    append_note=" (추가 전용 아님: ${append_f} add=${n_add:-?} del=${n_del:-?})"
                    break
                fi
            done <<< "$append_overlap"
        fi
    fi
    if [[ "$append_mode" == "true" ]]; then
        log "  AUTO_REBASE_APPEND_ONLY job=$job_id append_only_overlap=$(printf '%s' "$append_overlap" | tr '\n' ',' | sed 's/,$//')" >&2
    elif [[ -n "$overlap" ]]; then
        # 조회 실패·빈 결과·job_id 형식 이상은 모두 "표식 없음" (fail-closed)
        attested=""
        if [[ "$job_id" =~ ^[a-zA-Z0-9_-]+$ ]]; then
            attested=$(db_exec "SELECT position('[REBASE-ATTESTED]' in COALESCE(review_feedback,'')) > 0 FROM pipeline_jobs WHERE job_id='${job_id}' LIMIT 1;" 2>/dev/null | tr -d '[:space:]') || attested=""
        fi
        if [[ "$attested" != "t" ]]; then
            log "  AUTO_REBASE_SKIP job=$job_id — 같은 파일을 양쪽이 건드림: $(printf '%s' "$overlap" | tr '\n' ' ')${append_note}" >&2
            return 1
        fi
        log "  AUTO_REBASE_ATTESTED job=$job_id overlap=$(printf '%s' "$overlap" | tr '\n' ' ')" >&2
        record_runner_event "$job_id" "auto_rebase_attested" "info" >/dev/null 2>&1 || true
    fi

    if ! git -C "$repo" rebase --quiet --onto "$remote_sha" "$base" "$sha" >/dev/null 2>&1; then
        git -C "$repo" rebase --abort >/dev/null 2>&1 || true
        git -C "$repo" checkout --detach "$sha" >/dev/null 2>&1 || true
        log "  AUTO_REBASE_FAIL job=$job_id — rebase 실패, 원래 SHA 로 되돌림" >&2
        return 1
    fi

    new_sha=$(git -C "$repo" rev-parse HEAD 2>/dev/null) || true
    [[ "$new_sha" =~ ^[0-9a-f]{40}$ ]] || { git -C "$repo" checkout --detach "$sha" >/dev/null 2>&1 || true; return 1; }

    # 옮겨 붙인 결과가 실제로 fast-forward 인지 확인한다. 아니면 되돌린다.
    if [[ "$(classify_push_state "$repo" "$new_sha" "$remote_branch")" != "fast_forward" ]]; then
        git -C "$repo" checkout --detach "$sha" >/dev/null 2>&1 || true
        log "  AUTO_REBASE_REVERT job=$job_id — rebase 후에도 fast-forward 가 아님" >&2
        return 1
    fi

    if [[ "$append_mode" == "true" ]]; then
        # 허용 목록 밖 경로는 승인 SHA 와 한 바이트도 달라지면 안 된다.
        while IFS= read -r append_f; do
            [[ -n "$append_f" ]] && append_excl+=(":(exclude,literal)${append_f}")
        done <<< "$append_overlap"
        want_hash=$(git -C "$repo" diff --no-renames --no-ext-diff "$base" "$sha" -- . "${append_excl[@]}" 2>/dev/null | git -C "$repo" hash-object --stdin 2>/dev/null) || want_hash=""
        got_hash=$(git -C "$repo" diff --no-renames --no-ext-diff "$remote_sha" "$new_sha" -- . "${append_excl[@]}" 2>/dev/null | git -C "$repo" hash-object --stdin 2>/dev/null) || got_hash=""
        if [[ ! "$want_hash" =~ ^[0-9a-f]{40}$ || "$want_hash" != "$got_hash" ]]; then
            git -C "$repo" checkout --detach "$sha" >/dev/null 2>&1 || true
            log "  AUTO_REBASE_REVERT job=$job_id — 허용 목록 밖 경로 내용이 승인 SHA 와 다름(append_only_overlap=$(printf '%s' "$append_overlap" | tr '\n' ',' | sed 's/,$//'))" >&2
            return 1
        fi
        record_runner_event "$job_id" "auto_rebase_append_only_overlap" "info" "auto_rebase" "" "" "" "" "{\"append_only_overlap\":\"$(printf '%s' "$append_overlap" | tr '\n' ',' | sed 's/,$//')\",\"from\":\"${sha}\",\"to\":\"${new_sha}\"}" >/dev/null 2>&1 || true
        append_note=", append_only_overlap=$(printf '%s' "$append_overlap" | tr '\n' ',' | sed 's/,$//')"
    fi

    log "  AUTO_REBASE_OK job=$job_id ${sha:0:8} -> ${new_sha:0:8} (겹친 파일 $(printf '%s' "$overlap" | grep -c .), 커밋 ${n_commits}개${append_note})" >&2
    printf '%s' "$new_sha"
    return 0
}

# ── 단일 커밋의 patch-id (AADS-RUNNER-APPROVAL-PATCHID-INHERIT) ────────────
# `git diff <sha>^ <sha> | git patch-id --stable` 의 첫 필드를 stdout 으로 낸다.
# 부모가 정확히 하나인 커밋만 계산한다 — 루트 커밋(<sha>^ 없음)·머지 커밋은
# "내용이 같다"를 증명할 수 없으므로 빈 문자열을 낸다. 실패는 항상 빈 문자열이고
# 반환값은 0 이다. 호출 측은 빈 값을 "재승인 필요" 로 읽어야 한다.
#
# 추가 전용 허용 목록(기본 HANDOVER.md + AUTO_REBASE_APPEND_ONLY_FILES) 파일은
# 문맥 줄이 rebase 로 바뀌어도 patch-id 가 흔들리면 안 된다. 그래서 이 파일들은
# 본 diff 에서 빼고, 대신 문맥 없이(-U0) 추가·삭제된 줄만 따로 patch-id 를 구해
# 합친다 — 문맥만 달라진 것은 같고, 줄 내용이 달라지면 다르다(보수적).
# 허용 목록 파일을 건드리지 않은 커밋은 종전과 완전히 같은 값이 나온다.
commit_patch_id() {
    local repo="$1" sha="$2" parents="" pid="" main_pid="" app_pid="" w=""
    local -a extra=() excl=() incl=()
    [[ -n "$repo" && "$sha" =~ ^[0-9a-f]{40}$ ]] || return 0
    git -C "$repo" cat-file -e "${sha}^{commit}" 2>/dev/null || return 0
    parents=$(git -C "$repo" rev-list --parents -n 1 "$sha" 2>/dev/null | awk '{print NF-1}') || parents=""
    [[ "$parents" == "1" ]] || return 0
    read -r -a extra <<< "${AUTO_REBASE_APPEND_ONLY_FILES:-}" || true
    for w in $(auto_rebase_append_only_defaults) ${extra[@]+"${extra[@]}"}; do
        [[ "$w" =~ ^[A-Za-z0-9._][A-Za-z0-9._/-]*$ && "$w" != *..* ]] || continue
        excl+=(":(exclude,literal)${w}")
        incl+=(":(literal)${w}")
    done
    main_pid=$(git -C "$repo" diff "${sha}^" "$sha" -- . "${excl[@]}" 2>/dev/null | git -C "$repo" patch-id --stable 2>/dev/null | awk 'NR==1{print $1}') || main_pid=""
    app_pid=$(git -C "$repo" diff -U0 "${sha}^" "$sha" -- "${incl[@]}" 2>/dev/null | git -C "$repo" patch-id --stable 2>/dev/null | awk 'NR==1{print $1}') || app_pid=""
    [[ -z "$main_pid" || "$main_pid" =~ ^[0-9a-f]{40}$ ]] || return 0
    [[ -z "$app_pid" || "$app_pid" =~ ^[0-9a-f]{40}$ ]] || return 0
    if [[ -z "$app_pid" ]]; then
        pid="$main_pid"
    elif [[ -n "$main_pid" || -n "$app_pid" ]]; then
        pid=$(printf 'main=%s app=%s' "$main_pid" "$app_pid" | git -C "$repo" hash-object --stdin 2>/dev/null) || pid=""
    fi
    [[ "$pid" =~ ^[0-9a-f]{40}$ ]] || return 0
    printf '%s' "$pid"
    return 0
}

# ── 자동 rebase 결과가 이전 CEO 승인을 상속할 수 있는가 ─────────────────
# 2026-09-30 runner-e3b882c2 는 patch-id 가 같은 SHA 4개(cd3e96f1→cddf31b8→
# 488e5764→136b739e)로 승인을 세 번 받다가 MAX_RUNTIME 7200s 에 zombie_killed 됐다.
# SHA 만 바뀌고 내용은 한 줄도 바뀌지 않았다.
#
# 상속은 **증명 가능한 조건** 에서만 한다. 하나라도 어긋나면 재승인이다.
#   - 마지막 approval_decision 이 approved 이고, 그것이 마지막 approval_requested
#     보다 뒤에 있다. 승인 SHA 는 그 approval_requested.metadata.commit_hash 다
#     (approval_decision metadata 에는 commit_hash 가 없다 — app/api/pipeline_runner.py).
#   - 승인 SHA 와 rebase SHA 가 모두 단일 커밋 변경이다(<sha>^ 가 origin/main 조상).
#     여러 커밋이면 마지막 커밋의 patch-id 만으로는 전체 내용을 증명할 수 없다.
#   - 두 patch-id 가 모두 계산되고 서로 같다.
#   - 이 잡의 누적 상속 횟수가 AADS_APPROVAL_INHERIT_MAX 미만이다.
#
# stdout: "inherit <사유> <승인SHA> <patch-id>" 또는 "reapprove <사유> <승인SHA|-> <patch-id|->"
inherit_approval_decision() {
    local job_id="$1" repo="$2" new_sha="$3"
    local max="${AADS_APPROVAL_INHERIT_MAX:-5}" approved_sha="" count="" old_pid="" new_pid="" c=""
    [[ "$max" =~ ^[0-9]+$ ]] || max=5

    approved_sha=$(db_exec "WITH req AS (
                              SELECT id, COALESCE(metadata->>'commit_hash','') AS sha
                              FROM pipeline_runner_events
                              WHERE job_id='${job_id}' AND event_type='approval_requested'
                              ORDER BY id DESC LIMIT 1),
                            dec AS (
                              SELECT id, status FROM pipeline_runner_events
                              WHERE job_id='${job_id}' AND event_type='approval_decision'
                              ORDER BY id DESC LIMIT 1)
                            SELECT req.sha FROM req, dec
                            WHERE dec.status='approved' AND dec.id > req.id;" 2>/dev/null | tr -d '[:space:]') || approved_sha=""
    if [[ ! "$approved_sha" =~ ^[0-9a-f]{40}$ ]]; then
        echo "reapprove no_approved_sha - -"
        return 0
    fi

    count=$(db_exec "SELECT COUNT(*) FROM pipeline_runner_events
                     WHERE job_id='${job_id}' AND event_type='approval_inherited_same_patch_id';" 2>/dev/null | tr -d '[:space:]') || count=""
    if [[ ! "$count" =~ ^[0-9]+$ ]]; then
        echo "reapprove inherit_count_unknown ${approved_sha} -"
        return 0
    fi
    if (( count >= max )); then
        echo "reapprove inherit_limit_exceeded(${count}/${max}) ${approved_sha} -"
        return 0
    fi

    for c in "$approved_sha" "$new_sha"; do
        if ! git -C "$repo" merge-base --is-ancestor "${c}^" origin/main 2>/dev/null; then
            echo "reapprove not_single_commit ${approved_sha} -"
            return 0
        fi
    done

    old_pid=$(commit_patch_id "$repo" "$approved_sha")
    new_pid=$(commit_patch_id "$repo" "$new_sha")
    if [[ -z "$old_pid" || -z "$new_pid" ]]; then
        echo "reapprove patch_id_unavailable ${approved_sha} -"
        return 0
    fi
    if [[ "$old_pid" != "$new_pid" ]]; then
        echo "reapprove patch_id_changed ${approved_sha} ${new_pid}"
        return 0
    fi
    echo "inherit same_patch_id ${approved_sha} ${new_pid}"
    return 0
}

# ── 지시서가 배포를 금지했는가 (AADS-RUNNER-DEPLOY-DIRECTIVE-GATE) ──────
# 0 = 금지(배포하지 마라), 1 = 제약 없음.
# 오탐(배포해도 되는데 건너뜀)은 사람이 별도 승인으로 배포하면 끝이지만,
# 미탐(금지인데 배포함)은 오늘처럼 운영 중인 안전장치를 되돌린다.
# 그래서 애매하면 건너뛰는 쪽으로 판정한다.
#
# 2026-09-18 (AADS-RUNNER-DEPLOY-FORBID-REGEX-P1): 고정 문자열 13개의 부분일치로는
# "빌드·배포 실행 금지" 처럼 트리거 단어와 금지어 사이에 다른 말이 낀 표현을 못 잡았다.
# 그래서 정규식으로 바꾸되, 트리거(배포/재기동/...)와 금지어(금지/하지 마/말라) 사이의
# 간격을 최대 12자로 좁게 묶어 무관한 문장까지 걸리는 것을 막는다.
#
# 2026-10-04 (AADS-RUNNER-PUSH-ONLY-ENFORCE): runner-9d5d8d45 지시문에
# "PUSH_ONLY. 빌드·배포·운영 migration 금지." 가 있었는데 게이트가 둘 다 놓쳐
# 07:54 KST 에 blue/green 배포가 실행됐다. 원인은 둘이다.
#   1) PUSH_ONLY 라는 구조화 선언을 아무도 읽지 않았다.
#   2) "배포" 와 "금지" 사이 간격이 12자로 묶여, "·운영 migration " (14자) 에서 빗나갔다.
# 아래 규칙은 기존 규칙에 **더하기만** 한다 — 이전에 막던 표현은 계속 막는다.
# 정규식은 줄/절 단위로 쪼갠 뒤 짧은 입력에만 적용한다(중첩 반복 금지, R-BG).
#
# 2026-10-06 (AADS-RUNNER-DEPLOY-FORBID-KO-NEGATION): GO100 runner-890f5c73 지시서의
# "## 금지\n배포·빌드·재기동·env 설정(…)·크론 변경을 하지 않는다." 가 통과해 go100.service 가
# 약 2.5분 중단됐다. 금지어가 (금지|하지 마|말라) 뿐이라 "하지 않는다/않습니다/안 한다" 부정형이
# 빠져 있었고, 트리거와 서술어 사이가 40자를 넘는 나열문은 어떤 정규식으로도 닿지 않았다.
#   1) 부정형(하지 않/하지 말/않는다/않습니다/안 한다/안 합니다)을 금지어에 더한다.
#      "배포 후 … 하지 않으면 안 된다" 같은 순서 문장은 오탐이므로 re_seq 연결어가 낀 간격을
#      건너뛴다. 이 필터가 없는 1차 정규식에는 기존 금지어에 "하지 말" 만 더한다.
#   2) "## 금지" / "금지:" / "금지 사항" 헤더 블록(다음 # 헤더 전까지)에 배포/빌드/재기동류
#      단어가 있으면 서술어와의 거리와 상관없이 금지로 본다.
#
# 2026-10-06 (AADS-RUNNER-DEPLOY-FORBID-BLOCK-OVERMATCH): 위 블록 판정이 7일 400건 재판정에서
# 허용→금지로 44건 뒤집혔다. 블록이 "완료 기준:"·"롤백:" 같은 다른 라벨 절까지 이어지고,
# "다른 서비스 재시작" 같은 한정된 금지를 배포 전체 금지로 봤기 때문이다. 블록 끝 조건과
# 한정어 제외를 더했다 — 정당한 금지(runner-890f5c73 등)는 계속 막는다.
#
# 2026-10-22 (AADS-RUNNER-DEPLOY-DIRECTIVE-GATE-FALSE-POSITIVE): 릴리스 잡(앞 20줄에
# `DEPLOY_ONLY: true`) runner-c9211761·db0342f8 이 승인 뒤 phase=push_only_by_directive 로 끝나
# 배포가 실행되지 않았다. 둘 다 본문 산문이 걸렸다 — db0342f8 은 "…배포 금지로 오인했다"(오탐을
# 설명하는 문장이 다시 오탐), c9211761 은 "배포하지 않고 중단 보고한다"·"…는 금지다" 같은 작업 규칙 문장.
# 결정: 헤더의 `DEPLOY_ONLY: true` 자체가 배포 의도의 정책 선언이므로(DEPLOY_POLICY: bluegreen 이
# 있든 없든) 본문 산문 스캔을 생략하고 1(제약 없음)을 돌려준다. 단 정책 선언 줄(PUSH_ONLY 선언,
# DEPLOY_POLICY: push_only/none/block 등)이 같이 있으면 선언끼리 충돌이므로 0(금지)을 유지한다.
# DEPLOY_ONLY 가 아닌 일반 잡의 산문 판정은 그대로다(미탐이 오탐보다 위험하다는 원칙).
#
# 로캘 고정: `.{0,12}`·`[^\n]{0,40}` 의 간격은 LC_ALL=C 에서 문자가 아니라 바이트로 센다(한글 1자=3바이트).
# 실측: "배포는 이번 작업에서 아무 관련 없는 항목이라서 금지" 는 C 에서 ALLOW, C.UTF-8 에서 FORBID.
# 러너·테스트·셸의 판정이 로캘에 따라 갈리지 않도록 함수 안에서 C.UTF-8 로 고정한다.
instruction_forbids_deploy() {
    local LC_ALL=C.UTF-8
    local text="$1" lowered="" scrubbed="" line="" clause="" rest="" gap="" trigger="" sep="" nl=$'\n'
    # 릴리스 잡 예외. is_deploy_only_instruction 과 같은 규칙(앞 20줄, 줄 시작, 대소문자 구분)을 쓴다 — 한쪽만 고치지 마라.
    local rel_n=0 rel_line="" rel_low="" rel_deploy_only=0 rel_conflict=0 rel_stop=0
    local re_rel_deploy_only='^[[:space:]]*DEPLOY_ONLY[[:space:]]*:[[:space:]]*true([^[:alnum:]_]|$)'
    local re_rel_stop='^[[:space:]>*#-]*(no_auto_deploy|stop_at_awaiting_approval)([[:space:]]*:[[:space:]]*(true|yes|1|on))?[[:space:]]*$'
    # push_only 는 `push_only: true` 류 대입이거나 그 줄에 단어 하나만 있을 때만 선언이다.
    # 뒤에 한국어/영어 부정어가 붙은 줄("push_only 아님")은 선언이 아니다(runner.push_only_negation_misread).
    local re_rel_push_decl='^[[:space:]>*#-]*push[_[:space:]-]?only[[:space:]*`]*([:=][[:space:]*`]*(true|yes|1|on)([^[:alnum:]_]|$)|[[:space:][:punct:]]*$)'
    local re_rel_push_true='push[_[:space:]-]?only[[:space:]]*[:=][[:space:]]*(true|yes|1|on)([^[:alnum:]_]|$)'
    local re_rel_push_off='push[_-]?only[[:space:]]*[:=][[:space:]]*(false|no|0|off)([^[:alnum:]_]|$)'
    local re_rel_policy_forbid='^[[:space:]>*#-]*(deploy(ment)?|release)[_[:space:]-]?policy[[:space:]]*[:=][[:space:]]*(push[_[:space:]-]?only|commit[_[:space:]-]?only|no[_[:space:]-]?deploy|forbid(den)?|deny|denied|none|block(ed)?)([^[:alnum:]_]|$)'
    # 배포 허용 DEPLOY_POLICY 키워드 상수 (AADS-RUNNER-DEPLOY-POLICY-PUSH-UNTIL-GATE-20261111)
    # app/services/e2e_verify.py instruction_is_push_only() 와 반드시 동기화한다.
    local re_push_until='(커밋|commit|push|푸시)[^\n]{0,6}까지'
    local re_policy_decl='^[[:space:]>*#-]*(deploy(ment)?|release)[_[:space:]-]?policy[[:space:]]*[:=][[:space:]]*(.*)$'
    local re_policy_tok="^[[:space:]\`'\"\\*#>-]*([^[:space:]():;,\`'\"\\.]+)"
    local re_policy_allowed='^(bluegreen|blue-green|blue_green|deploy|release|lane|standard|auto|reload(-api|_api)?|approval(_[[:alnum:]_]+)?|ceo(_[[:alnum:]_]+)?|장중|실매매|표준)$'
    local re_push_input='^[[:space:]>*#-]*push[_[:space:]-]?only([^[:alnum:]_]|$)'
    while IFS= read -r rel_line || [[ -n "$rel_line" ]]; do
        rel_n=$((rel_n + 1))
        if (( rel_n <= 20 )) && [[ "$rel_line" =~ $re_rel_deploy_only ]]; then
            rel_deploy_only=1
        fi
        rel_low="${rel_line,,}"
        if (( rel_n <= 20 )) && [[ "$rel_low" =~ $re_rel_stop ]]; then
            rel_stop=1
        fi
        if [[ "$rel_low" =~ $re_policy_decl ]]; then
            local pol_val="${BASH_REMATCH[3]}"
            if [[ "$pol_val" =~ $re_push_until ]]; then
                rel_conflict=1
            else
                local pol_tok=""
                if [[ "$pol_val" =~ $re_policy_tok ]]; then
                    pol_tok="${BASH_REMATCH[1],,}"
                fi
                if [[ -z "$pol_tok" ]] || ! [[ "$pol_tok" =~ $re_policy_allowed ]]; then
                    rel_conflict=1
                elif [[ "$rel_low" =~ $re_rel_push_true ]] && ! [[ "$rel_low" =~ $re_rel_push_off ]]; then
                    # 허용 정책 줄 안의 `PUSH_ONLY: true` 도 선언 충돌이다(DEPLOY_ONLY 예외로 덮지 않는다).
                    rel_conflict=1
                fi
            fi
        elif [[ "$rel_low" =~ $re_rel_push_decl ]] && ! [[ "$rel_low" =~ $re_rel_push_off ]]; then
            rel_conflict=1
        elif [[ "$rel_low" =~ $re_push_input ]] && [[ "$rel_low" =~ $re_push_until ]] && ! [[ "$rel_low" =~ $re_rel_push_off ]]; then
            rel_conflict=1
        fi
    done <<< "$text"
    if (( rel_deploy_only && ! rel_conflict )); then
        return 1
    fi
    if (( ! rel_deploy_only && rel_stop )); then
        return 0
    fi
    # DEPLOY_POLICY가 있으면 기존 게이트의 판정 입력을 선언 관련 줄로만 좁힌다.
    local policy_input="" policy_scan="" policy_line="" has_policy_line=0 has_forbidden_policy=0
    local re_push_assign='push[_-]?only[[:space:]]*[:=][[:space:]]*(true|yes|1|on)([^[:alnum:]_]|$)'
    local re_deploy_input='^[[:space:]>*#-]*deploy(ment)?[[:space:]]*[:=]'
    while IFS= read -r policy_line || [[ -n "$policy_line" ]]; do
        policy_scan=$(printf '%s' "$policy_line" | tr '[:upper:]' '[:lower:]')
        if [[ "$policy_scan" =~ $re_policy_decl ]]; then
            has_policy_line=1
            policy_input+="${policy_line}"$'\n'
            local p_val="${BASH_REMATCH[3]}"
            if [[ "$p_val" =~ $re_push_until ]]; then
                has_forbidden_policy=1
            else
                local p_tok=""
                if [[ "$p_val" =~ $re_policy_tok ]]; then
                    p_tok="${BASH_REMATCH[1],,}"
                fi
                if [[ -z "$p_tok" ]] || ! [[ "$p_tok" =~ $re_policy_allowed ]]; then
                    has_forbidden_policy=1
                fi
            fi
        elif [[ "$policy_scan" =~ $re_push_input ]] || [[ "$policy_scan" =~ $re_push_assign ]] || [[ "$policy_scan" =~ $re_deploy_input ]]; then
            policy_input+="${policy_line}"$'\n'
            if [[ "$policy_scan" =~ $re_push_until ]] && ! [[ "$policy_scan" =~ $re_rel_push_off ]]; then
                has_forbidden_policy=1
            fi
        fi
    done <<< "$text"
    if (( has_forbidden_policy )); then
        return 0
    fi
    if (( has_policy_line )); then
        text="$policy_input"
    fi
    local re_sep='[_[:space:]-]?' re_bullet='^[[:space:]>*#-]*' re_word='([^[:alnum:]_]|$)'
    local re_off_push='push[_-]?only[[:space:]]*[:=][[:space:]]*(false|no|0|off)([^[:alnum:]_]|$)'
    local re_push_any='(^|[^[:alnum:]_])push[_-]?only([^[:alnum:]_]|$)'
    local re_push_line="${re_bullet}push[[:space:]]+only${re_word}"
    local re_policy_val="(push${re_sep}only|commit${re_sep}only|no${re_sep}deploy|forbid(den)?|deny|denied|none|block(ed)?)${re_word}"
    local re_policy="${re_bullet}(deploy(ment)?|release)${re_sep}policy[[:space:]]*[:=][[:space:]]*${re_policy_val}"
    local re_deploy_off="${re_bullet}deploy(ment)?[[:space:]]*[:=][[:space:]]*(false|no|off|0|forbid(den)?|deny|denied|none)${re_word}"
    local re_neg='(금지|하지[[:space:]]*(마|말|않)|않는다|않습니다|안[[:space:]]*(한다|합니다)|말라)'
    local re_wide="(배포|재기동|deploy)([^${nl}]{0,40})${re_neg}"
    local re_block_head='^[[:space:]>*-]*#*[[:space:]]*[*]*(금지|금지[[:space:]]*사항)[*]*[[:space:]]*([:：]|$)'
    local re_block_end='^[[:space:]]*#'
    local re_block_word='(배포|빌드|재기동|재시작|deploy|restart)'
    local re_block_hard='(배포|빌드|재기동|deploy)'
    local re_block_label='^[^[:space:][:digit:][:punct:]]([^[:space:][:punct:][:digit:]]|[ ()/]|·){0,19}(:|：)'
    local re_qual_pre='(^|[[:space:][:punct:]])(다른|무관한?|추가|기타|타)([[:space:]]+[^[:space:],;·、]+){0,2}[[:space:]]*$'
    local re_qual_post='^(은|는|이|가)?[[:space:]]*[0-9n]+[[:space:]]*회[[:space:]]*이상'
    local in_block=0 blank_run=0 is_head=0 chk="" bpre="" bpost="" bm=""
    local re_seq='(후|뒤|이후|다음|하되|하고|하며|하면|전에|먼저|then|after|before)'
    [[ -n "$text" ]] || return 1
    lowered=$(printf '%s' "$text" | tr '[:upper:]' '[:lower:]')
    if [[ "$lowered" =~ (배포|재기동|빌드.{0,4}배포|deploy).{0,12}(금지|하지[[:space:]]*(마|말)|말라) ]]; then
        return 0
    fi
    if [[ "$lowered" =~ (커밋|push)[[:space:]]*까지만 ]]; then
        return 0
    fi
    if [[ "$lowered" =~ do[[:space:]_-]*not[[:space:]_-]*deploy ]] || [[ "$lowered" =~ no[[:space:]_-]*deploy ]]; then
        return 0
    fi

    # 구조화 선언: PUSH_ONLY / DEPLOY_POLICY: push_only / DEPLOY: false.
    # "PUSH_ONLY: false" 처럼 명시적으로 끈 표기만 제외한다(그 외 애매한 것은 막는다).
    scrubbed="$lowered"
    while [[ "$scrubbed" =~ $re_off_push ]]; do
        scrubbed="${scrubbed/"${BASH_REMATCH[0]}"/ }"
    done
    # "push_only 아님/해제/not …" 은 선언이 아니므로 줄 안 어디에 있든 지운다(runner.push_only_negation_midline).
    # 부정어가 바로 뒤에 붙은 묶음만 지운다. DEPLOY_POLICY 제한값 줄(re_policy)은 건드리지 않는다.
    # 줄 단위 짧은 입력 + 중첩 반복 없음(R-BG). 한 줄당 최대 8번만 지운다.
    local re_push_neg_line='(^|[^[:alnum:]_])push[_[:space:]-]?only[[:space:]]*[:=]?[[:space:]]*(아님|아니|아닙|없음|해제|(not|no|false|off)([^[:alnum:]_]|$))' neg_out="" neg_n=0 neg_m=""
    local re_push_neg_double='^[[:space:]]*(아님|아니|아닙|하지[[:space:]]*(않|못|마|말)|않|안[[:space:]]|못)'
    while IFS= read -r line || [[ -n "$line" ]]; do
        if ! [[ "$line" =~ $re_policy ]]; then
            neg_n=0
            while (( neg_n < 8 )) && [[ "$line" =~ $re_push_neg_line ]]; do
                neg_m="${BASH_REMATCH[0]}"
                # "해제 아님", "해제하지 않는다" 는 부정이 한 번 더 붙은 제한이므로 지우지 않는다.
                if [[ "${BASH_REMATCH[2]}" == "해제" ]] && [[ "${line#*"$neg_m"}" =~ $re_push_neg_double ]]; then
                    break
                fi
                line="${line/"$neg_m"/ }"
                neg_n=$((neg_n + 1))
            done
        fi
        neg_out+="${line}${nl}"
    done <<< "$scrubbed"
    scrubbed="$neg_out"
    if [[ "$scrubbed" =~ $re_push_any ]]; then
        return 0
    fi
    while IFS= read -r line || [[ -n "$line" ]]; do
        if [[ "$line" =~ $re_push_line ]] || [[ "$line" =~ $re_policy ]] || [[ "$line" =~ $re_deploy_off ]]; then
            return 0
        fi
    done <<< "$scrubbed"

    # 금지 헤더 블록: "## 금지", "금지:", "금지 사항" 다음 줄부터 블록 끝까지.
    # 헤더와 같은 줄에 적힌 내용("금지: 배포 …")도 블록에 포함한다.
    # 블록 끝: # 헤더 / 빈 줄 2개 / 들여쓰기·불릿 없는 다른 라벨 줄("완료 기준:", "롤백:" …).
    # 한정어가 붙은 단어("다른 서비스 재시작", "재시작 2회 이상")는 배포 전체 금지로 보지 않고,
    # 본문 줄의 restart 단독 언급은 배포·빌드·재기동·deploy 가 같은 줄에 있을 때만 센다.
    while IFS= read -r line || [[ -n "$line" ]]; do
        is_head=0
        if [[ "$line" =~ $re_block_head ]]; then
            in_block=1
            blank_run=0
            is_head=1
            chk="${line:${#BASH_REMATCH[0]}}"
        elif (( in_block )); then
            if [[ "$line" =~ $re_block_end ]]; then
                in_block=0
                continue
            fi
            if [[ -z "${line//[[:space:]]/}" ]]; then
                blank_run=$((blank_run + 1))
                if (( blank_run >= 2 )); then
                    in_block=0
                fi
                continue
            fi
            blank_run=0
            if [[ "$line" =~ $re_block_label ]]; then
                in_block=0
                continue
            fi
            chk="$line"
        else
            continue
        fi
        rest="$chk"
        while [[ "$rest" =~ $re_block_word ]]; do
            bm="${BASH_REMATCH[0]}"
            bpre="${rest%%"$bm"*}"
            bpost="${rest#*"$bm"}"
            rest="$bpost"
            if [[ "$bpre" =~ $re_qual_pre ]] || [[ "$bpost" =~ $re_qual_post ]]; then
                continue
            fi
            if [[ "$bm" == "restart" ]] && (( ! is_head )) && ! [[ "$chk" =~ $re_block_hard ]]; then
                continue
            fi
            return 0
        done
    done <<< "$lowered"

    # 긴 한글 문구: 같은 절 안에서 트리거와 금지어 사이를 40자까지 허용한다.
    # "배포 후 … 하지 마" 처럼 순서/연결어가 낀 간격은 별개 문장으로 보고 건너뛴다.
    clause="$lowered"
    for sep in '.' '!' '?' ';' '。'; do
        clause="${clause//"$sep"/$nl}"
    done
    while IFS= read -r line || [[ -n "$line" ]]; do
        rest="$line"
        while [[ "$rest" =~ $re_wide ]]; do
            trigger="${BASH_REMATCH[1]}"
            gap="${BASH_REMATCH[2]}"
            if ! [[ "$gap" =~ $re_seq ]]; then
                return 0
            fi
            rest="${rest#*"$trigger"}"
        done
    done <<< "$clause"
    return 1
}

# 승인 시점/빌드 직전에 지시서를 DB 에서 다시 읽는다. 조회 실패·빈 값을 "제약 없음" 으로
# 해석하면 안 된다 — 그러면 DB 순단 한 번이 배포 허용이 된다(fail-closed).
# stdout=지시서, rc 0=읽음 / 1=확인 불가.
read_job_instruction_strict() {
    local job_id="$1" attempt=0 out="" rc=0
    [[ "$job_id" =~ ^[a-zA-Z0-9_-]+$ ]] || return 1
    while (( attempt < ${DEPLOY_DIRECTIVE_LOOKUP_ATTEMPTS:-3} )); do
        attempt=$((attempt + 1))
        rc=0
        out=$(db_exec "SELECT COALESCE(instruction,'') FROM pipeline_jobs WHERE job_id='${job_id}';" 2>/dev/null) || rc=$?
        if [[ "$rc" -eq 0 && -n "${out//[[:space:]]/}" ]]; then
            printf '%s' "$out"
            return 0
        fi
        (( attempt < ${DEPLOY_DIRECTIVE_LOOKUP_ATTEMPTS:-3} )) && sleep "${DEPLOY_DIRECTIVE_LOOKUP_RETRY_SLEEP:-2}"
    done
    return 1
}

verify_isolated_job_worktree() {
    local job_id="$1" repo="$2" expected_main="$3"
    local expected_path="/tmp/aads-wt-${job_id}" repo_root common_dir main_root
    repo_root=$(git -C "$repo" rev-parse --show-toplevel 2>/dev/null) || return 1
    main_root=$(git -C "$expected_main" rev-parse --show-toplevel 2>/dev/null) || return 1
    common_dir=$(git -C "$repo" rev-parse --git-common-dir 2>/dev/null) || return 1
    [[ "$repo_root" == "$expected_path" ]] || return 1
    [[ "$repo_root" != "$main_root" ]] || return 1
    [[ "$(git -C "$repo" rev-parse --is-inside-work-tree 2>/dev/null)" == "true" ]] || return 1
    [[ -n "$common_dir" ]]
}

ensure_approved_job_worktree() {
    local job_id="$1" worktree_dir="$2" main_workdir="$3" expected_sha="$4"
    if verify_isolated_job_worktree "$job_id" "$worktree_dir" "$main_workdir"; then
        return 0
    fi
    [[ "$expected_sha" =~ ^[0-9a-f]{40}$ ]] || return 1
    git -C "$main_workdir" cat-file -e "${expected_sha}^{commit}" 2>/dev/null || return 1
    _reap_job_temp_pg "$job_id" || true
    _reap_job_test_containers "$job_id" || true
    if [[ -e "$worktree_dir" ]]; then
        git -C "$main_workdir" worktree remove "$worktree_dir" --force >/dev/null 2>&1 || rm -rf "$worktree_dir" 2>/dev/null || true
    fi
    git -C "$main_workdir" worktree add --detach "$worktree_dir" "$expected_sha" >/dev/null 2>&1 || return 1
    verify_isolated_job_worktree "$job_id" "$worktree_dir" "$main_workdir" || return 1
    log "  WORKTREE_RESTORED_FOR_DEPLOY: $worktree_dir sha=$expected_sha"
    return 0
}

# ─── SHARED-BLOCK BEGIN: job_diff_contract ────────────────────────────
# 이 블록은 pipeline-runner.sh 와 review-hold-sweeper.sh 에 **같은 본문으로**
# 복제된다. 공유 파일을 source 하지 않는 이유는 순환 의존 때문이다 —
# 러너 스크립트는 최상단에서 flock 을 잡고 말미에서 main 을 호출하므로,
# 스위퍼가 그것을 source 하면 스위퍼가 러너를 기동시킨다. 반대로 러너가
# 스위퍼를 source 하면 스위퍼의 flock/배치가 러너 안에서 돈다.
# 그래서 복제하되 갈라지지 못하게 막는다: 두 사본이 한 바이트라도 달라지면
# tests/unit/test_review_hold_commit_gap.py 가 즉시 실패한다.
#
# JOB_DIFF_EXCLUDE_SPECS
#   리뷰·저장용 diff 에서 뺄 러너 산출물 pathspec — 이 배열이 유일한 정의다.
#   .runner_full_diff.patch 는 러너가 사람 보라고 워크트리에 남기는 파일이라, 추적돼
#   있던 시절 삭제분 1,040줄이 45000B 상한을 혼자 다 써서 실제 코드가 리뷰어에게
#   안 보였다(2026-10-08 NTV2 runner-66f6cd82/023e89ff/2236f40d).
#   git add 에는 ':(exclude)' 를 쓰지 않는다(.gitignore 파일이면 rc=1) — git diff 는 안전하다.
# capture_job_diff_text
#   러너가 pipeline_jobs.git_diff 에 저장하는 값을 그대로 만든다
#   (base..HEAD 45000B + 미커밋 5000B, base 가 없거나 HEAD 와 같으면 50000B).
#   스위퍼는 이 함수로 워크트리를 다시 읽어 "검수받은 diff 와 같은가" 를 본다.
#   파일별로 이어 붙인다: 코드 파일 → 대용량 순삭제(본문 대신 `# [stat-only]` 한 줄)
#   → 문서·설정·lock 순. 상한에 걸리면 끝에 `# [TRUNCATED] 상한 N바이트 — 생략된 파일: …`
#   을 붙인다(이 줄은 상한 바이트에 포함하지 않는다).
#   파일 단위 git 호출은 상한에 닿기 전까지만 한다 — 이후 파일은 numstat 목록만으로 생략 처리.
#   `|| true` 는 게으름이 아니다 — 개별 git 호출이 실패해도 이미 모은 앞부분을 버리면 안 된다.
# normalize_job_diff
#   두 diff 가 같은 변경인지 비교하기 위한 정규화. blob 해시(index 줄)와
#   CR·줄끝 공백·빈 줄만 지운다. 내용 줄은 건드리지 않는다 — 여기서 과하게
#   지우면 "다른 변경" 이 "같다" 로 통과해 검수받지 않은 코드가 승인 큐로 샌다.
#   마지막 awk 는 끝줄 개행을 한 벌로 맞춘다. DB 에서 읽은 값(psql 이 개행을
#   덧붙인다)과 워크트리에서 읽은 값(명령치환이 개행을 지운다)을 그대로 해시하면
#   내용이 같아도 늘 달라진다.
# resolve_job_base_sha
#   러너의 pre_exec_sha(워크트리 생성 시점 HEAD)는 DB 에 남지 않는다.
#   워크트리는 origin/main 에서 detach 로 만들어지므로 분기점(merge-base)이
#   그 값과 같다.
JOB_DIFF_EXCLUDE_SPECS=(':(exclude).runner_full_diff.patch' ':(exclude)RESULT-*.md')

# 0=문서·설정·lock(뒤로 보낸다), 1=코드
_job_diff_is_code() {
    case "${1##*/}" in
        *.md|*.rst|*.txt|*.adoc|*.json|*.yml|*.yaml|*.toml|*.ini|*.cfg|*.conf|*.lock|*.sum|*.snap|*.csv|.gitignore|.gitattributes|LICENSE*) return 1 ;;
    esac
    return 0
}

# stdout: 파일별로 이은 diff (최대 $2 바이트 + 끝의 TRUNCATED 줄). 나머지 인자는 git diff 범위 인자.
_job_diff_render() {
    local repo="$1" cap="$2"
    shift 2
    local LC_ALL=C
    local add="" del="" path="" piece="" entry="" kind="" body="" line=""
    local out="" remaining="$cap" truncated=0 sep=0 take=0 n_omitted=0 listed=""
    local -a code=() docs=() stat_only=() queue=() omitted=()
    while IFS=$'\t' read -r -d '' add del path; do
        [[ -n "$path" ]] || continue
        if [[ "$add" == "0" && "$del" =~ ^[0-9]+$ && "$del" -ge 200 ]]; then
            stat_only+=("S${del} ${path}")
        elif _job_diff_is_code "$path"; then
            code+=("P${path}")
        else
            docs+=("P${path}")
        fi
    done < <(git -C "$repo" diff --numstat -z --no-renames "$@" -- . "${JOB_DIFF_EXCLUDE_SPECS[@]}" 2>/dev/null)
    queue=(${code[@]+"${code[@]}"} ${stat_only[@]+"${stat_only[@]}"} ${docs[@]+"${docs[@]}"})

    local i
    for (( i = 0; i < ${#queue[@]}; i++ )); do
        entry="${queue[i]}"
        kind="${entry:0:1}"
        body="${entry:1}"
        if [[ "$kind" == "S" ]]; then
            path="${body#* }"
            piece="# [stat-only] ${path} | -${body%% *} (pure deletion, body omitted)"
        else
            path="$body"
            if (( truncated )); then
                omitted+=("$path")
                continue
            fi
            piece=$(git --literal-pathspecs -C "$repo" diff --no-renames "$@" -- "$path" 2>/dev/null) || piece=""
            [[ -n "$piece" ]] || continue
        fi
        sep=0
        [[ -n "$out" ]] && sep=1
        if (( ${#piece} + sep <= remaining )); then
            out+="${out:+$'\n'}${piece}"
            remaining=$(( remaining - ${#piece} - sep ))
            continue
        fi
        truncated=1
        take=$(( remaining - sep ))
        if [[ "$kind" == "P" ]] && (( take >= 2000 )); then
            # 잘린 마지막 UTF-8 문자는 DB 경계(sql_escape)가 아니라 여기서 버린다.
            line=$(printf '%s' "${piece:0:take}" | iconv -f UTF-8 -t UTF-8 -c 2>/dev/null) || line="${piece:0:take}"
            out+="${out:+$'\n'}${line}"
            omitted+=("${path}(일부만 포함)")
        else
            omitted+=("$path")
        fi
        remaining=0
    done

    if (( ${#omitted[@]} > 0 )); then
        n_omitted=${#omitted[@]}
        for (( i = 0; i < n_omitted && i < 50; i++ )); do
            listed+="${listed:+, }${omitted[i]}"
        done
        (( n_omitted > 50 )) && listed+=" (외 $(( n_omitted - 50 ))개 생략)"
        out+="${out:+$'\n'}# [TRUNCATED] 상한 ${cap}바이트 — 생략된 파일: ${listed}"
    fi
    printf '%s' "$out"
    return 0
}

# stdout: 산출물 제외 후 전체 diff 바이트 수 (절단 고지용)
_job_diff_full_bytes() {
    local repo="$1"
    shift
    git -C "$repo" diff --no-renames "$@" -- . "${JOB_DIFF_EXCLUDE_SPECS[@]}" 2>/dev/null | wc -c | tr -d '[:space:]'
    return 0
}

# i-t-a(`git add -N`)가 실패해도 신규 파일이 리뷰 입력에서 빠지지 않게 하는 안전망.
# 2026-10-11 NTV2 runner-e4b91c0b/f3b14f84/eba41d50: 옛 코드(quotePath 수정 전)가 도는
# 프로세스에서 한글 파일명 하나 때문에 add -N 배치가 통째로 실패해 신규 5개가 diff 에서
# 사라졌다. 추적되지 않은 파일(--others)은 i-t-a 가 성공했다면 존재할 수 없으므로,
# 남아 있다는 것 자체가 누락 신호다. 내용을 `git diff --no-index` 로 직접 붙인다.
# stdout: 붙일 텍스트(없으면 빈 값). $2=이 구간 상한 바이트, $3=이미 만든 텍스트.
_job_diff_untracked_fallback() {
    local repo="$1" cap="$2" have="${3:-}"
    local LC_ALL=C
    local path="" piece="" out="" remaining=0 take=0
    remaining=$(( cap - ${#have} ))
    (( remaining > 0 )) || return 0
    while IFS= read -r -d '' path; do
        [[ -n "$path" && -f "$repo/$path" && ! -L "$repo/$path" ]] || continue
        piece=$(cd "$repo" && git -c core.quotePath=false diff --no-index --no-color -- /dev/null "$path" 2>/dev/null) || piece="${piece:-}"
        [[ -n "$piece" ]] || continue
        piece="# [untracked-fallback] ${path}"$'\n'"${piece}"
        if (( ${#piece} + 1 > remaining )); then
            take=$(( remaining - 1 ))
            (( take >= 200 )) || break
            piece=$(printf '%s' "${piece:0:take}" | iconv -f UTF-8 -t UTF-8 -c 2>/dev/null) || piece="${piece:0:take}"
            out+="${out:+$'\n'}${piece}"
            break
        fi
        out+="${out:+$'\n'}${piece}"
        remaining=$(( remaining - ${#piece} - 1 ))
    done < <(git -C "$repo" -c core.quotePath=false ls-files -z --others --exclude-standard -- . "${JOB_DIFF_EXCLUDE_SPECS[@]}" 2>/dev/null)
    printf '%s' "$out"
    return 0
}

capture_job_diff_text() {
    local repo="$1" base_sha="${2:-}"
    local head_sha="" diff_text="" uncommitted="" fallback=""
    head_sha=$(git -C "$repo" rev-parse HEAD 2>/dev/null) || head_sha=""
    if [[ -n "$base_sha" && -n "$head_sha" && "$base_sha" != "$head_sha" ]]; then
        diff_text=$(_job_diff_render "$repo" 45000 "${base_sha}..${head_sha}") || true
        uncommitted=$(_job_diff_render "$repo" 5000 HEAD) || true
        fallback=$(_job_diff_untracked_fallback "$repo" 5000 "$uncommitted") || true
        if [[ -n "$fallback" ]]; then
            uncommitted="${uncommitted}${uncommitted:+
}${fallback}"
        fi
        if [[ -n "${uncommitted//[[:space:]]/}" ]]; then
            diff_text="${diff_text}
${uncommitted}"
        fi
    else
        diff_text=$(_job_diff_render "$repo" 50000 HEAD) || true
        fallback=$(_job_diff_untracked_fallback "$repo" 50000 "$diff_text") || true
        if [[ -n "$fallback" ]]; then
            diff_text="${diff_text}${diff_text:+
}${fallback}"
        fi
    fi
    printf '%s' "$diff_text"
    return 0
}

normalize_job_diff() {
    sed -e 's/\r$//' \
        -e 's/[[:space:]]*$//' \
        -e '/^index [0-9a-f]\{4,\}\.\./d' \
        -e '/^similarity index /d' \
        -e '/^dissimilarity index /d' \
      | sed -e '/^$/d' \
      | awk '{ print }'
    return 0
}

resolve_job_base_sha() {
    local repo="$1" base=""
    base=$(git -C "$repo" merge-base HEAD origin/main 2>/dev/null) || base=""
    [[ -n "$base" ]] || base=$(git -C "$repo" merge-base HEAD main 2>/dev/null) || base=""
    [[ "$base" =~ ^[0-9a-f]{40}$ ]] || base=""
    printf '%s' "$base"
    return 0
}
# ─── SHARED-BLOCK END: job_diff_contract ──────────────────────────────

# ─── DIFF_BODY:withhold ───────────────────────────────────────────────
# 비밀값 제거 작업의 diff 는 삭제 줄에 실제 값이 있다. 지시서 머리말(앞 20줄)에 표시한 작업만
# 채팅·DB·패치 파일에 본문 대신 파일 통계와 해시를 남긴다. AI 검수 입력은 원본 그대로다.
instruction_withholds_diff_body() {
    local head_lines=""
    head_lines=$(head -n 20 <<< "${1:-}")
    grep -qiE '^DIFF_BODY:[[:space:]]*withhold[[:space:]]*$' <<< "$head_lines"
}

# rc 0=표시됨 / 1=표시 없음 / 2=지시서 확인 불가(호출부는 본문을 쓰지 않는다)
job_withholds_diff_body() {
    local instruction=""
    instruction=$(read_job_instruction_strict "$1") || return 2
    instruction_withholds_diff_body "$instruction" || return 1
    return 0
}

# stdout: 파일별 `diff --git` 헤더와 줄 수, 마지막에 원본 sha256·바이트 수.
# 헤더와 러너 표지 줄의 경로만 옮긴다 — 본문·@@·함수명 문맥은 어느 것도 복사하지 않는다.
withhold_diff_body() {
    local text="${1:-}" sha="" bytes=""
    sha=$(printf '%s' "$text" | sha256sum | awk '{print $1}')
    bytes=$(printf '%s' "$text" | wc -c | tr -d '[:space:]')
    printf '%s\n' "$text" | LC_ALL=C awk '
        function note(header, label) {
            if (!(header in seen)) { seen[header] = 1; order[++n] = header; name[header] = label }
        }
        function synth(path) { return "diff --git a/" path " b/" path }
        /^diff --git / {
            cur = $0; hunk = 0
            label = $0; sub(/^diff --git a\//, "", label); sub(/ b\/.*/, "", label)
            note(cur, label); next
        }
        /^# \[stat-only\] / {
            cur = ""; hunk = 0
            path = $0; sub(/^# \[stat-only\] /, "", path)
            gone = 0
            if (match(path, / \| -[0-9]+ \(pure deletion.*$/)) {
                gone = substr(path, RSTART + 4) + 0
                path = substr(path, 1, RSTART - 1)
            }
            stat_path[++ns] = path; stat_del[ns] = gone; next
        }
        /^# \[TRUNCATED\] / {
            cur = ""; hunk = 0
            list = $0; sub(/^.*생략된 파일: /, "", list)
            count = split(list, parts, ",")
            for (i = 1; i <= count; i++) {
                path = parts[i]
                sub(/^ */, "", path); sub(/ *\(외 [0-9]*개 생략\)$/, "", path); sub(/\(일부만 포함\)$/, "", path)
                if (path != "") trunc_path[++nt] = path
            }
            next
        }
        /^# / { cur = ""; hunk = 0; next }
        cur == "" { next }
        /^@@/ { hunk = 1; next }
        hunk && /^\+/ { added[cur]++; next }
        hunk && /^-/ { removed[cur]++ }
        END {
            for (i = 1; i <= ns; i++) {
                h = synth(stat_path[i]); note(h, stat_path[i]); removed[h] += stat_del[i]
            }
            for (i = 1; i <= nt; i++) {
                h = synth(trunc_path[i])
                if (!(h in seen)) { note(h, trunc_path[i]); unknown[h] = 1 }
            }
            for (i = 1; i <= n; i++) {
                h = order[i]
                print h
                if (h in unknown) print "# [withheld] " name[h] " | +? -?"
                else print "# [withheld] " name[h] " | +" (added[h] + 0) " -" (removed[h] + 0)
            }
        }'
    printf '# [withheld] sha256=%s bytes=%s\n' "$sha" "$bytes"
}

# 검수 요청 행(code_review_requests.diff)의 원본 본문을 요약으로 바꾼다. 종료 상태 행만 건드리고
# payload_sha256 은 그대로 둔다. queued/running 행은 서버가 아직 읽으므로 남기고 기록한다.
sanitize_withheld_review_requests() {
    local job_id="$1" summary="$2" pending=""
    [[ "$job_id" =~ ^[a-zA-Z0-9_-]+$ ]] || return 0
    db_update "UPDATE code_review_requests SET diff=$(sql_escape "$summary"), updated_at=NOW()
               WHERE job_id='${job_id}' AND status IN ('completed','failed')
                 AND diff !~ '(?n)^# \[withheld\] sha256=';"
    pending=$(db_exec "SELECT count(*) FROM code_review_requests WHERE job_id='${job_id}' AND status IN ('queued','running');" 2>/dev/null) || pending="unknown"
    pending="${pending//[[:space:]]/}"
    if [[ "$pending" != "0" ]]; then
        log "  WITHHELD_REVIEW_ROWS_PENDING job=$job_id count=${pending:-unknown} — queued/running 행의 diff 원본이 남아 있음"
    fi
    return 0
}

# review_hold 로 보낼 리뷰 flag_category 의 유일한 정의 — 모든 분기(ai_review 본 경로·rebase 후 재리뷰)가 이 함수를 쓴다.
# 인프라 장애 4종 + REVIEW_DIFF_TRUNCATED(diff 절단만이 사유인 반려 — 재검수해도 같으므로 원 세션이 판정).
# 스위퍼의 INFRA_CATEGORIES 에는 REVIEW_DIFF_TRUNCATED 를 넣지 않는다(자동 재검수 대상 제외).
review_category_is_hold() {
    case "${1:-}" in
        REVIEW_API_UNAVAILABLE|REVIEW_MODEL_NO_RESPONSE|REVIEW_PARSER_FAILURE|REVIEW_TIMEOUT|REVIEW_DIFF_TRUNCATED)
            return 0 ;;
    esac
    return 1
}

# AADS-RUNNER-REVIEW-DIFF-TRUNCATION (2026-09-30): capture_job_diff_text 는 45000/5000/
# 50000B 에서 조용히 자른다. 리뷰어는 앞부분만 보고 "뒤에 있어야 할 파일이 없다"고
# 반려했다(runner-0e9ce12d/0f81541a/67757d58). 잘렸다는 사실과 전체 변경 파일 목록을
# 리뷰 요청 본문에만 앞머리로 붙인다. 공유 블록의 출력은 DB git_diff 와 스위퍼의
# drift 비교 기준이라 건드리지 않는다 — 여기서 만든 앞머리는 저장하지 않는다.
# 상한은 공유 블록(capture_job_diff_text)에만 둔다 — 여기서는 `# [TRUNCATED]` 줄로 잘림을 판정한다(단위 테스트가 대조).
review_diff_stat_section() {
    local repo="$1" title="$2"
    shift 2
    local stat="" shown="" file_count=""
    stat=$(git -C "$repo" diff --stat=200 --no-renames "$@" -- . "${JOB_DIFF_EXCLUDE_SPECS[@]}" 2>/dev/null) || stat=""
    [[ -n "$stat" ]] || return 0
    if [[ $(printf '%s' "$stat" | wc -c) -le 6000 ]]; then
        printf 'DIFFSTAT (%s — 절단 없음)\n%s\n' "$title" "$stat"
        return 0
    fi
    # 잘린 마지막 줄(반쪽 경로·깨진 UTF-8)은 버린다. 파일 수는 잘리지 않은 출력에서 센다.
    shown=$(head -c 6000 <<< "$stat" | sed '$d')
    file_count=$(git -C "$repo" diff --name-only --no-renames "$@" -- . "${JOB_DIFF_EXCLUDE_SPECS[@]}" 2>/dev/null | wc -l | tr -d '[:space:]')
    printf 'DIFFSTAT (%s — 앞부분만)\n%s\n[DIFFSTAT TRUNCATED — 파일 %s개]\n' "$title" "$shown" "${file_count:-0}"
    return 0
}

review_diff_truncation_notice() {
    local full_bytes="$1" included_bytes="$2"
    printf '[DIFF TRUNCATED] 전체 %sB 중 앞 %sB 만 아래에 포함됨. 아래 diff 에 특정 파일이 보이지 않는 것은 "그 파일이 없다"는 뜻이 아니다. 변경 파일 전체 목록은 바로 아래 DIFFSTAT 을 근거로 판정하라.\n' \
        "$full_bytes" "$included_bytes"
    return 0
}

# stdout: 잘렸으면 앞머리(고지 + diffstat + 구분선), 잘리지 않았으면 빈 출력.
# 잘림 판정은 캡처 결과의 `# [TRUNCATED]` 줄이 기준이다 — 상한 숫자는 capture_job_diff_text
# 한 곳에만 둔다. 세 번째 인자로 이미 캡처한 git_diff 를 받으면 다시 만들지 않는다.
build_review_diff_prefix() {
    local repo="$1" base_sha="${2:-}"
    local captured=""
    if [[ $# -ge 3 ]]; then
        captured="$3"
    else
        captured=$(capture_job_diff_text "$repo" "$base_sha") || captured=""
    fi
    grep -q '^# \[TRUNCATED\] ' <<< "$captured" || return 0

    local head_sha="" full_bytes=0 included_bytes=0 c_full=0 u_full=0
    head_sha=$(git -C "$repo" rev-parse HEAD 2>/dev/null) || head_sha=""
    included_bytes=$(grep -v '^# \[\(TRUNCATED\|stat-only\)\] ' <<< "$captured" | wc -c | tr -d '[:space:]') || included_bytes=0
    local stat_text=""
    if [[ -n "$base_sha" && -n "$head_sha" && "$base_sha" != "$head_sha" ]]; then
        c_full=$(_job_diff_full_bytes "$repo" "${base_sha}..${head_sha}") || c_full=0
        u_full=$(_job_diff_full_bytes "$repo" HEAD) || u_full=0
        full_bytes=$(( c_full + u_full ))
        stat_text=$(review_diff_stat_section "$repo" "전체 변경 파일" "${base_sha}..${head_sha}")
        if (( u_full > 0 )); then
            stat_text="${stat_text}
$(review_diff_stat_section "$repo" "미커밋 변경 — git diff HEAD --stat" HEAD)"
        fi
    else
        full_bytes=$(_job_diff_full_bytes "$repo" HEAD) || full_bytes=0
        stat_text=$(review_diff_stat_section "$repo" "전체 변경 파일" HEAD)
    fi
    printf '%s\n%s\n%s\n=== DIFF (원문 시작) ===\n' \
        "$(review_diff_truncation_notice "$full_bytes" "$included_bytes")" \
        'diff 가 잘렸다. 생략 파일 목록을 근거로 "구현 없음" 판정을 하지 말 것.' \
        "$stat_text"
    return 0
}

# 정확한 되돌리기(REVERT_OF) 검증 — 지시서 `REVERT_OF: <sha 7~40자>` 줄이 있을 때만 후보가 된다.
# `git show <sha>` 의 patch-id 와, 이번 작업 diff(base→HEAD) 를 뒤집은 patch-id 를 sha 커밋이 건드린
# 파일 집합으로 한정해 비교한다. 정확히 같을 때만 stdout 에 {"sha","patch_id","files"} JSON 한 줄을 낸다.
# 표식이 없거나 sha 를 못 찾거나 한 줄이라도 다르면 빈 출력(= 리뷰어는 종전 하드게이트 그대로).
# 파일 집합 밖의 변경(결과 문서 등)은 비교하지 않고 리뷰어의 종전 게이트가 판정한다.
# 사용: revert_of_verified_json <repo> <base_sha> <instruction>
# (JOB_DIFF_EXCLUDE_SPECS 배열을 쓴다 — 러너 본문에서는 이미 정의돼 있다)
revert_of_verified_json() {
    local repo="$1" base_sha="$2" instruction="$3"
    [[ -n "$repo" && -n "$base_sha" ]] || return 0
    local doc_sha=""
    doc_sha=$(printf '%s\n' "$instruction" \
        | sed -nE 's/^[[:space:]>*-]*REVERT_OF:[[:space:]]*`?([0-9a-fA-F]{7,40})`?[[:space:]]*$/\1/p' | head -n1) || doc_sha=""
    [[ -n "$doc_sha" ]] || return 0
    local full_sha=""
    full_sha=$(git -C "$repo" rev-parse --verify -q "${doc_sha}^{commit}" 2>/dev/null) || return 0
    [[ "$full_sha" =~ ^[0-9a-f]{40}$ ]] || return 0
    # 러너가 원래 diff 에서 빼는 산출물(JOB_DIFF_EXCLUDE_SPECS: .runner_full_diff.patch, RESULT-*.md)은
    # 원본 커밋 쪽에서도 뺀다. 안 빼면 러너가 복원·재작성한 산출물 때문에 정확한 revert 가 불일치한다.
    local -a _excl=("${JOB_DIFF_EXCLUDE_SPECS[@]}")
    local files=()
    mapfile -d '' -t files < <(git -C "$repo" show --format= --name-only -z "$full_sha" -- . "${_excl[@]}" 2>/dev/null)
    [[ ${#files[@]} -gt 0 ]] || return 0
    local sha_pid="" rev_pid=""
    sha_pid=$(git -C "$repo" show "$full_sha" -- . "${_excl[@]}" 2>/dev/null | git -C "$repo" patch-id --stable 2>/dev/null | awk 'NR==1{print $1}') || sha_pid=""
    [[ -n "$sha_pid" ]] || return 0
    rev_pid=$(git -C "$repo" --literal-pathspecs diff HEAD "$base_sha" -- "${files[@]}" 2>/dev/null | git -C "$repo" patch-id --stable 2>/dev/null | awk 'NR==1{print $1}') || rev_pid=""
    [[ -n "$rev_pid" && "$rev_pid" == "$sha_pid" ]] || return 0
    # jq 없이 만든다(검증 함수는 최소 의존: git/awk/sed 만). 경로의 \ " 탭만 이스케이프한다.
    local f esc json_files=""
    for f in "${files[@]}"; do
        esc=${f//\\/\\\\}; esc=${esc//\"/\\\"}; esc=${esc//$'\t'/\\t}
        json_files+="${json_files:+,}\"${esc}\""
    done
    printf '{"sha":"%s","patch_id":"%s","files":[%s]}\n' "$full_sha" "$sha_pid" "$json_files"
}

# git_diff 텍스트에서 변경 파일 목록(쉼표 구분)을 뽑는다. diff 헤더 외에
# 본문이 생략된 파일(# [stat-only])과 상한으로 잘린 파일(# [TRUNCATED] 목록)도 넣는다.
job_diff_changed_files() {
    local text="$1"
    {
        grep '^diff --git' <<< "$text" | sed -e 's/^diff --git a\///' -e 's/ b\/.*//' || true
        grep '^# \[stat-only\] ' <<< "$text" | sed -e 's/^# \[stat-only\] //' -e 's/ | -[0-9]* (pure deletion.*$//' || true
        grep '^# \[TRUNCATED\] ' <<< "$text" | sed -e 's/^.*생략된 파일: //' | tr ',' '\n' \
            | sed -e 's/^ *//' -e 's/ *(외 [0-9]*개 생략)$//' -e 's/(일부만 포함)$//' || true
    } | sed '/^$/d' | awk '!seen[$0]++' | tr '\n' ',' | sed 's/,$//'
}

# 서버 재시작/러너 종료로 재큐잉된 적이 있는 job 인가 (review_feedback 의 재큐잉 표지).
job_was_requeued() {
    local job_id="$1" flag=""
    [[ "$job_id" =~ ^runner-[0-9a-zA-Z_-]+$ ]] || return 1
    flag=$(db_exec "SELECT CASE WHEN position('[SERVER_RESTART_REQUEUE]' in COALESCE(review_feedback,'')) > 0
                                 OR position('[RUNNER_SHUTDOWN_REQUEUE]' in COALESCE(review_feedback,'')) > 0
                           THEN 1 ELSE 0 END FROM pipeline_jobs WHERE job_id='${job_id}';" 2>/dev/null) || flag=""
    flag="${flag//[[:space:]]/}"
    [[ "$flag" == "1" ]]
}

# 재큐잉 job 의 워크트리에서 지시서 밖 변경(추가/미추적 파일 포함)을 찾는다.
# 2026-10-06 이전 실행이 재생성된 경로의 다른 main 커밋을 자기 산출물로 읽었고,
# 신규 파일(A)을 제외한 검사는 관계없는 DR02 파일 4개를 통과시켰다.
# HANDOVER.md 는 지시서 밖 변경으로 세지 않는다 — R-001(2026-10-08 개정)상 커밋에서
# 자동 제외되고(commit_job_worktree_for_approval), RUNNER_ALLOW_HANDOVER_MD=1 일 때만
# 커밋되는데 그 경우는 예전과 같이 허용한다. 위반 파일은 되돌리거나 지우지 않고 보존한다.
# stdout: 위반 경로(한 줄에 하나). 반환: 0=위반 없음/적용 대상 아님, 1=위반 있음.
# 끄는 법: RUNNER_REQUEUE_SCOPE_GUARD=0
requeue_scope_violations() {
    local job_id="$1" worktree_dir="$2" instruction="$3" pre_exec_sha="${4:-}"
    [[ "${RUNNER_REQUEUE_SCOPE_GUARD:-1}" == "1" ]] || return 0
    job_was_requeued "$job_id" || return 0
    local changed="" committed="" untracked="" head_sha="" path base dir violations=""
    changed=$(git -C "$worktree_dir" diff --name-only --diff-filter=ADMRT HEAD 2>/dev/null) || changed=""
    head_sha=$(git -C "$worktree_dir" rev-parse HEAD 2>/dev/null) || head_sha=""
    if [[ "$pre_exec_sha" =~ ^[0-9a-f]{40}$ && -n "$head_sha" && "$pre_exec_sha" != "$head_sha" ]]; then
        committed=$(git -C "$worktree_dir" diff --name-only --diff-filter=ADMRT "${pre_exec_sha}..${head_sha}" 2>/dev/null) || committed=""
    fi
    untracked=$(git -C "$worktree_dir" ls-files --others --exclude-standard 2>/dev/null) || return 1
    while IFS= read -r path; do
        [[ -n "$path" ]] || continue
        case "$path" in
            .runner_full_diff.patch|HANDOVER.md|*/HANDOVER.md) continue ;;
        esac
        base="${path##*/}"
        dir="${path%/*}"
        [[ "$instruction" == *"$path"* || "$instruction" == *"$base"* ]] && continue
        [[ "$path" == */* && "$instruction" == *"$dir"* ]] && continue
        violations+="${path}"$'\n'
    done < <(printf '%s\n%s\n%s\n' "$changed" "$committed" "$untracked" | sed '/^[[:space:]]*$/d' | sort -u)
    [[ -z "$violations" ]] && return 0
    printf '%s' "$violations"
    return 1
}

# Applied only to worker children, preserving any inherited Git config entries.
runner_worker_git_env() {
    local count="${GIT_CONFIG_COUNT:-0}"
    [[ "$count" =~ ^[0-9]+$ ]] || count=0
    RUNNER_WORKER_GIT_ENV=("AADS_RUNNER_PHASE=worker" "GIT_CONFIG_COUNT=$((count + 3))"
        "GIT_CONFIG_KEY_${count}=remote.origin.pushurl" "GIT_CONFIG_VALUE_${count}=no-push://worker-phase-blocked"
        "GIT_CONFIG_KEY_$((count + 1))=url.no-push://blocked/.pushInsteadOf" "GIT_CONFIG_VALUE_$((count + 1))=git@github.com:"
        "GIT_CONFIG_KEY_$((count + 2))=url.no-push://blocked/.pushInsteadOf" "GIT_CONFIG_VALUE_$((count + 2))=https://github.com/")
    local i key value
    for ((i=0; i<count; i++)); do
        key="GIT_CONFIG_KEY_${i}"; value="GIT_CONFIG_VALUE_${i}"
        RUNNER_WORKER_GIT_ENV+=("${key}=${!key-}" "${value}=${!value-}")
    done
}

runner_record_worker_remote_head() {
    local job="$1" repo="$2" base="$3" head remote
    [[ -n "$repo" ]] || return 0
    head=$(git -C "$repo" rev-parse --verify HEAD 2>/dev/null) || return 0
    [[ "$head" != "$base" ]] || return 0
    remote=$(timeout 15 git -C "$repo" ls-remote origin refs/heads/main 2>/dev/null | awk 'NR==1 {print $1}') || return 0
    [[ "$remote" =~ ^[0-9a-f]{40}$ ]] || return 0
    if ! git -C "$repo" cat-file -e "${remote}^{commit}" 2>/dev/null; then
        timeout 15 git -C "$repo" fetch --quiet --no-tags origin refs/heads/main 2>/dev/null || return 0
    fi
    if git -C "$repo" merge-base --is-ancestor "$head" "$remote" 2>/dev/null; then
        record_runner_event "$job" "worker_commit_reached_remote" "running" "claude_code_work" "" "" "" "" "{\"worker_head\":\"${head}\",\"remote_main\":\"${remote}\"}"
    fi
    return 0
}

# HEAD 변경만으로 워커 산출물임을 증명하지 못한다. 재큐잉이 경로를 새 main으로
# 재생성하면 이전 실행의 base와 다른 clean HEAD가 생긴다. 공용 main에 이미 포함된
# HEAD나 base와 무관한 HEAD를 채택하지 않는다. 전체 attempt fencing의 대체는 아니다.
verify_worker_commit_provenance() {
    local repo="$1" base_sha="$2" head_sha="$3" ref ref_sha ancestor_rc have_main=0
    [[ "$base_sha" =~ ^[0-9a-f]{40}$ && "$head_sha" =~ ^[0-9a-f]{40}$ ]] || return 1
    git -C "$repo" cat-file -e "${base_sha}^{commit}" 2>/dev/null || return 1
    [[ "$base_sha" != "$head_sha" ]] || return 0
    git -C "$repo" merge-base --is-ancestor "$base_sha" "$head_sha" 2>/dev/null || return 1
    for ref in refs/remotes/origin/main refs/heads/main; do
        ref_sha=$(git -C "$repo" rev-parse --verify "${ref}^{commit}" 2>/dev/null) || continue
        have_main=1
        ancestor_rc=0
        git -C "$repo" merge-base --is-ancestor "$head_sha" "$ref_sha" 2>/dev/null || ancestor_rc=$?
        # 0: 공용 main에 이미 포함됨. 1 이외 오류도 provenance 확인 불가다.
        [[ "$ancestor_rc" -eq 1 ]] || return 1
    done
    [[ "$have_main" -eq 1 ]]
}

# 계약: stdout 은 40자 hex commit SHA 단 하나만 낸다 — 호출부가
# `approval_commit_sha=$(commit_job_worktree_for_approval ...)` 로 그대로
# 캡처한다. 정보성 로그는 반드시 stderr(`log ... >&2`)로 보내라 — 2026-09-18
# runner-09a6fe14 가 stdout 오염(로그 한 줄이 SHA 앞에 섞임)으로
# approval_commit_sha_mismatch 처리돼 죽었다.
commit_job_worktree_for_approval() {
    local job_id="$1" session_id="$2" worktree_dir="$3" main_workdir="$4" instruction="$5"
    local pre_exec_sha="${6:-}"
    # 검증(격리·provenance·scope·stage)이 어디서 실패해도 워커가 만든 커밋은 ref 로 남긴다.
    command -v runner_artifact_pin >/dev/null 2>&1 && runner_artifact_pin "$job_id" "$worktree_dir" "$pre_exec_sha" || true
    if ! verify_isolated_job_worktree "$job_id" "$worktree_dir" "$main_workdir"; then
        _fail_job "$job_id" "$session_id" "approval_worktree_not_isolated" "BLOCK: awaiting_approval 거부 — runner isolated worktree 검증 실패 (${worktree_dir})"
        return 1
    fi
    local provenance_head
    provenance_head=$(git -C "$worktree_dir" rev-parse HEAD 2>/dev/null) || provenance_head=""
    if ! verify_worker_commit_provenance "$worktree_dir" "$pre_exec_sha" "$provenance_head"; then
        _fail_job "$job_id" "$session_id" "approval_commit_provenance_mismatch" \
            "awaiting_approval 거부 — 작업 시작 base와 현재 HEAD의 산출물 소유권 확인 불가(워크트리/파일 보존): base=${pre_exec_sha} head=${provenance_head}"
        return 1
    fi
    # .runner_full_diff.patch 는 사람이 보라고 워크트리에 남기는 파일이다. .gitignore 와
    # 무관하게(과거 커밋을 체크아웃해 추적 상태로 돌아온 경우 포함) 커밋에 넣지 않는다.
    # 재큐잉을 거친 job 이면 지시서가 언급하지 않은 파일의 변경을 스테이징 전에 막는다.
    # 파일을 되돌리거나 지우지 않는다 — 차단하고 보고할 뿐이며 워크트리는 그대로 남는다.
    local scope_violations=""
    if scope_violations=$(requeue_scope_violations "$job_id" "$worktree_dir" "$instruction" "$pre_exec_sha"); then
        :
    else
        local scope_list
        scope_list=$(printf '%s\n' "$scope_violations" | head -20 | tr '\n' ',' | sed 's/,$//')
        _fail_job "$job_id" "$session_id" "approval_requeue_scope_violation" \
            "awaiting_approval 거부 — 재큐잉 job 의 워크트리에 지시서 밖 파일 변경이 있음(워크트리 보존, 자동 되돌림 없음): ${scope_list:0:900}"
        return 1
    fi
    # stderr 를 버리면 실패 원인이 영영 남지 않는다 — 2026-10-02 GO100 4건이
    # 같은 approval_commit_stage_failed 로 끝났는데 git 의 오류 문구가 없어 원인 확정이 불가능했다.
    local stage_err stage_rc=0
    stage_err=$(mktemp "/tmp/pipeline-approval-stage-${job_id}.err.XXXXXX")
    { git -C "$worktree_dir" add -A -- . && { git -C "$worktree_dir" reset -q -- .runner_full_diff.patch || true; }; } >/dev/null 2>"$stage_err" || stage_rc=$?
    command -v stage_allowed_ignored_files >/dev/null 2>&1 && stage_allowed_ignored_files "$job_id" "$worktree_dir" "$instruction" || true
    if [[ "$stage_rc" -ne 0 ]]; then
        local stage_msg
        stage_msg=$(head -c 1024 "$stage_err" | tr -d '\r' | mask_git_diagnostics | head -c 1024)
        record_git_diagnostics "$job_id" "approval_commit_stage_failed" "$worktree_dir" "$stage_rc" "" "$stage_msg" >/dev/null
        rm -f "$stage_err"
        _fail_job "$job_id" "$session_id" "approval_commit_stage_failed" "awaiting_approval 거부 — runner worktree stage 실패 (rc=${stage_rc}): ${stage_msg:-stderr 없음}"
        return 1
    fi
    rm -f "$stage_err"
    # 커밋 직전 가드 (2026-10-08 NTV2 b370fa33·8935cc89: 한 번 추적되면 영구히 커밋에 끼어든다).
    # 러너 산출물 .runner_full_diff.patch 가 스테이징에 남아 있으면 HEAD 상태로 되돌린다 —
    # 추적 중이면 변경 0건, 미추적이면 목록에서 제외. 추적 해제(삭제 커밋)는 대상 저장소의
    # 별도 작업이라 여기서 하지 않는다. 되돌리지 못하면 커밋하지 않는다.
    if ! git -C "$worktree_dir" diff --cached --quiet -- .runner_full_diff.patch 2>/dev/null; then
        log "  RUNNER_PATCH_ARTIFACT_STAGED_GUARD job=$job_id — .runner_full_diff.patch 가 스테이징되어 있어 제외" >&2
        if git -C "$worktree_dir" cat-file -e "HEAD:.runner_full_diff.patch" 2>/dev/null; then
            git -C "$worktree_dir" reset -q HEAD -- .runner_full_diff.patch >/dev/null 2>&1 || true
        else
            git -C "$worktree_dir" rm --cached -q --ignore-unmatch -- .runner_full_diff.patch >/dev/null 2>&1 || true
        fi
        if ! git -C "$worktree_dir" diff --cached --quiet -- .runner_full_diff.patch 2>/dev/null; then
            _fail_job "$job_id" "$session_id" "approval_commit_stage_failed" "awaiting_approval 거부 — .runner_full_diff.patch 를 스테이징에서 제외하지 못함(워크트리 보존)"
            return 1
        fi
    fi
    # R-001 (2026-10-08 개정): 핸드오버는 DB 에만 기록한다. 2026-10-08 origin/main 커밋 10건 중
    # 6건이 HANDOVER.md 를 건드려 병행 러너 stale_base 가 반복됐다(runner-da20bef8, runner-8abceeea).
    # HANDOVER.md 변경은 스테이징에서만 뺀다 — 워크트리 파일은 그대로 둔다.
    # RUNNER_ALLOW_HANDOVER_MD=1 이면 예전처럼 커밋한다.
    if [[ "${RUNNER_ALLOW_HANDOVER_MD:-0}" != "1" ]]; then
        local _ho_path _ho_lines _ho_files="" _ho_total=0 _ho_still=0
        while IFS= read -r _ho_path; do
            case "$_ho_path" in
                HANDOVER.md|*/HANDOVER.md) ;;
                *) continue ;;
            esac
            _ho_lines=$(git -C "$worktree_dir" diff --cached --numstat -- "$_ho_path" 2>/dev/null | awk '{ if ($1 ~ /^[0-9]+$/) a += $1; if ($2 ~ /^[0-9]+$/) d += $2 } END { print a + d + 0 }')
            if git -C "$worktree_dir" cat-file -e "HEAD:${_ho_path}" 2>/dev/null; then
                git -C "$worktree_dir" reset -q HEAD -- "$_ho_path" >/dev/null 2>&1 || true
            else
                git -C "$worktree_dir" rm --cached -q --ignore-unmatch -- "$_ho_path" >/dev/null 2>&1 || true
            fi
            if ! git -C "$worktree_dir" diff --cached --quiet -- "$_ho_path" 2>/dev/null; then
                _ho_still=1
                continue
            fi
            _ho_total=$((_ho_total + ${_ho_lines:-0}))
            _ho_files+="${_ho_files:+,}\"$(printf '%s' "$_ho_path" | tr -d '"\\')\":${_ho_lines:-0}"
            log "  HANDOVER_MD_EXCLUDED job=$job_id file=$_ho_path lines=${_ho_lines:-0} — 스테이징에서 제외(워크트리 보존, 핸드오버는 DB)" >&2
        done < <(git -C "$worktree_dir" -c core.quotePath=false diff --cached --name-only 2>/dev/null)
        if [[ "$_ho_still" -eq 1 ]]; then
            _fail_job "$job_id" "$session_id" "approval_commit_stage_failed" "awaiting_approval 거부 — HANDOVER.md 를 스테이징에서 제외하지 못함(워크트리 보존)"
            return 1
        fi
        if [[ -n "$_ho_files" ]]; then
            record_runner_event "$job_id" "handover_md_excluded" "info" "" "" "" "" "" "{\"files\":{${_ho_files}},\"lines\":${_ho_total}}" >/dev/null 2>&1 || true
        fi
    fi
    # 러너 공용 루트 RESULT.md 는 커밋하지 않는다(2026-11-17, AADS-RUNNER-RESULT-MD-EXCLUDE-20261117).
    # RESULT.md 변경은 스테이징에서만 뺀다 — 워크트리 파일은 그대로 둔다.
    local _res_path _res_lines _res_files="" _res_total=0 _res_still=0
    while IFS= read -r _res_path; do
        case "$_res_path" in
            RESULT.md) ;;
            *) continue ;;
        esac
        _res_lines=$(git -C "$worktree_dir" diff --cached --numstat -- "$_res_path" 2>/dev/null | awk '{ if ($1 ~ /^[0-9]+$/) a += $1; if ($2 ~ /^[0-9]+$/) d += $2 } END { print a + d + 0 }')
        if git -C "$worktree_dir" cat-file -e "HEAD:${_res_path}" 2>/dev/null; then
            git -C "$worktree_dir" reset -q HEAD -- "$_res_path" >/dev/null 2>&1 || true
        else
            git -C "$worktree_dir" rm --cached -q --ignore-unmatch -- "$_res_path" >/dev/null 2>&1 || true
        fi
        if ! git -C "$worktree_dir" diff --cached --quiet -- "$_res_path" 2>/dev/null; then
            _res_still=1
            continue
        fi
        _res_total=$((_res_total + ${_res_lines:-0}))
        _res_files+="${_res_files:+,}\"$(printf '%s' "$_res_path" | tr -d '"\\')\":${_res_lines:-0}"
        log "  RESULT_MD_EXCLUDED job=$job_id file=$_res_path lines=${_res_lines:-0} — 스테이징에서 제외(워크트리 보존)" >&2
    done < <(git -C "$worktree_dir" -c core.quotePath=false diff --cached --name-only 2>/dev/null)
    if [[ "$_res_still" -eq 1 ]]; then
        _fail_job "$job_id" "$session_id" "approval_commit_stage_failed" "awaiting_approval 거부 — RESULT.md 를 스테이징에서 제외하지 못함(워크트리 보존)"
        return 1
    fi
    if [[ -n "$_res_files" ]]; then
        record_runner_event "$job_id" "result_md_excluded" "info" "" "" "" "" "" "{\"files\":{${_res_files}},\"lines\":${_res_total}}" >/dev/null 2>&1 || true
    fi
    # 워커가 격리 워크트리 안에서 자기 변경을 이미 커밋해 두는 경우가 있다.
    # 그러면 스테이징에 남는 것이 없어 git commit 이 1 을 반환하고, 그것을
    # 실패로 처리하면 멀쩡한 산출물이 통째로 버려진다 — 2026-09-17 13:08 KST
    # runner-66b4d212(GO100, 리뷰 0.96 APPROVE)가 그렇게 error 로 끝났고
    # 43줄짜리 결과물은 detached HEAD 에 남아 아무도 회수하지 않았다.
    # 새 커밋이 필요 없을 뿐이므로 그 HEAD 를 승인 커밋으로 채택한다.
    # 정말 아무 일도 하지 않은 잡(HEAD 가 작업 시작 SHA 그대로)만 실패다.
    local adopted_sha="" deploy_only_no_commit=0
    if git -C "$worktree_dir" diff --cached --quiet 2>/dev/null; then
        adopted_sha=$(git -C "$worktree_dir" rev-parse HEAD 2>/dev/null || true)
        if [[ ! "$adopted_sha" =~ ^[0-9a-f]{40}$ || -z "$pre_exec_sha" ]]; then
            adopted_sha=""
        elif [[ "$adopted_sha" == "$pre_exec_sha" ]]; then
            # DEPLOY_ONLY job 은 정의상 코드 변경/커밋을 만들지 않으므로
            # HEAD == pre_exec_sha 가 정상이다 — "아무 일도 하지 않은 잡" 판정에서 제외한다.
            if is_deploy_only_instruction "$instruction"; then
                deploy_only_no_commit=1
            else
                adopted_sha=""
            fi
        fi
    fi
    if [[ -n "$adopted_sha" && "$deploy_only_no_commit" -eq 1 ]]; then
        log "  DEPLOY_ONLY_APPROVAL_NO_COMMIT job=$job_id sha=$adopted_sha (DEPLOY_ONLY, 변경 없음 — 커밋 생략)" >&2
        record_runner_event "$job_id" "deploy_only_approval_no_commit" "running" "deploy_only_no_commit" "" "" "" "" "{\"deploy_only\":true,\"changed_files\":0}" >/dev/null
    elif [[ -n "$adopted_sha" ]]; then
        log "  APPROVAL_COMMIT_ADOPTED_EXISTING job=$job_id sha=$adopted_sha (워커가 워크트리에서 이미 커밋)" >&2
    else
        local commit_msg commit_out commit_err exit_code=0
        # Normalize before truncation: a raw instruction slice can leave a lone
        # character on a separate line, which the unchanged commit-msg hook rejects.
        commit_msg=$(printf '%s' "$instruction" | python3 -c '
import re
import sys
import unicodedata

def clean(value):
    return " ".join("".join(
        " " if unicodedata.category(c).startswith("C") else c
        for c in value
    ).split())

META = re.compile(
    r"^(GOAL_ID|MILESTONE_ID|ALLOW_DUP_JOB|PUSH_ONLY|DEPLOY_POLICY|DEPLOY_ONLY|TARGET|TARGET_FILES"
    r"|PRIORITY|SIZE|APPROVAL|TASK_ID|AUTO_REWORK_OF|AUTO_REWORK_ROUND|REWORK_OF|SUPERSEDES)(?=[: \t]|$)"
)

def cut(text, limit=80):
    if len(text) <= limit:
        return text
    head = text[:limit]
    if text[limit].isspace():
        return head.rstrip()
    space = head.rfind(" ")
    return head[:space].rstrip() if space >= limit // 2 else head.rstrip()

instruction = sys.stdin.read()
title = ""
body = []
for line in instruction.splitlines():
    line = clean(line)
    match = re.match(r"^TITLE:[ \t]*(.*)$", line)
    if match and match.group(1).strip():
        title = match.group(1)
        break
    if line and not META.match(line):
        body.append(line)
summary = cut(title or " ".join(body)) or "작업 변경 반영"
print("fix(pipeline-runner): " + clean(sys.argv[1]) + " — " + summary)
' "$job_id") || return 1
        commit_out=$(mktemp "/tmp/pipeline-approval-commit-${job_id}.out.XXXXXX")
        commit_err=$(mktemp "/tmp/pipeline-approval-commit-${job_id}.err.XXXXXX")
        ALLOW_AUTH_COMMIT=1 git -C "$worktree_dir" commit -m "$commit_msg" >"$commit_out" 2>"$commit_err" || exit_code=$?
        if [[ "$exit_code" -ne 0 ]]; then
            local detail
            detail=$(record_git_diagnostics "$job_id" "approval_commit_failed" "$worktree_dir" "$exit_code" "$(tail -20 "$commit_out")" "$(tail -20 "$commit_err")")
            _fail_job "$job_id" "$session_id" "approval_commit_failed" "awaiting_approval 거부 — commit 실패: ${detail:0:1000}"
            rm -f "$commit_out" "$commit_err"
            return 1
        fi
        rm -f "$commit_out" "$commit_err"
    fi
    # 워커가 워크트리 안에서 직접 커밋한 이력에 이 파일 변경이 섞였으면 base 상태로 되돌리는
    # 커밋을 한 개 얹어 base..HEAD 순변경을 0 으로 만든다(워커 커밋은 재작성하지 않는다).
    local _patch_diff_rc=0
    if [[ "$pre_exec_sha" =~ ^[0-9a-f]{40}$ ]]; then
        git -C "$worktree_dir" diff --quiet "$pre_exec_sha" HEAD -- .runner_full_diff.patch >/dev/null 2>&1 || _patch_diff_rc=$?
    fi
    if [[ "$_patch_diff_rc" -ne 0 ]]; then
        log "  RUNNER_PATCH_ARTIFACT_IN_HISTORY_GUARD job=$job_id base=${pre_exec_sha:0:8} — 커밋에 섞인 .runner_full_diff.patch 변경을 base 상태로 복원" >&2
        local _patch_restore_ok=1
        if git -C "$worktree_dir" cat-file -e "${pre_exec_sha}:.runner_full_diff.patch" 2>/dev/null; then
            git -C "$worktree_dir" checkout -q "$pre_exec_sha" -- .runner_full_diff.patch >/dev/null 2>&1 || _patch_restore_ok=0
        else
            git -C "$worktree_dir" rm -q -f --ignore-unmatch -- .runner_full_diff.patch >/dev/null 2>&1 || _patch_restore_ok=0
        fi
        if [[ "$_patch_restore_ok" -eq 1 ]]; then
            ALLOW_AUTH_COMMIT=1 git -C "$worktree_dir" commit -q -m "Pipeline-Runner: ${job_id} — .runner_full_diff.patch 를 base 상태로 복원(러너 산출물 제외)" >/dev/null 2>&1 || _patch_restore_ok=0
        fi
        if [[ "$_patch_restore_ok" -ne 1 ]] || ! git -C "$worktree_dir" diff --quiet "$pre_exec_sha" HEAD -- .runner_full_diff.patch >/dev/null 2>&1; then
            _fail_job "$job_id" "$session_id" "approval_commit_failed" "awaiting_approval 거부 — 커밋 이력의 .runner_full_diff.patch 변경을 복원하지 못함(워크트리 보존)"
            return 1
        fi
    fi
    local commit_sha head_sha
    commit_sha=$(git -C "$worktree_dir" rev-parse HEAD 2>/dev/null || true)
    head_sha=$(git -C "$worktree_dir" rev-parse HEAD 2>/dev/null || true)
    if [[ ! "$commit_sha" =~ ^[0-9a-f]{40}$ || "$commit_sha" != "$head_sha" ]]; then
        _fail_job "$job_id" "$session_id" "approval_commit_sha_invalid" "awaiting_approval 거부 — commit SHA 비어 있음 또는 worktree HEAD 불일치"
        return 1
    fi
    db_update "UPDATE pipeline_jobs
               SET commit_hash=$(sql_escape "$commit_sha"),
                   logs=COALESCE(logs, '[]'::jsonb) || jsonb_build_array(jsonb_build_object(
                       'ts', NOW()::text, 'event', 'approval_commit_ready',
                       'commit_sha', $(sql_escape "$commit_sha"), 'worktree_path', $(sql_escape "$worktree_dir")
                   )), updated_at=NOW()
               WHERE job_id='${job_id}';"
    command -v runner_artifact_pin >/dev/null 2>&1 && runner_artifact_pin "$job_id" "$worktree_dir" "$pre_exec_sha" || true
    printf '%s' "$commit_sha"
}

# 지시서 ALLOWED_FILES 에 "명시된" 경로만 뽑는다(한 줄에 하나). 헤더 줄 본문과 이어지는 불릿(-,*,숫자.) 줄을 읽고,
# 와일드카드(* ? [ ]), 절대경로, '..', 디렉터리(끝 '/') 는 버린다 — 명시된 파일 경로만 git add -f 대상이 될 수 있다.
# 한글 등 UTF-8 경로·확장자 없는 파일(Makefile)·숨김 경로(.github/workflows/x.yml)도 인식한다.
# python 소스는 C locale 안전을 위해 ASCII 로 둔다.
instruction_allowed_file_paths() {
    printf '%s' "$1" | python3 -c '
import re, sys
# ASCII-only source (C locale safe); read/write UTF-8 bytes explicitly.
text = sys.stdin.buffer.read().decode("utf-8", "replace").splitlines()
out, active, block = [], False, False
for line in text:
    if re.match(r"^[\s#>*`-]*ALLOWED_FILES\b", line):
        active, block = True, False
        body = line.split(":", 1)[1] if ":" in line else ""
    elif re.match(r"^[\s#>*`-]*\ud5c8\uc6a9\s*(?:\ud30c\uc77c|\uacbd\ub85c)", line):
        # current instruction format: "## <Korean: allowed files>" header, paths on the following lines until a blank/heading line
        active, block = True, True
        body = line.split(":", 1)[1] if ":" in line else ""
    elif active and block and line.strip() and not line.lstrip().startswith("#"):
        body = line
    elif active and not block and re.match(r"^\s*(?:[-*]|\d+[.)])\s+", line):
        body = line
    else:
        active = block = False
        continue
    for tok in re.split(r"[\s,;`\x27\"()<>|]+", body):
        tok = tok.rstrip(".:")
        # \w matches unicode letters/digits (Korean paths); extensionless files (Makefile) and dot-prefixed paths (.github) allowed.
        # prose words are harmless: stage_allowed_ignored_files re-checks exists/untracked/ignored.
        if not re.fullmatch(r"[\w@+.][\w@+./\-]*", tok):
            continue
        if tok.endswith("/") or ".." in tok.split("/") or tok in (".", ".."):
            continue
        if tok not in out:
            out.append(tok)
sys.stdout.buffer.write(("\n".join(out) + "\n").encode("utf-8"))
' 2>/dev/null
}

# ALLOWED_FILES 에 명시됐지만 .gitignore 대상이라 `git add -A` 에서 빠지는 신규 파일만 `git add -f` 로 넣는다.
# $4: git add 플래그(기본 -f, diff 캡처 단계에서는 -fN — AI 검수가 같은 파일을 보도록 intent-to-add).
# 명시되지 않은 ignore 파일(.pytest_cache 등)은 건드리지 않는다. 이미 추적 중이거나 존재하지 않는 경로, 비밀 파일은 넘어간다.
# 2026-11-10 GO100: docs/reports/*.md 가 ignore 라 러너 커밋에서 빠져 AI 검수가 '보고서 누락'으로 2회 반려했다.
stage_allowed_ignored_files() {
    local job_id="$1" worktree_dir="$2" instruction="$3" addflag="${4:--f}" path n=0
    while IFS= read -r path; do
        [[ -n "$path" ]] || continue
        case "$path" in
            .runner_full_diff.patch|HANDOVER.md|*/HANDOVER.md|.env|.env.*|*/.env|*/.env.*|.git/*) continue ;;
        esac
        [[ -f "$worktree_dir/$path" ]] || continue
        git -C "$worktree_dir" ls-files --error-unmatch -- "$path" >/dev/null 2>&1 && continue
        git -C "$worktree_dir" check-ignore -q -- "$path" 2>/dev/null || continue
        if git -C "$worktree_dir" add "$addflag" -- "$path" >/dev/null 2>&1; then
            n=$((n + 1))
            log "  ALLOWED_IGNORED_STAGED job=$job_id path=$path — ALLOWED_FILES 에 명시된 ignore 대상 파일을 git add -f" >&2
        fi
    done < <(instruction_allowed_file_paths "$instruction")
    return 0
}

# dirty 파일 경로 목록 (rename은 신규 경로 기준, 공백 경로 안전)
git_dirty_paths() {
    local repo="$1"
    git -C "$repo" status --porcelain 2>/dev/null \
        | cut -c4- \
        | sed 's/^.* -> //' \
        | tr -d '"' \
        | sed '/^[[:space:]]*$/d' \
        | sort -u
}

# 해당 job이 실제로 건드린 파일 목록 (actual_changed_files → git_diff 폴백)
job_target_files() {
    local job_id="$1"
    [[ -z "$job_id" ]] && return 0
    local files=""
    files=$(db_exec "SELECT jsonb_array_elements_text(COALESCE(actual_changed_files,'[]'::jsonb)) FROM pipeline_jobs WHERE job_id='${job_id}';" 2>/dev/null) || files=""
    files=$(printf '%s\n' "$files" | sed '/^[[:space:]]*$/d')
    if [[ -z "$files" ]]; then
        local diff_text=""
        diff_text=$(db_exec "SELECT COALESCE(git_diff,'') FROM pipeline_jobs WHERE job_id='${job_id}';" 2>/dev/null) || diff_text=""
        files=$(printf '%s\n' "$diff_text" \
            | grep '^diff --git ' \
            | sed 's|^diff --git a/||; s| b/.*$||')
    fi
    printf '%s\n' "$files" | sed '/^[[:space:]]*$/d' | sort -u
}

# cwd 가 해당 경로 또는 하위인 PID 목록. 삭제된 cwd도 이전 작성자가 살아 있는 증거다.
worktree_busy_pids() {
    local dir="$1" p cwd out=""
    [[ -n "$dir" ]] || return 0
    for p in /proc/[0-9]*; do
        [[ "${p#/proc/}" == "$$" || "${p#/proc/}" == "${BASHPID:-$$}" ]] && continue
        cwd=$(readlink "$p/cwd" 2>/dev/null) || continue
        # /proc 는 unlinked cwd에 이 literal suffix를 붙인다. 경로가 없어도
        # 이전 프로세스가 같은 이름을 다시 열 수 있으므로 재생성을 차단한다.
        cwd="${cwd%" (deleted)"}"
        [[ "$cwd" == "$dir" || "$cwd" == "$dir"/* ]] && out+="${p#/proc/} "
    done
    printf '%s' "${out% }"
    return 0
}

# origin fetch 일시 실패(네트워크·SSH 거부)에 대한 제한 재시도.
# stderr 원문은 어디에도 싣지 않는다(URL 사용자명 자리 토큰 유출 방지) — 종류 분류값만 남긴다.
# 결과: GIT_FETCH_LAST_KIND, GIT_FETCH_ATTEMPTS 전역 설정. 0=성공 1=실패.
# Dashboard release launcher; retain legacy behavior only when unavailable or SHA unknown.
dashboard_deploy_release() {
    local release_sha="$1" attempt rc
    shift
    local launcher="/usr/local/sbin/aads-dashboard-deploy"
    if [[ -z "$release_sha" || ! -x "$launcher" ]]; then
        log "  DASHBOARD_DEPLOY_FALLBACK sha=${release_sha:-unknown} — release SHA unknown or launcher missing/not executable"
        if [[ -n "$release_sha" ]]; then
            AADS_RELEASE_SHA="$release_sha" bash /root/aads/aads-dashboard/deploy.sh "$@"
        else
            bash /root/aads/aads-dashboard/deploy.sh "$@"
        fi
        return $?
    fi
    # Reuse the frontend health retry convention: three attempts, five-second interval.
    for attempt in 1 2 3; do
        rc=0
        AADS_RELEASE_SHA="$release_sha" "$launcher" "$@" || rc=$?
        case "$rc" in
            75)
                log "  DASHBOARD_DEPLOY_LOCKED sha=$release_sha attempt=$attempt/3 — waiting/retry"
                if [[ "$attempt" -lt 3 ]]; then sleep 5; fi
                ;;
            2)
                log "  DASHBOARD_DEPLOY_FAILED: release sha not pushed sha=$release_sha"
                return 2
                ;;
            *) return "$rc" ;;
        esac
    done
    log "  DASHBOARD_DEPLOY_DEFERRED sha=$release_sha — launcher lock retry exhausted"
    return 75
}

git_fetch_origin_with_retry() {
    local workdir="$1"
    local max_attempts=3
    local t="${RUNNER_GIT_FETCH_TIMEOUT_SEC:-45}"
    [[ "$t" =~ ^[0-9]+$ ]] && (( 10#$t >= 1 && 10#$t <= 300 )) && t=$((10#$t)) || t=45
    local -a sleeps
    read -r -a sleeps <<< "${RUNNER_GIT_FETCH_RETRY_SLEEPS:-10 30}"
    local attempt rc kind errfile
    GIT_FETCH_LAST_KIND=""
    GIT_FETCH_ATTEMPTS=0
    for (( attempt = 1; attempt <= max_attempts; attempt++ )); do
        GIT_FETCH_ATTEMPTS=$attempt
        errfile=$(mktemp 2>/dev/null) || errfile=/dev/null
        rc=0
        timeout --kill-after=5 "$t" git -C "$workdir" fetch --prune origin >/dev/null 2>"$errfile" || rc=$?
        if (( rc == 0 )); then
            [[ "$errfile" != /dev/null ]] && rm -f "$errfile"
            return 0
        fi
        if (( rc == 124 || rc == 137 )); then
            kind=timeout
        elif grep -qiE 'permission denied \(publickey|no matching host key|could not read from remote repository.*publickey' "$errfile" 2>/dev/null; then
            kind=publickey
        elif grep -qiE 'host key verification failed|remote host identification has changed' "$errfile" 2>/dev/null; then
            kind=host_key
        elif grep -qiE 'could not resolve host|connection refused|connection timed out|connection reset|network is unreachable' "$errfile" 2>/dev/null; then
            kind=network
        else
            kind=other
        fi
        [[ "$errfile" != /dev/null ]] && rm -f "$errfile"
        GIT_FETCH_LAST_KIND="$kind"
        log "  GIT_FETCH_RETRY attempt=${attempt}/${max_attempts} rc=${rc} kind=${kind}"
        if (( attempt < max_attempts )); then
            sleep "${sleeps[attempt-1]:-30}"
        fi
    done
    return 1
}

# ── M3 체크포인트 이어받기 (CKPT-RESUME-BEGIN) ──────────────────────
# 러너 종료로 재대기한 작업이 다시 시작될 때 M2 가 저장한 체크포인트(base_sha + patch)로 작업 폴더를 만든다.
# 기준: docs/design/20261104_AADS_러너 재시작 시 작업 이어가기 기획.md 3.2·3.3.
# 이어받기는 부가 기능이다 — 어떤 실패·시간 초과도 작업을 error 로 만들지 않고 origin/main 새 폴더로 폴백한다.
# 러너 풀의 다른 호스트가 저장한 체크포인트도 받으므로 host 로 거르지 않는다.
# _ckpt_bounded / _ckpt_is_true / _ckpt_pos_int 는 M2 블록(CKPT-BEGIN)에 있다.
CHECKPOINT_RESUME_MAX_AGE_SEC="${CHECKPOINT_RESUME_MAX_AGE_SEC:-86400}"
CHECKPOINT_RESUME_TIMEOUT="${CHECKPOINT_RESUME_TIMEOUT:-30}"
CHECKPOINT_RESUME_FILES_MAX=50

_ckpt_resume_remove_worktree() {
    local main="$1" wt="$2"
    if [[ -e "$wt" ]]; then
        git -C "$main" worktree remove "$wt" --force >/dev/null 2>&1 || rm -rf "$wt" 2>/dev/null || true
    fi
    git -C "$main" worktree prune >/dev/null 2>&1 || true
    return 0
}

# 하위 셸 안에서 실행(시간 상한 적용). stdout 한 줄: resumed|<id>|<files>|<bytes>|<host>  또는  skipped|<reason>
# 이어받으면 파일 목록(최대 50개)을 $tmpd/files 에 남긴다. 건너뛰는 경우 작업 폴더는 만들어져 있을 수 있다(호출자가 정리).
_ckpt_resume_apply() {
    local jid="$1" main="$2" wt="$3" tmpd="$4" cid="$5"
    local q_id q_job out row base sha bytes host nfiles age_ok hash_ok got
    q_id="'${cid}'::uuid"
    q_job=$(sql_escape "$jid")
    out=$(db_exec "SELECT to_regclass('public.pipeline_job_checkpoints') IS NOT NULL;" 2>/dev/null | tr -d '[:space:]') \
        || { echo "skipped|db_error"; return 0; }
    _ckpt_is_true "$out" || { echo "skipped|table_missing"; return 0; }
    row=$(db_exec "SELECT c.base_sha, c.patch_sha256, c.bytes, c.host, jsonb_array_length(c.files),
        EXTRACT(EPOCH FROM (now() - c.created_at)) <= $(_ckpt_pos_int "$CHECKPOINT_RESUME_MAX_AGE_SEC" 86400),
        (COALESCE(p.instruction_hash,'') <> '' AND p.instruction_hash = c.instruction_hash)
        FROM pipeline_job_checkpoints c JOIN pipeline_jobs p ON p.job_id = c.job_id
        WHERE c.id = ${q_id} AND c.job_id = ${q_job};" 2>/dev/null) \
        || { echo "skipped|db_error"; return 0; }
    [[ -n "$row" ]] || { echo "skipped|none"; return 0; }
    IFS=$'\x1e' read -r base sha bytes host nfiles age_ok hash_ok <<< "$row"
    _ckpt_is_true "$age_ok" || { echo "skipped|expired"; return 0; }
    _ckpt_is_true "$hash_ok" || { echo "skipped|hash_mismatch"; return 0; }
    [[ "$base" =~ ^[0-9a-f]{40}$ ]] || { echo "skipped|base_missing"; return 0; }
    git -C "$main" rev-parse --verify "${base}^{commit}" >/dev/null 2>&1 || { echo "skipped|base_missing"; return 0; }
    [[ "$sha" =~ ^[0-9a-f]{64}$ ]] || { echo "skipped|sha_mismatch"; return 0; }
    [[ "$bytes" =~ ^[0-9]+$ ]] || bytes=0
    [[ "$nfiles" =~ ^[0-9]+$ ]] || nfiles=0
    # 큰 SQL 결과는 변수에 담지 않고 파일로 받는다(patch 는 최대 2MiB).
    db_exec "SELECT encode(patch,'base64') FROM pipeline_job_checkpoints WHERE id = ${q_id} AND job_id = ${q_job};" \
        >"$tmpd/patch.b64" 2>/dev/null || { echo "skipped|db_error"; return 0; }
    base64 -d "$tmpd/patch.b64" >"$tmpd/patch.enc" 2>/dev/null || { echo "skipped|decrypt_failed"; return 0; }
    # 암호문(v1)만 신뢰한다. 평문 행·버전 불일치·MAC 불일치·키 없음은 모두 이어받지 않고 폴백한다.
    local dec_rc=0
    _ckpt_crypt dec "$jid" "$base" "$tmpd/patch.enc" "$tmpd/patch" || dec_rc=$?
    if (( dec_rc != 0 )); then
        if (( dec_rc == 3 )); then echo "skipped|key_unavailable"; else echo "skipped|decrypt_failed"; fi
        return 0
    fi
    got=$(sha256sum "$tmpd/patch" | cut -d' ' -f1)
    [[ "$got" == "$sha" ]] || { echo "skipped|sha_mismatch"; return 0; }
    git -C "$main" worktree add --detach "$wt" "$base" >/dev/null 2>&1 || { echo "skipped|base_missing"; return 0; }
    git -C "$wt" apply --index --binary "$tmpd/patch" >/dev/null 2>&1 || { echo "skipped|apply_failed"; return 0; }
    # 적용 결과는 전부 index 에 올라가 있어야 한다. 작업 트리에만 남은 변경이 있으면 이어받은 상태를 믿을 수 없다.
    git -C "$wt" diff --quiet >/dev/null 2>&1 || { echo "skipped|apply_failed"; return 0; }
    db_exec "SELECT f FROM pipeline_job_checkpoints c, jsonb_array_elements_text(c.files) WITH ORDINALITY AS t(f,n)
        WHERE c.id = ${q_id} AND c.job_id = ${q_job} ORDER BY t.n LIMIT ${CHECKPOINT_RESUME_FILES_MAX};" \
        >"$tmpd/files" 2>/dev/null || : >"$tmpd/files"
    host="${host//|/}"
    echo "resumed|${cid}|${nfiles}|${bytes}|${host}"
}

# _ckpt_resume_try <job_id> <main_workdir> <worktree_dir> <지시문 앞머리를 받을 변수 이름>
# 반환: 0=이어받음(작업 폴더에 patch 가 index 로 적용됨), 1=이어받지 않음(작업 폴더 없음 보장).
_ckpt_resume_try() {
    local jid="$1" main="$2" wt="$3" outvar="$4"
    printf -v "$outvar" '%s' ""
    local line cid tmpd res="" rc=0 kind="" a="" b="" c="" d="" spent_saved ms
    local brief f shown=0 base_now
    # 마지막 재대기 표시 줄만 본다. 표시가 없거나 checkpoint=<id> 가 없으면 소음 없이 기존 경로.
    if ! line=$(db_exec "SELECT t.l FROM pipeline_jobs p, LATERAL unnest(string_to_array(COALESCE(p.review_feedback,''), E'\n')) WITH ORDINALITY AS t(l,n)
            WHERE p.job_id=$(sql_escape "$jid") AND position($(sql_escape "$SHUTDOWN_REQUEUE_MARK") in t.l) > 0
            ORDER BY t.n DESC LIMIT 1;" 2>/dev/null); then
        log "  checkpoint 이어받기 건너뜀 job=$jid reason=db_error"
        record_runner_event "$jid" "checkpoint_resume_skipped" "" "" "" "" "" "" "{\"reason\":\"db_error\"}" || true
        return 1
    fi
    [[ "$line" =~ checkpoint=([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}) ]] || return 1
    cid="${BASH_REMATCH[1]}"
    tmpd=$(mktemp -d 2>/dev/null) || return 1

    spent_saved=$_CKPT_SPENT_MS
    ms=$(( $(_ckpt_pos_int "$CHECKPOINT_RESUME_TIMEOUT" 30) * 1000 ))
    _ckpt_bounded "$ms" "$tmpd/result" _ckpt_resume_apply "$jid" "$main" "$wt" "$tmpd" "$cid" || rc=$?
    _CKPT_SPENT_MS=$spent_saved
    if (( rc == 124 )); then
        res="skipped|timeout"
    else
        res=$(head -n1 "$tmpd/result" 2>/dev/null) || res=""
    fi
    IFS='|' read -r kind a b c d <<< "$res"

    if [[ "$kind" == "resumed" && "$a" == "$cid" ]]; then
        brief="[이전 시도 이어받기]"$'\n'"이전 시도에서 아래 파일을 이미 수정했다. 이어서 완료하라."$'\n'
        brief+="해당 변경은 작업 폴더에 이미 적용되어 있다(git index 에 staged). 처음부터 다시 만들지 말고 현재 파일 상태를 확인한 뒤 남은 부분만 완료하라."$'\n'
        while IFS= read -r f && (( shown < CHECKPOINT_RESUME_FILES_MAX )); do
            f="${f//$'\r'/}"
            [[ -n "$f" ]] || continue
            brief+="- ${f}"$'\n'
            shown=$(( shown + 1 ))
        done < "$tmpd/files"
        if [[ "$b" =~ ^[0-9]+$ ]] && (( b > shown )); then
            brief+="- (외 $(( b - shown ))개)"$'\n'
        fi
        brief+=$'\n'
        rm -rf "$tmpd"
        base_now=$(git -C "$wt" rev-parse HEAD 2>/dev/null) || base_now=""
        log "  WORKTREE_RESUMED: $wt base=${base_now} checkpoint=${cid}"
        record_runner_event "$jid" "job_resumed_from_checkpoint" "" "" "" "" "" "" \
            "{\"checkpoint_id\":\"${cid}\",\"files\":${b:-0},\"bytes\":${c:-0},\"from_host\":\"$(_receipt_json_str "$d" 100)\"}" || true
        printf -v "$outvar" '%s' "$brief"
        return 0
    fi

    rm -rf "$tmpd"
    [[ "$kind" == "skipped" && "$a" =~ ^(none|expired|hash_mismatch|base_missing|sha_mismatch|apply_failed|table_missing|db_error|timeout|key_unavailable|decrypt_failed)$ ]] || a="db_error"
    _ckpt_resume_remove_worktree "$main" "$wt"
    log "  checkpoint 이어받기 건너뜀 job=$jid checkpoint=$cid reason=$a"
    record_runner_event "$jid" "checkpoint_resume_skipped" "" "" "" "" "" "" "{\"reason\":\"${a}\",\"checkpoint_id\":\"${cid}\"}" || true
    return 1
}
# ── M3 체크포인트 이어받기 (CKPT-RESUME-END) ────────────────────────

# Codex cannot update .git or reach origin inside its sandbox. The runner owns
# both fetches and moves the isolated job worktree before inspecting its diff.
runner_codex_sync_base() {
    local repo="$1"
    git_fetch_origin_with_retry "$repo" >&2 || return 1
    local sha
    sha=$(git -C "$repo" rev-parse --verify "origin/${RUNNER_BASE_BRANCH}^{commit}") || return 1
    [[ "$sha" =~ ^[[:xdigit:]]{40}$ ]] || return 1
    printf '%s\n' "$sha"
}

runner_codex_rebase_changed_base() {
    local repo="$1" worktree_dir="$2" before="$3" after="$4" top output
    [[ -n "$before" && -n "$after" ]] || return 1
    [[ "$before" != "$after" ]] || return 0
    top=$(git -C "$repo" rev-parse --show-toplevel) || return 1
    [[ "$(cd "$top" && pwd -P)" == "$(cd "$worktree_dir" && pwd -P)" ]] || return 1
    git -C "$repo" merge-base --is-ancestor "$before" HEAD || return 1
    output=$(git -C "$repo" rebase --autostash --onto "$after" "$before" HEAD 2>&1) || {
        git -C "$repo" rebase --abort >/dev/null 2>&1 || true
        log "  CODEX_REBASE_FAILED: $output" >&2
        return 1
    }
    # Git can return success when applying its autostash conflicts; keep the
    # stash and stop rather than review an incomplete worktree.
    if [[ "$output" == *"Applying autostash resulted in conflicts"* ]]; then
        log "  CODEX_AUTOSTASH_CONFLICT: $output" >&2
        return 1
    fi
}

prepare_clean_job_worktree() {
    local job_id="$1" project="$2" session_id="$3" main_workdir="$4" worktree_dir="$5"
    local resume_out_var="${6:-}" resumed=0 _resume_text=""

    if [[ ! "$job_id" =~ ^runner-[0-9a-zA-Z_-]+$ ]]; then
        _fail_job "$job_id" "$session_id" "invalid_job_id" "worktree 생성 거부: job_id 형식 오류"
        return 1
    fi
    if ! is_git_workdir "$main_workdir"; then
        _fail_job "$job_id" "$session_id" "git_workdir_missing" "Git workdir 아님: ${main_workdir}"
        return 1
    fi

    # 경로가 이미 삭제됐어도 그 cwd를 보유한 이전 시도가 남을 수 있다.
    local _busy_pids
    _busy_pids=$(worktree_busy_pids "$worktree_dir")
    if [[ -n "$_busy_pids" ]]; then
        _fail_job "$job_id" "$session_id" "worktree_path_busy" \
            "worktree 재사용 거부 — 기존 프로세스와 산출물 보존: path=${worktree_dir} pids=${_busy_pids}"
        return 1
    fi

    git_fetch_origin_with_retry "$main_workdir" || {
        _fail_job "$job_id" "$session_id" "git_fetch_failed" \
            "origin/main 최신화 실패: ${project} (${GIT_FETCH_ATTEMPTS}회 시도, 마지막 종류: ${GIT_FETCH_LAST_KIND})"
        return 1
    }
    git -C "$main_workdir" rev-parse --verify origin/main^{commit} >/dev/null 2>&1 || {
        _fail_job "$job_id" "$session_id" "origin_main_missing" "origin/main 기준 ref 없음: ${project}"
        return 1
    }

    # fetch 동안 새 소유자가 들어오거나 경로가 삭제된 경우도 보존한다.
    _busy_pids=$(worktree_busy_pids "$worktree_dir")
    if [[ -n "$_busy_pids" ]]; then
        _fail_job "$job_id" "$session_id" "worktree_path_busy" \
            "worktree 재사용 거부 — 기존 프로세스와 산출물 보존: path=${worktree_dir} pids=${_busy_pids}"
        return 1
    fi
    _reap_job_temp_pg "$job_id" || true
    _reap_job_test_containers "$job_id" || true
    if [[ -e "$worktree_dir" ]]; then
        git -C "$main_workdir" worktree remove "$worktree_dir" --force >/dev/null 2>&1 || rm -rf "$worktree_dir" 2>/dev/null || true
    fi
    if _ckpt_resume_try "$job_id" "$main_workdir" "$worktree_dir" _resume_text; then
        resumed=1
    else
        git -C "$main_workdir" worktree add --detach "$worktree_dir" origin/main >/dev/null 2>&1 || {
            _fail_job "$job_id" "$session_id" "worktree_create_failed" "clean worktree 생성 실패: ${worktree_dir}"
            return 1
        }
    fi

    # 이어받은 폴더는 patch 가 index 에 올라가 있어 dirty 가 정상이다(적용 직후 검증은 _ckpt_resume_apply 가 했다).
    if (( resumed == 0 )); then
        local wt_dirty
        wt_dirty=$(git_dirty_count "$worktree_dir")
        if [[ "${wt_dirty:-999}" -ne 0 ]]; then
            _fail_job "$job_id" "$session_id" "worktree_not_clean" "생성된 worktree가 clean 상태가 아님: dirty=${wt_dirty}"
            return 1
        fi
        log "  WORKTREE_CLEAN: $worktree_dir base=origin/main"
    fi
    if [[ -n "$resume_out_var" ]]; then
        printf -v "$resume_out_var" '%s' "$_resume_text"
    fi
    return 0
}

# "무관한 dirty" 판정: main workdir dirty 파일 ∩ job_target_files(대상 파일) == ∅.
# 겹치면 무관하지 않음 → 차단. 상시 dirty(goals.py, acct-purchase-mockup.html 등
# 2026-09-18 실측 4파일)는 대상 파일이 아니므로 보통 무관 판정을 받는다.
deploy_git_preflight() {
    local job_id="$1" project="$2" session_id="$3" main_workdir="$4"

    if is_remote_project "$project"; then
        log "  DEPLOY_PREFLIGHT_SKIP: remote project=$project"
        return 0
    fi
    if ! is_git_workdir "$main_workdir"; then
        _fail_job "$job_id" "$session_id" "deploy_git_missing" "배포 전 Git workdir 확인 실패: ${main_workdir}"
        return 1
    fi

    git -C "$main_workdir" fetch --prune origin >/dev/null 2>&1 || {
        _fail_job "$job_id" "$session_id" "deploy_fetch_failed" "배포 전 origin fetch 실패: ${project}"
        return 1
    }
    git -C "$main_workdir" rev-parse --verify origin/main^{commit} >/dev/null 2>&1 || {
        _fail_job "$job_id" "$session_id" "deploy_origin_missing" "배포 전 origin/main 확인 실패: ${project}"
        return 1
    }

    local dirty ahead behind counts
    dirty=$(git_dirty_count "$main_workdir")
    counts=$(git_ahead_behind_counts "$main_workdir" "origin/main") || counts="999 999"
    ahead="${counts%% *}"
    behind="${counts##* }"

    # behind>0, ahead=0 이면 자동 FF 대상 (AADS-DEPLOY-PREFLIGHT-FFONLY-DIRTY-SCOPED-20260918).
    # dirty 파일이 있어도 이번 job 의 배포 대상 파일과 겹치지 않으면 FF 를 시도한다.
    # 겹치면 시도하지 않고 아래 behind/ahead 검사에서 그대로 차단된다.
    if [[ "${behind:-999}" -gt 0 && "${ahead:-999}" -eq 0 ]]; then
        local ff_ok=1 ff_dirty_paths ff_target_files ff_overlap
        if [[ "${dirty:-999}" -ne 0 ]]; then
            ff_dirty_paths=$(git_dirty_paths "$main_workdir")
            ff_target_files=$(job_target_files "$job_id")
            ff_overlap=$(comm -12 <(printf '%s\n' "$ff_dirty_paths") <(printf '%s\n' "$ff_target_files") 2>/dev/null)
            [[ -n "${ff_overlap//[[:space:]]/}" ]] && ff_ok=0
        fi
        if [[ "$ff_ok" -eq 1 ]]; then
            if git -C "$main_workdir" merge --ff-only origin/main >/dev/null 2>&1; then
                log "  DEPLOY_PREFLIGHT_FFONLY_SYNC: behind=${behind} ahead=0 dirty=${dirty:-0} → merge --ff-only 성공"
                counts=$(git_ahead_behind_counts "$main_workdir" "origin/main") || counts="999 999"
                ahead="${counts%% *}"
                behind="${counts##* }"
                dirty=$(git_dirty_count "$main_workdir")
            else
                git -C "$main_workdir" merge --abort >/dev/null 2>&1 || true
                _fail_job "$job_id" "$session_id" "deploy_preflight_ff_conflict" \
                    "배포 차단: fast-forward 중 충돌 발생 (behind=${behind}, dirty=${dirty:-0})"
                return 1
            fi
        fi
    fi

    # origin/main 동기화 상태는 여전히 엄격 (behind/ahead != 0 이면 차단)
    if [[ "${behind:-999}" -ne 0 || "${ahead:-999}" -ne 0 ]]; then
        _fail_job "$job_id" "$session_id" "deploy_preflight_git_state" \
            "배포 차단: main workdir은 origin/main과 동기화되어야 함 (behind=${behind:-unknown}, ahead=${ahead:-unknown})"
        return 1
    fi

    # dirty 파일은 '대상 파일 기준'으로 완화 판정 (AADS-PREFLIGHT-SCOPED-20260820)
    if [[ "${dirty:-999}" -ne 0 ]]; then
        local strict="${AADS_DEPLOY_PREFLIGHT_STRICT:-0}"
        local dirty_paths target_files overlap dirty_csv overlap_csv
        dirty_paths=$(git_dirty_paths "$main_workdir")
        target_files=$(job_target_files "$job_id")
        dirty_csv=$(printf '%s\n' "$dirty_paths" | head -20 | tr '\n' ',' | sed 's/,$//')

        if [[ "$strict" == "1" ]]; then
            _fail_job "$job_id" "$session_id" "deploy_preflight_git_state" \
                "배포 차단(STRICT): main workdir dirty=${dirty} (${dirty_csv})"
            return 1
        fi
        if [[ -z "${target_files//[[:space:]]/}" ]]; then
            _fail_job "$job_id" "$session_id" "deploy_preflight_git_state" \
                "배포 차단: 대상 파일 목록을 확인할 수 없어 dirty=${dirty} 완화 불가 (${dirty_csv})"
            return 1
        fi

        overlap=$(comm -12 <(printf '%s\n' "$dirty_paths") <(printf '%s\n' "$target_files") 2>/dev/null)
        if [[ -n "${overlap//[[:space:]]/}" ]]; then
            overlap_csv=$(printf '%s\n' "$overlap" | head -20 | tr '\n' ',' | sed 's/,$//')
            _fail_job "$job_id" "$session_id" "deploy_preflight_file_conflict" \
                "배포 차단: 이 작업의 대상 파일이 미커밋 상태로 충돌 (${overlap_csv})"
            return 1
        fi

        log "  DEPLOY_PREFLIGHT_RELAXED: dirty=${dirty} (대상 파일 무관) → 배포 진행"
        db_update "UPDATE pipeline_jobs
                   SET logs=COALESCE(logs, '[]'::jsonb) || jsonb_build_array(jsonb_build_object(
                           'ts', NOW()::text,
                           'event', 'deploy_preflight_relaxed',
                           'dirty_count', ${dirty:-0},
                           'unrelated_dirty_files', $(sql_escape "$dirty_csv")
                       )),
                       updated_at=NOW()
                   WHERE job_id='${job_id}';" 2>/dev/null || true
        return 0
    fi

    log "  DEPLOY_PREFLIGHT_OK: dirty=0 behind=0 ahead=0"
    return 0
}

# 승인된 AADS 격리 릴리스는 공유 main 의 ahead/dirty 상태와 독립적이다.
# 공유 본체를 동기화하는 기존 4인자 preflight 계약은 그대로 둔다.
# 성공 시 DEPLOY_ISOLATED_EFFECTIVE_SHA 에 이후 단계가 써야 할 SHA 를 남긴다.
# patch-id 승인 상속이 일어났으면 격리 worktree HEAD, 아니면 인자로 받은 승인 SHA 와 같다.
DEPLOY_ISOLATED_EFFECTIVE_SHA=""
deploy_isolated_git_preflight() {
    local job_id="$1" project="$2" session_id="$3" main_workdir="$4"
    local worktree_dir="$5" approved_sha="$6" main_root worktree_root
    local main_common worktree_common registered remote_sha head_sha worktree_status push_state
    local inherit_verdict="" inherit_reason="" inherit_from="" inherit_pid="" dirty_head=""

    DEPLOY_ISOLATED_EFFECTIVE_SHA=""
    if [[ "$project" != "AADS" || ! "$job_id" =~ ^[a-zA-Z0-9_-]+$ \
        || ! "$approved_sha" =~ ^[0-9a-f]{40}$ ]]; then
        _fail_job "$job_id" "$session_id" "deploy_isolated_identity_invalid" "격리 릴리스 소유권 또는 승인 SHA 오류"
        return 1
    fi
    main_root=$(git -C "$main_workdir" rev-parse --show-toplevel 2>/dev/null) || main_root=""
    worktree_root=$(git -C "$worktree_dir" rev-parse --show-toplevel 2>/dev/null) || worktree_root=""
    if [[ -z "$main_root" || -z "$worktree_root" ]]; then
        _fail_job "$job_id" "$session_id" "deploy_worktree_not_isolated" "격리 릴리스 저장소 경로 확인 실패"
        return 1
    fi
    main_root=$(realpath "$main_root") || return 1
    worktree_root=$(realpath "$worktree_root") || return 1
    main_common=$(git -C "$main_root" rev-parse --git-common-dir 2>/dev/null) || main_common=""
    worktree_common=$(git -C "$worktree_root" rev-parse --git-common-dir 2>/dev/null) || worktree_common=""
    if [[ -z "$main_common" || -z "$worktree_common" ]]; then
        _fail_job "$job_id" "$session_id" "deploy_worktree_not_isolated" "격리 릴리스 공통 저장소 확인 실패"
        return 1
    fi
    [[ "$main_common" == /* ]] || main_common="$main_root/$main_common"
    [[ "$worktree_common" == /* ]] || worktree_common="$worktree_root/$worktree_common"
    main_common=$(realpath -m "$main_common") || return 1
    worktree_common=$(realpath -m "$worktree_common") || return 1
    registered=$(git -C "$main_root" worktree list --porcelain 2>/dev/null) || registered=""
    if [[ "$worktree_root" != "/tmp/aads-wt-${job_id}" || "$worktree_root" == "$main_root" \
        || "$main_common" != "$worktree_common" ]] \
        || ! printf '%s\n' "$registered" | grep -Fxq "worktree $worktree_root"; then
        _fail_job "$job_id" "$session_id" "deploy_worktree_not_isolated" "격리 worktree 등록/저장소/작업 소유권 확인 실패"
        return 1
    fi
    head_sha=$(git -C "$worktree_root" rev-parse HEAD 2>/dev/null) || head_sha=""
    worktree_status=$(git -C "$worktree_root" status --porcelain --untracked-files=all 2>/dev/null) || worktree_status="status_failed"
    # 러너 자신이 남기는 산출물 한 경로만 제외한다(.gitignore 비의존 — dashboard 는 무시 규칙이 없다).
    # 추적 상태로 수정된 경우(" M ...")나 다른 untracked 파일은 그대로 차단한다.
    if [[ "$worktree_status" != "status_failed" ]]; then
        worktree_status=$(printf '%s\n' "$worktree_status" | grep -vxF -- '?? .runner_full_diff.patch' | sed '/^$/d') || true
    fi
    if [[ -n "$worktree_status" ]]; then
        # dirty 는 patch-id 로 구제하지 않는다 — 커밋되지 않은 변경은 승인 대상이 아니다.
        dirty_head=$(printf '%s\n' "$worktree_status" | sed -n '1,5p' | tr '\n' '|')
        _fail_job "$job_id" "$session_id" "deploy_isolated_worktree_dirty" "격리 worktree dirty (git status --porcelain 앞 5줄): ${dirty_head}"
        return 1
    fi
    git -C "$worktree_root" fetch --prune origin >/dev/null 2>&1 || {
        _fail_job "$job_id" "$session_id" "deploy_fetch_failed" "격리 릴리스 origin fetch 실패"
        return 1
    }
    if [[ "$head_sha" != "$approved_sha" ]]; then
        # 승인 후 base 가 들어와 리베이스되면 내용이 같아도 SHA 가 달라진다.
        # patch-id 가 같음을 증명할 수 있을 때만 승인을 상속한다 (fetch 뒤라야 origin/main 이 최신이다).
        read -r inherit_verdict inherit_reason inherit_from inherit_pid \
            <<< "$(inherit_approval_decision "$job_id" "$worktree_root" "$head_sha")" || true
        log "  DEPLOY_PREFLIGHT_PATCHID_CHECK job=$job_id verdict=${inherit_verdict:-none} reason=${inherit_reason:-none} approved=${inherit_from:--} patch_id=${inherit_pid:--}"
        if [[ "$inherit_verdict" != "inherit" ]]; then
            _fail_job "$job_id" "$session_id" "deploy_isolated_sha_or_dirty" "격리 worktree HEAD/승인 SHA 불일치 — patch-id 동등성 증명 실패 (${inherit_reason:-unknown}): head=${head_sha} approved=${approved_sha}"
            return 1
        fi
        db_update "UPDATE pipeline_jobs SET commit_hash='${head_sha}',
                   review_feedback=COALESCE(review_feedback,'') || E'\n' || $(sql_escape "[승인상속] patch-id 동일(${inherit_pid}) — ${approved_sha}→${head_sha}"),
                   updated_at=NOW()
                   WHERE job_id='${job_id}' AND status='deploying' AND commit_hash='${approved_sha}';"
        if [[ "$(db_exec "SELECT COALESCE(commit_hash,'') FROM pipeline_jobs WHERE job_id='${job_id}';" 2>/dev/null | tr -d '[:space:]')" != "$head_sha" ]]; then
            _fail_job "$job_id" "$session_id" "deploy_rebase_inherit_persist_failed" "승인 상속 SHA 저장 실패"
            return 1
        fi
        record_runner_event "$job_id" "approval_inherited_same_patch_id" "info" "approved" "" "" "" "" "{\"from\":\"${approved_sha}\",\"to\":\"${head_sha}\",\"patch_id\":\"${inherit_pid}\",\"approved_sha\":\"${inherit_from}\"}"
        log "  DEPLOY_PREFLIGHT_PATCHID_INHERIT job=$job_id from=${approved_sha} to=${head_sha} patch_id=${inherit_pid}"
        approved_sha="$head_sha"
    fi
    remote_sha=$(git -C "$worktree_root" ls-remote origin refs/heads/main 2>/dev/null | awk 'NR==1 {print $1}') || remote_sha=""
    if [[ ! "$remote_sha" =~ ^[0-9a-f]{40}$ \
        || "$(git -C "$worktree_root" rev-parse --verify origin/main 2>/dev/null)" != "$remote_sha" \
        || "$(git -C "$worktree_root" remote get-url origin 2>/dev/null)" != "$(git -C "$main_root" remote get-url origin 2>/dev/null)" ]]; then
        _fail_job "$job_id" "$session_id" "deploy_origin_missing" "격리 릴리스 origin/main 일치 확인 실패"
        return 1
    fi
    push_state=$(classify_push_state "$worktree_root" "$approved_sha")
    case "$push_state" in
        already_present)
            log "  DEPLOY_PREFLIGHT_ALREADY_PRESENT: job=$job_id sha=$approved_sha"
            record_runner_event "$job_id" "deploy_already_present" "info" "deploying" "" "" "" "" "{\"sha\":\"${approved_sha}\"}"
            ;;
        fast_forward|stale_base) ;;
        *)
            _fail_job "$job_id" "$session_id" "deploy_origin_missing" "격리 릴리스 origin/main 판별 실패: ${push_state}"
            return 1
            ;;
    esac
    DEPLOY_ISOLATED_EFFECTIVE_SHA="$approved_sha"
    log "  DEPLOY_ISOLATED_PREFLIGHT_OK: job=$job_id sha=$approved_sha origin=$remote_sha"
}

# ── GO100 프론트 번들 신선도 ──────────────────────────────────────────
# 2026-09-30 runner-9c1f2658: 포트 curl 200 만 보고 frontend_health=OK 로 보고했지만
# 활성 슬롯 번들은 구버전이었다. go100-frontend.service 는 masked 이고 실제 서비스는
# blue(3000)/green(3001), 번들은 frontend/.next.<color> 다. 활성 슬롯은 nginx 가 정한다.
GO100_REPO_DIR="${GO100_REPO_DIR:-/root/kis-autotrade-v4}"
GO100_NGINX_CONF="${GO100_NGINX_CONF:-/etc/nginx/sites-enabled/go100}"

# stdout: green | blue | "" (판정 불가). 항상 0 으로 끝난다 (set -e 안전).
go100_active_frontend_color() {
    local _conf="${1:-$GO100_NGINX_CONF}"
    local _port=""
    if [ -r "$_conf" ]; then
        _port=$(awk '
            /^[[:space:]]*upstream[[:space:]]+go100_frontend([[:space:]]|\{|$)/ { inb=1; next }
            inb && /^[[:space:]]*server[[:space:]]+127\.0\.0\.1:[0-9]+/ && !/[[:space:]](down|backup)/ {
                match($0, /127\.0\.0\.1:[0-9]+/)
                print substr($0, RSTART + 10, RLENGTH - 10)
                exit
            }
            inb && /\}/ { inb=0 }
        ' "$_conf" 2>/dev/null) || true
    fi
    case "$_port" in
        3001) echo "green" ;;
        3000) echo "blue" ;;
        *) echo "" ;;
    esac
    return 0
}

# stdout: "status|color|build_id8|built_epoch|commit_epoch"
# status: fresh | stale | active_slot_unknown | build_id_missing | commit_epoch_unknown
# 항상 0 으로 끝난다 (set -e 안전). 판정은 호출측이 status 로 한다.
verify_go100_bundle_fresh() {
    local _repo="${1:-$GO100_REPO_DIR}" _conf="${2:-$GO100_NGINX_CONF}"
    local _color="" _commit_epoch="" _bid_file="" _built_epoch="" _bid=""
    _color=$(go100_active_frontend_color "$_conf") || _color=""
    if [ -z "$_color" ]; then
        echo "active_slot_unknown||||"
        return 0
    fi
    _bid_file="$_repo/frontend/.next.${_color}/BUILD_ID"
    if [ ! -f "$_bid_file" ]; then
        echo "build_id_missing|${_color}|||"
        return 0
    fi
    _bid=$(head -c 8 "$_bid_file" 2>/dev/null | tr -d '[:space:]|') || _bid=""
    _built_epoch=$(stat -c %Y "$_bid_file" 2>/dev/null) || _built_epoch=""
    _commit_epoch=$(git -C "$_repo" show -s --format=%ct HEAD 2>/dev/null) || _commit_epoch=""
    if ! [[ "$_commit_epoch" =~ ^[0-9]+$ ]] || ! [[ "$_built_epoch" =~ ^[0-9]+$ ]]; then
        echo "commit_epoch_unknown|${_color}|${_bid}|${_built_epoch}|${_commit_epoch}"
        return 0
    fi
    if (( _built_epoch < _commit_epoch )); then
        echo "stale|${_color}|${_bid}|${_built_epoch}|${_commit_epoch}"
    else
        echo "fresh|${_color}|${_bid}|${_built_epoch}|${_commit_epoch}"
    fi
    return 0
}

# ── GO100 프론트 BG 배포 실패 사유 분류 (AADS-RUNNER-GO100-FE-FAILURE-LABELS-20260930) ──
# 2026-09-30 runner-06e8ddf5: Deploy Gate 의 dirty worktree 차단이 go100-frontend:build_failed 로
# 보고됐다. BG 스크립트(GO100 저장소 소유)는 모든 실패를 exit 1 로 내므로 종료코드로는
# 구분할 수 없고, 락이 잡혀 있으면 요청을 큐에 넣고 exit 0 한다(배포 안 됨).
# 그래서 rc 가 아니라 전체 출력의 고정 문자열로 분류한다. 라벨 문자열은 이 두 함수에만 둔다.

# kind → 라벨. 모르는 kind 는 bg_failed_unclassified 로 보낸다("분류 못 함"을 "빌드 실패"로 부르지 않는다).
go100_fe_failure_label() {
    case "${1:-}" in
        deploy_gate_blocked)     echo "go100-frontend:deploy_gate_blocked" ;;
        deploy_deferred_intraday) echo "go100-frontend:deploy_deferred_intraday" ;;
        deploy_lock_busy)        echo "go100-frontend:deploy_lock_busy" ;;
        deploy_queued_not_applied) echo "go100-frontend:deploy_queued_not_applied" ;;
        build_failed)            echo "go100-frontend:build_failed" ;;
        health_failed)           echo "go100-frontend:health_failed" ;;
        release_worktree_failed) echo "go100-frontend:release_worktree_failed" ;;
        bluegreen_script_missing) echo "go100-frontend:bluegreen_script_missing" ;;
        *)                       echo "go100-frontend:bg_failed_unclassified" ;;
    esac
    return 0
}

# 0 = 출력 파일에 고정 문자열이 있다. 파일이 없거나 비어 있으면 1.
_go100_fe_out_has() {
    [ -n "${1:-}" ] && [ -r "$1" ] && grep -qF -- "$2" "$1" 2>/dev/null
}

# 0 = Deploy Gate 차단 사유가 장중 게이트다. 사유 문구는 GO100 저장소 소유라 패턴을 env 로 바꿀 수 있다.
# '/' 가 든 줄은 dirty 파일 목록(경로)일 수 있으므로 제외한다 — 파일명에 "장중" 이 있어도 장중 보류로 오분류하지 않는다.
_go100_fe_out_intraday() {
    local _pat="${GO100_FE_INTRADAY_GATE_PATTERN:-장중|intraday|market[_ -]?hours}"
    [ -n "${1:-}" ] && [ -r "$1" ] || return 1
    grep -v '/' "$1" 2>/dev/null | grep -qiE -- "$_pat"
}

# $1=BG 스크립트 rc  $2=전체 출력 파일
# stdout: 실패 라벨, 성공이면 빈 문자열. 항상 0 으로 끝난다 (set -e 안전).
go100_fe_bg_classify() {
    local _rc="${1:-1}" _out="${2:-}"
    if [ "$_rc" = "0" ]; then
        # rc=0 이어도 큐에 넣고 빠진 것이면 아무것도 배포되지 않았다.
        if _go100_fe_out_has "$_out" "queued_for_deploy"; then
            go100_fe_failure_label deploy_queued_not_applied
        fi
    elif _go100_fe_out_has "$_out" "Deploy Gate 차단" && _go100_fe_out_intraday "$_out"; then
        go100_fe_failure_label deploy_deferred_intraday
    elif _go100_fe_out_has "$_out" "Deploy Gate 차단"; then
        go100_fe_failure_label deploy_gate_blocked
    elif _go100_fe_out_has "$_out" "동시 배포 차단" || _go100_fe_out_has "$_out" "release worktree 사용 중"; then
        go100_fe_failure_label deploy_lock_busy
    elif _go100_fe_out_has "$_out" "빌드 실패"; then
        go100_fe_failure_label build_failed
    elif _go100_fe_out_has "$_out" "standby health 실패" \
        || _go100_fe_out_has "$_out" "외부 프론트 헬스 확인 실패" \
        || _go100_fe_out_has "$_out" "inactive 서비스 health 실패"; then
        go100_fe_failure_label health_failed
    else
        go100_fe_failure_label bg_failed_unclassified
    fi
    return 0
}

# $1=라벨 $2=rc → 채팅 알림 문구
go100_fe_failure_chat_text() {
    local _label="${1:-}" _rc="${2:-?}"
    case "$_label" in
        *:deploy_deferred_intraday)  echo "GO100 프론트엔드 배포 보류 — 장중 게이트 차단(오류 아님, 빌드는 시작되지 않음, rc=$_rc). 장 종료 후 재배포 필요" ;;
        *:deploy_gate_blocked)       echo "GO100 프론트엔드 배포 안 됨 — Deploy Gate 차단(빌드는 시작되지 않음, rc=$_rc)" ;;
        *:deploy_lock_busy)          echo "GO100 프론트엔드 배포 안 됨 — 다른 배포가 락 점유 중(rc=$_rc)" ;;
        *:deploy_queued_not_applied) echo "GO100 프론트엔드 배포 안 됨 — 락 경합으로 큐에 이관됨(rc=$_rc, 이번 SHA 는 아직 미반영)" ;;
        *:health_failed)             echo "GO100 프론트엔드 blue-green 배포 실패 — 헬스 확인 실패(rc=$_rc)" ;;
        *:bg_failed_unclassified)    echo "GO100 프론트엔드 blue-green 배포 실패 — 사유 미분류(rc=$_rc, runner.log 확인)" ;;
        *)                           echo "GO100 프론트엔드 blue-green 배포 실패 (rc=$_rc)" ;;
    esac
    return 0
}

# ── 배포 범위 판정 (AADS-RUNNER-GO100-DEPLOY-SCOPE-GUARD-20261028) ──────────────────────────
# 2026-10-28 runner-a2a07712: .gitignore + docs 2파일 커밋인데 승인 후 `systemctl restart go100` 이 돌았고
# (SIGTERM 90초 타임아웃 → 강제 kill, 08:50~09:10 재기동 금지 구간에서 약 100초 API 중단), 프론트도 73파일 변경으로
# 오판돼 장중 게이트에 막혀 error 로 끝났다. 변경 범위는 런타임 checkout 이 아니라 push 한 SHA 로만 계산한다.

# $1=worktree $2=pre_sha(비면 current_sha^) $3=current_sha → stdout: 변경 파일(한 줄에 하나).
# rc 0 = 계산 성공(빈 목록 포함), rc!=0 = 계산 실패. quotepath=off: 한글 파일명이 "\354..." 로 인용되면 docs/* 매칭이 깨진다.
deploy_changed_files() {
    local _wt="${1:-}" _pre="${2:-}" _cur="${3:-}"
    [[ -n "$_wt" && -n "$_cur" ]] || return 1
    [[ -n "$_pre" ]] || _pre="${_cur}^"
    git -C "$_wt" -c core.quotepath=off diff --name-only "$_pre" "$_cur" 2>/dev/null
}

# stdin=변경 파일 목록. 0 = 비어 있지 않고 전부 docs/**, *.md, .gitignore 다.
deploy_files_docs_only() {
    local _f="" _n=0
    while IFS= read -r _f || [[ -n "$_f" ]]; do
        [[ -n "$_f" ]] || continue
        case "$_f" in
            docs/*|*.md|.gitignore|*/.gitignore) ;;
            *) return 1 ;;
        esac
        _n=$(( _n + 1 ))
    done
    (( _n > 0 ))
}

# GO100 API 재기동 금지 구간(KST, 시작 포함·끝 제외). 기본 08:50~09:10, 15:15~15:30.
# stdout: 걸린 구간("0850-0910"), rc 0 = 지금은 재기동 금지. 시각을 못 읽으면 보수적으로 금지("clock_unknown").
go100_restart_freeze_window() {
    local _now="" _hhmm="" _w="" _s="" _e=""
    _now=$(runner_market_hours_now_epoch)
    _hhmm=$(TZ=Asia/Seoul date -d "@${_now}" '+%H%M' 2>/dev/null) || _hhmm=""
    if [[ ! "$_hhmm" =~ ^[0-9]{4}$ ]]; then
        printf 'clock_unknown'
        return 0
    fi
    for _w in ${GO100_RESTART_FREEZE_WINDOWS:-0850-0910 1515-1530}; do
        _s="${_w%-*}"
        _e="${_w#*-}"
        [[ "$_s" =~ ^[0-9]{4}$ && "$_e" =~ ^[0-9]{4}$ ]] || continue
        if (( 10#$_hhmm >= 10#$_s && 10#$_hhmm < 10#$_e )); then
            printf '%s' "$_w"
            return 0
        fi
    done
    return 1
}

# ── GO100 프론트 clean 릴리스 워크트리 (AADS-RUNNER-GO100-FE-CLEAN-WORKTREE-20260930) ──
# 2026-09-30 14:18 go100-frontend:build_failed 는 빌드 오류가 아니었다. BG 스크립트를
# 여러 세션이 공유하는 런타임 워크트리(상시 dirty)에서 돌려 Deploy Gate 가 dirty 로 막았고,
# 런타임 HEAD 가 origin/main 과 갈라져 있어 방금 push 한 SHA 가 아닌 무관한 SHA 를
# 배포 대상으로 봤다. 같은 SHA 를 clean 워크트리에서 돌린 14:34 수동 배포는 성공했다.
# 그래서 push 한 SHA 로 워크트리를 만들어 GO100_RELEASE_WORKDIR 로 주입한다.
#
# node_modules 는 런타임 트리로 symlink 한다(package-lock.json 이 같을 때만).
#   - 14:34 성공 배포와 09-21/09-04 릴리스 워크트리가 모두 이 방식이었다(검증된 경로).
#   - 복사 비용 0. symlink 의 realpath 가 배포마다 같아 webpack 영속 캐시
#     (.next-build-cache)의 node_modules 항목이 워크트리 경로가 바뀌어도 재사용된다.
#     cp -al 은 경로가 배포마다 달라져 그 항목들이 캐시 미스가 된다.
#   - frontend/.gitignore 의 `/node_modules`(슬래시 없음)가 symlink 도 무시하므로 게이트는 clean.
#   - 리스크: 빌드 중 런타임에서 npm install 이 돌면 같은 트리를 본다. 의존성이 바뀐
#     SHA 는 lock 비교로 걸러 그 경우에만 워크트리에서 npm ci 를 돈다(매 배포 아님).
# 실패 시 런타임 워크트리로 폴백하지 않는다 — 폴백하면 이번 버그로 조용히 되돌아간다.
GO100_RELEASE_WORKTREE_ROOT="${GO100_RELEASE_WORKTREE_ROOT:-/opt/go100}"
GO100_RELEASE_WORKTREE_KEEP="${GO100_RELEASE_WORKTREE_KEEP:-2}"
GO100_RELEASE_WORKTREE_MIN_FREE_MB="${GO100_RELEASE_WORKTREE_MIN_FREE_MB:-3072}"
GO100_RELEASE_WORKTREE_MIN_AGE_MIN="${GO100_RELEASE_WORKTREE_MIN_AGE_MIN:-30}"
GO100_RELEASE_NPM_CI_TIMEOUT="${GO100_RELEASE_NPM_CI_TIMEOUT:-1800}"

# 0 = 어떤 프로세스의 cwd 나 cmdline 이 경로 아래에 있다(큐 워커가 나중에 쓰는 워크트리 포함).
_go100_path_in_use() {
    local _dir="$1"
    [ -n "$(find /proc -mindepth 2 -maxdepth 2 -name cwd \( -lname "$_dir" -o -lname "$_dir/*" \) -print -quit 2>/dev/null)" ] && return 0
    grep -qsaF -- "$_dir" /proc/[0-9]*/cmdline 2>/dev/null && return 0
    return 1
}

# 워크트리 하나를 지운다. symlink 는 먼저 끊어 런타임 node_modules 에 닿지 않게 한다.
_go100_remove_release_worktree() {
    local _repo="$1" _dir="$2"
    case "$_dir" in
        "$GO100_RELEASE_WORKTREE_ROOT"/frontend-release-*) ;;
        *) return 1 ;;
    esac
    [ -L "$_dir/frontend/node_modules" ] && rm -f "$_dir/frontend/node_modules"
    git -C "$_repo" worktree remove --force "$_dir" >/dev/null 2>&1 || true
    [ -e "$_dir" ] && rm -rf --one-file-system -- "$_dir"
    [ ! -e "$_dir" ]
}

# frontend-release-* 중 최신(mtime) keep 개만 남기고 git worktree prune 으로 유령을 치운다.
# 사용 중이거나 MIN_AGE 분 안에 바뀐 것(다른 세션이 만드는 중일 수 있음)은 건너뛴다. 항상 0.
go100_prune_release_worktrees() {
    local _repo="${1:-$GO100_REPO_DIR}" _keep="${2:-$GO100_RELEASE_WORKTREE_KEEP}"
    local _i=0 _d
    [[ "$_keep" =~ ^[0-9]+$ ]] || _keep=2
    while IFS= read -r _d; do
        [ -d "$_d" ] || continue
        _i=$((_i + 1))
        (( _i <= _keep )) && continue
        if _go100_path_in_use "$_d"; then
            log "  GO100_RELEASE_WT keep(in_use) $_d"
            continue
        fi
        if [ -n "$(find "$_d" -maxdepth 0 -mmin "-${GO100_RELEASE_WORKTREE_MIN_AGE_MIN}" 2>/dev/null)" ]; then
            log "  GO100_RELEASE_WT keep(recent<${GO100_RELEASE_WORKTREE_MIN_AGE_MIN}m) $_d"
            continue
        fi
        if _go100_remove_release_worktree "$_repo" "$_d"; then
            log "  GO100_RELEASE_WT removed $_d"
        else
            log "  WARN: GO100_RELEASE_WT remove failed $_d"
        fi
    done < <(ls -1dt "$GO100_RELEASE_WORKTREE_ROOT"/frontend-release-* 2>/dev/null)
    git -C "$_repo" worktree prune 2>/dev/null || true
    return 0
}

# stdout: 만든 워크트리 경로. 실패 시 1 + stderr 사유, 만들던 워크트리는 지운다.
go100_create_frontend_release_worktree() {
    local _repo="$1" _sha="$2" _dir="" _free_mb="" _fe=""
    _go100_rwt_fail() {
        echo "release_worktree: $*" >&2
        [ -n "$_dir" ] && _go100_remove_release_worktree "$_repo" "$_dir" >/dev/null 2>&1
        git -C "$_repo" worktree prune 2>/dev/null || true
        return 1
    }
    [[ "$_sha" =~ ^[0-9a-f]{7,40}$ ]] || { _go100_rwt_fail "push SHA 형식 오류: '${_sha}'"; return 1; }
    if ! git -C "$_repo" cat-file -e "${_sha}^{commit}" 2>/dev/null; then
        timeout 120 git -C "$_repo" fetch --quiet origin main >&2 2>&1 || true
    fi
    _sha=$(git -C "$_repo" rev-parse --verify --quiet "${_sha}^{commit}" 2>/dev/null) \
        || { _go100_rwt_fail "커밋 없음: $2 (repo=$_repo)"; return 1; }
    mkdir -p "$GO100_RELEASE_WORKTREE_ROOT" || { _go100_rwt_fail "루트 생성 실패: $GO100_RELEASE_WORKTREE_ROOT"; return 1; }
    _free_mb=$(df -Pm "$GO100_RELEASE_WORKTREE_ROOT" 2>/dev/null | awk 'NR==2 {print $4}')
    if ! [[ "$_free_mb" =~ ^[0-9]+$ ]] || (( _free_mb < GO100_RELEASE_WORKTREE_MIN_FREE_MB )); then
        _go100_rwt_fail "디스크 부족: free=${_free_mb:-?}MB < ${GO100_RELEASE_WORKTREE_MIN_FREE_MB}MB ($GO100_RELEASE_WORKTREE_ROOT)" || return 1
    fi
    _dir="$GO100_RELEASE_WORKTREE_ROOT/frontend-release-${_sha:0:9}-$(date +%Y%m%d-%H%M%S)"
    local _base="$_dir" _n=1
    while [ -e "$_dir" ]; do
        _n=$((_n + 1))
        _dir="${_base}-${_n}"
        if (( _n > 20 )); then
            _dir=""
            _go100_rwt_fail "경로 충돌: ${_base}-*" || return 1
        fi
    done
    git -C "$_repo" worktree add --detach "$_dir" "$_sha" >&2 2>&1 \
        || { _go100_rwt_fail "git worktree add 실패: $_dir @ $_sha"; return 1; }
    _fe="$_dir/frontend"
    [ -f "$_fe/package.json" ] || { _go100_rwt_fail "frontend/package.json 없음 @ $_sha"; return 1; }
    [ -f "$_dir/scripts/deploy_frontend_blue_green.sh" ] \
        || { _go100_rwt_fail "scripts/deploy_frontend_blue_green.sh 없음 @ $_sha"; return 1; }
    if cmp -s "$_repo/frontend/package-lock.json" "$_fe/package-lock.json" \
        && [ -x "$_repo/frontend/node_modules/.bin/next" ]; then
        ln -s "$_repo/frontend/node_modules" "$_fe/node_modules" \
            || { _go100_rwt_fail "node_modules symlink 실패"; return 1; }
        echo "release_worktree: node_modules=symlink -> $_repo/frontend/node_modules" >&2
    else
        echo "release_worktree: package-lock.json 이 런타임과 다름(또는 런타임 node_modules 없음) — 이 SHA 만 npm ci" >&2
        ( cd "$_fe" && timeout "$GO100_RELEASE_NPM_CI_TIMEOUT" npm ci --no-audit --no-fund ) >&2 2>&1 \
            || { _go100_rwt_fail "npm ci 실패 (timeout=${GO100_RELEASE_NPM_CI_TIMEOUT}s)"; return 1; }
    fi
    [[ "$(git -C "$_dir" rev-parse HEAD 2>/dev/null)" == "$_sha" ]] \
        || { _go100_rwt_fail "HEAD 불일치 (expected=$_sha)"; return 1; }
    if [ -n "$(git -C "$_dir" status --porcelain 2>/dev/null)" ]; then
        git -C "$_dir" status --porcelain 2>/dev/null | head -10 >&2
        _go100_rwt_fail "생성 직후 dirty — 게이트 통과 불가" || return 1
    fi
    echo "$_dir"
    return 0
}

# ── GO100 배포·재기동 실행 위치 (AADS-RUNNER-GO100-HOST-CONTABO92-PHASE1-20261104) ──
# 작업 수행 호스트(contabo92)와 실매매 운영 호스트(contabo14)를 나누기 위한 선택 경로다.
# GO100_DEPLOY_SSH_HOST 가 비어 있으면(기본) go100_deploy_call 은 "$@" 를 그대로 부른다 — 지금과 똑같이 로컬 실행.
# 설정하면 승인 후 단계(API 재기동, 프론트 릴리스 워크트리·BG 배포·번들 신선도, 백엔드 헬스체크, 롤백 재기동)를
# `ssh <host> bash -s` 로 그 호스트에서 돌린다. push 는 원래대로 작업 호스트에서 한다.
#   - 함수는 declare -f 로 보내므로 원격도 이 스크립트와 같은 코드를 실행한다(원격용 사본을 두지 않는다).
#   - 장중 정책 환경변수(GO100_INTRADAY_*, GO100_ALLOW_INTRADAY_DEPLOY, GO100_DEPLOY_COMPONENT)는 그 명령에만 export 한다.
#     GO100_GATE_SKIP·GO100_ALLOW_DIRTY_DEPLOY 같은 비상 우회는 넘기지 않는다 — 운영 호스트에서 직접 걸어야 한다.
#   - 종료코드는 원격 명령의 것을 그대로 돌려준다. 124/137=시간 초과, 255=ssh 실패. 0 이 아니면 stderr 와 runner.log 에 남긴다.
#   - 원격 stdout/stderr 는 그대로 흘려보내므로 호출측의 리다이렉트·캡처가 로컬과 같게 동작한다.
#   - GO100_REPO_DIR 등 경로는 양쪽이 같아야 한다(두 호스트 모두 /root/kis-autotrade-v4).
GO100_DEPLOY_SSH_HOST="${GO100_DEPLOY_SSH_HOST:-}"
GO100_DEPLOY_SSH_TIMEOUT="${GO100_DEPLOY_SSH_TIMEOUT:-2700}"
GO100_DEPLOY_SSH_CONNECT_TIMEOUT="${GO100_DEPLOY_SSH_CONNECT_TIMEOUT:-15}"
GO100_DEPLOY_SSH_BIN="${GO100_DEPLOY_SSH_BIN:-ssh}"
GO100_DEPLOY_ENV_PASS_RE='^(GO100_INTRADAY_[A-Z0-9_]+|GO100_ALLOW_INTRADAY_DEPLOY|GO100_DEPLOY_COMPONENT|GO100_RELEASE_SCOPE|GO100_RELEASE_TRADING_UNITS)$'
GO100_DEPLOY_REMOTE_FUNCS=(
    _go100_path_in_use _go100_remove_release_worktree go100_prune_release_worktrees
    go100_create_frontend_release_worktree go100_active_frontend_color verify_go100_bundle_fresh
    go100_runtime_has_sha go100_release_combo_valid go100_remote_queue_release
)
GO100_DEPLOY_REMOTE_VARS=(
    GO100_REPO_DIR GO100_NGINX_CONF GO100_RELEASE_WORKTREE_ROOT GO100_RELEASE_WORKTREE_KEEP
    GO100_RELEASE_WORKTREE_MIN_FREE_MB GO100_RELEASE_WORKTREE_MIN_AGE_MIN GO100_RELEASE_NPM_CI_TIMEOUT
)

go100_deploy_is_remote() {
    [[ -n "${GO100_DEPLOY_SSH_HOST:-}" ]]
}

# stdout: 원격에서 `bash -s` 로 읽힐 스크립트. 마지막 줄 하나에 명령과 exit 를 둔다 —
# bash 는 그 줄을 다 읽은 뒤 실행하므로 명령이 stdin 을 읽어도 스크립트를 먹지 않는다.
go100_deploy_remote_script() {
    local _v=""
    printf 'set -o pipefail\n'
    for _v in "${GO100_DEPLOY_REMOTE_VARS[@]}"; do
        [[ -n "${!_v+x}" ]] && printf '%s=%q\n' "$_v" "${!_v}"
    done
    while IFS= read -r _v; do
        [[ "$_v" =~ $GO100_DEPLOY_ENV_PASS_RE ]] && printf 'export %s=%q\n' "$_v" "${!_v}"
    done < <(compgen -e)
    declare -f "${GO100_DEPLOY_REMOTE_FUNCS[@]}"
    # 원격 log 는 stderr 로만 쓴다 — 원격에는 LOG_DIR 이 없고, stdout 캡처(워크트리 경로 등)를 더럽히지 않는다.
    # 줄 첫머리가 log() 가 아닌 printf 한 줄로 낸다 — heredoc 본문은 dup_guard(sh-dup-func)가 로컬 재정의로 오탐한다.
    printf '%s\n' 'log() { echo "[$(date '"'"'+%Y-%m-%d %H:%M:%S'"'"')] $*" >&2; }'
    printf '%q ' "$@"
    printf '</dev/null; exit $?\n'
}

# 사용: [GO100_DEPLOY_CALL_TIMEOUT=초] go100_deploy_call <함수|명령> [인자...]
go100_deploy_call() {
    (
    # 동적 범위의 job 지역값만 사용하고 상속된 데몬 값은 전달하지 않는다.
    unset GO100_RELEASE_TRADING_UNITS GO100_RELEASE_SCOPE
    case "${_go100_release_units:-}" in
        all|card119|none) export GO100_RELEASE_TRADING_UNITS="$_go100_release_units" ;;
        "") ;;
        *) return 3 ;;
    esac
    case "${_go100_release_scope:-}" in
        api_only|background_only|full|card119_only) export GO100_RELEASE_SCOPE="$_go100_release_scope" ;;
        "") ;;
        *) return 3 ;;
    esac
    if ! go100_deploy_is_remote; then
        "$@"
        return
    fi
    local _host="$GO100_DEPLOY_SSH_HOST" _t="${GO100_DEPLOY_CALL_TIMEOUT:-$GO100_DEPLOY_SSH_TIMEOUT}"
    local _rc=0 _why="" _msg=""
    [[ "$_t" =~ ^[0-9]+$ ]] && (( _t > 0 )) || _t=2700
    timeout --kill-after=15 "$_t" "$GO100_DEPLOY_SSH_BIN" -o BatchMode=yes \
        -o ConnectTimeout="$GO100_DEPLOY_SSH_CONNECT_TIMEOUT" -o ServerAliveInterval=30 -o ServerAliveCountMax=4 \
        "$_host" 'bash -s' < <(go100_deploy_remote_script "$@") || _rc=$?
    if (( _rc != 0 )); then
        case "$_rc" in
            124|137) _why="timeout_${_t}s" ;;
            255) _why="ssh_failed" ;;
            *) _why="remote_rc" ;;
        esac
        _msg="[$(date '+%Y-%m-%d %H:%M:%S')]   GO100_DEPLOY_REMOTE host=${_host} rc=${_rc} reason=${_why} cmd=${1:-}"
        echo "$_msg" >&2
        [[ -n "${LOG_DIR:-}" ]] && { echo "$_msg" >> "$LOG_DIR/runner.log"; } 2>/dev/null || true
    fi
    return "$_rc"
    )
}

# ── 원격 모드 통신 실패 구분과 운영 호스트 코드 반영 검증 (AADS-RUNNER-GO100-HOST-CONTABO92-PHASE1-20261104-R2) ──
# 원격 모드에서 124/137(시간 초과)·255(ssh 실패)는 "명령이 없음/실패" 가 아니라 "확인하지 못함" 이다.
# `test -d` 의 rc=1(없음)과 구분하지 않으면 통신 실패가 프론트 배포 생략·재기동 무시로 번지고 health 가 기존 서비스로
# 통과해 done 으로 끝난다. 로컬 모드(GO100_DEPLOY_SSH_HOST 비어 있음)는 항상 1(해당 없음)이라 기존 동작이 그대로다.
# $1=rc → 0 이면 통신 실패
go100_deploy_comm_failed() {
    go100_deploy_is_remote || return 1
    case "${1:-0}" in
        124|137|255) return 0 ;;
    esac
    return 1
}

# $1=rc → stdout: timeout | ssh_failed
go100_deploy_comm_label() {
    case "${1:-}" in
        124|137) echo "timeout" ;;
        *) echo "ssh_failed" ;;
    esac
    return 0
}

# 운영 호스트에서 실행된다(declare -f 로 전송). $1=저장소 $2=SHA(40자리) $3...=검증할 경로(파일 또는 디렉터리, 1개 이상 필수).
# 조상 관계만으로는 실행 파일이 그 SHA 내용이라는 보장이 없다 — HEAD 가 SHA 를 품고 있어도 파일을 구버전으로 미커밋 수정했거나
# 후속 커밋이 배포 커밋을 revert 했을 수 있다. 그래서 (1) SHA 가 HEAD 의 조상이고 (2) 지정 경로의 작업트리 내용이
# SHA 트리와 같을 때만 0 이다. 경로 밖(운영 작업트리의 무관한 미커밋 변경 수백 건)은 보지 않는다.
# (2) 는 git diff 를 쓰지 않는다 — diff 는 인덱스의 assume-unchanged/skip-worktree 표시와 stat 캐시를 믿어서 구버전 내용을 놓친다.
# 대신 SHA 트리(ls-tree)의 blob 해시를 파일 내용의 실제 해시(hash-object)와 비교하고, 디렉터리는 파일 시스템을 직접 훑어
# SHA 트리에 없는 파일(추적 안 됨·ignore 무관, __pycache__ 제외)이 하나라도 있으면 미반영으로 본다.
# 0=반영됨, 1=SHA 객체 없음 또는 HEAD 에 미포함, 2=저장소 아님, 3=SHA 형식 오류, 4=검증 경로 없음(fail-closed),
# 5=지정 경로의 작업트리 내용이 SHA 와 다름(미커밋 변경·revert·삭제·추가 모두 포함), 6=비교 자체를 못 함.
# 읽기 전용이다 — reset/checkout/pull 로 운영 작업트리를 건드리지 않고, 인덱스 갱신 잠금도 잡지 않는다.
go100_runtime_has_sha() {
    local _repo="${1:-}" _sha="${2:-}"
    shift 2 2>/dev/null || shift $#
    [[ "$_sha" =~ ^[0-9a-f]{40}$ ]] || return 3
    git -C "$_repo" rev-parse --git-dir >/dev/null 2>&1 || return 2
    git -C "$_repo" cat-file -e "${_sha}^{commit}" 2>/dev/null || return 1
    git -C "$_repo" merge-base --is-ancestor "$_sha" HEAD 2>/dev/null || return 1
    (( $# > 0 )) || return 4
    _repo="${_repo%/}"
    local _p="" _ent="" _meta="" _path="" _mode="" _type="" _oid="" _f="" _rel="" _i=0 _fmode="" _sent=0
    local -A _want=()
    local -a _files=() _oids=()
    _fmode=$(git -C "$_repo" config --bool core.fileMode 2>/dev/null) || _fmode=true
    for _p in "$@"; do
        _p="${_p%/}"
        [[ -n "$_p" && "$_p" != /* && "/$_p/" != *"/../"* && "/$_p/" != *"/./"* ]] || return 4
        _sent=0
        # SHA 트리의 기대 내용은 객체 DB 에서만 읽는다(인덱스·작업트리를 보지 않는다).
        while IFS= read -r -d '' _ent; do
            if [[ "$_ent" != *$'\t'* ]]; then _sent=1; continue; fi
            _meta="${_ent%%$'\t'*}"
            _path="${_ent#*$'\t'}"
            read -r _mode _type _oid <<< "$_meta"
            [[ "$_type" == "blob" ]] || return 6
            _want["$_path"]="${_mode}:${_oid}"
        done < <({ git --literal-pathspecs -C "$_repo" ls-tree -r -z --full-tree "$_sha" -- "$_p" 2>/dev/null && printf 'END\0'; })
        (( _sent == 1 )) || return 6
        # 작업트리 쪽은 SHA 트리에 없는 파일이 하나라도 있으면 미반영이다. 추적 여부·ignore 와 무관하게 파일 시스템을 직접 훑는다.
        # (__pycache__ 는 인터프리터가 재생성하는 산출물이라 제외한다.)
        if [[ -d "$_repo/$_p" && ! -L "$_repo/$_p" ]]; then
            while IFS= read -r -d '' _f; do
                _rel="${_f#"$_repo"/}"
                [[ "/$_rel/" == */__pycache__/* ]] && continue
                [[ -n "${_want[$_rel]+x}" ]] || return 5
            done < <(find "$_repo/$_p" \( -type f -o -type l \) -print0 2>/dev/null)
        elif [[ -e "$_repo/$_p" || -L "$_repo/$_p" ]]; then
            [[ -n "${_want[$_p]+x}" ]] || return 5
        fi
    done
    (( ${#_want[@]} > 0 )) || return 0
    # 추적 표시(assume-unchanged/skip-worktree)와 stat 캐시를 신뢰하지 않고 실제 파일 내용으로 blob 해시를 직접 계산해 비교한다.
    for _path in "${!_want[@]}"; do
        _mode="${_want[$_path]%%:*}"
        _oid="${_want[$_path]#*:}"
        _f="$_repo/$_path"
        [[ "$_path" == *$'\n'* ]] && return 5
        if [[ "$_mode" == "120000" ]]; then
            [[ -L "$_f" ]] || return 5
            [[ "$(printf '%s' "$(readlink "$_f")" | git -C "$_repo" hash-object --stdin 2>/dev/null)" == "$_oid" ]] || return 5
            continue
        fi
        [[ -f "$_f" && ! -L "$_f" ]] || return 5
        if [[ "$_fmode" != "false" ]]; then
            if [[ "$_mode" == "100755" ]]; then [[ -x "$_f" ]] || return 5; else [[ ! -x "$_f" ]] || return 5; fi
        fi
        _files+=("$_path")
    done
    if (( ${#_files[@]} > 0 )); then
        mapfile -t _oids < <(printf '%s\n' "${_files[@]}" | git -C "$_repo" hash-object --stdin-paths 2>/dev/null)
        (( ${#_oids[@]} == ${#_files[@]} )) || return 6
        for _i in "${!_files[@]}"; do
            [[ "${_oids[$_i]}" == "${_want[${_files[$_i]}]#*:}" ]] || return 5
        done
    fi
    return 0
}

# 배포 대상 중 운영 API 코드에 해당하는 경로만 뽑는다(stdout, 줄 단위). $1=목록 확보 여부(true|false) $2=변경 파일 목록.
# 목록이 있으면 그 중 backend/ 파일만, 목록을 못 구했거나 backend/ 가 없으면 backend/ 전체를 비교한다(보수적, fail-closed).
go100_backend_verify_paths() {
    local _ok="${1:-false}" _files="${2:-}" _out=""
    if [[ "$_ok" == "true" ]]; then
        _out=$(grep '^backend/' <<< "$_files") || true
    fi
    if [[ -n "$_out" ]]; then
        printf '%s\n' "$_out"
    else
        printf '%s\n' "backend/"
    fi
}

# 원격 모드 전용 API 재기동. fail-closed: 운영 호스트의 실행 코드(검증 경로)가 $1(SHA) 내용이 아니면 재기동 명령을 보내지 않는다.
# $1=SHA(배포는 current_sha, 롤백은 rollback_sha) $2=실패 라벨 접두(go100-api | rollback) $3...=검증 경로(생략하면 backend/)
# 반환 0=검증·재기동·재검증 완료, 1=실패. 실패 사유는 전역 GO100_REMOTE_FAIL_LABEL 에 `<접두>:<사유>` 로 남긴다
# (사유: ssh_failed | timeout | remote_sha_not_applied | remote_code_mismatch | restart_failed | remote_sha_lost).
GO100_REMOTE_FAIL_LABEL=""
go100_remote_api_restart() {
    local _sha="${1:-}" _pfx="${2:-go100-api}" _rc=0
    local -a _paths=()
    shift 2 2>/dev/null || shift $#
    _paths=("$@")
    (( ${#_paths[@]} > 0 )) || _paths=("backend/")
    GO100_REMOTE_FAIL_LABEL=""
    GO100_DEPLOY_CALL_TIMEOUT=60 go100_deploy_call go100_runtime_has_sha "$GO100_REPO_DIR" "$_sha" "${_paths[@]}" || _rc=$?
    if (( _rc != 0 )); then
        if go100_deploy_comm_failed "$_rc"; then
            GO100_REMOTE_FAIL_LABEL="${_pfx}:$(go100_deploy_comm_label "$_rc")"
        elif (( _rc == 5 )); then
            GO100_REMOTE_FAIL_LABEL="${_pfx}:remote_code_mismatch"
        else
            GO100_REMOTE_FAIL_LABEL="${_pfx}:remote_sha_not_applied"
        fi
        log "  GO100_REMOTE_RESTART_BLOCKED host=${GO100_DEPLOY_SSH_HOST} sha=${_sha:0:9} verify_rc=${_rc} label=${GO100_REMOTE_FAIL_LABEL} — 운영 호스트 코드에 SHA 미반영/확인 불가, 재기동 안 함"
        return 1
    fi
    _rc=0
    GO100_DEPLOY_CALL_TIMEOUT=180 go100_deploy_call systemctl restart go100 || _rc=$?
    if (( _rc != 0 )); then
        if go100_deploy_comm_failed "$_rc"; then
            GO100_REMOTE_FAIL_LABEL="${_pfx}:$(go100_deploy_comm_label "$_rc")"
        else
            GO100_REMOTE_FAIL_LABEL="${_pfx}:restart_failed"
        fi
        log "  GO100_REMOTE_RESTART_FAILED host=${GO100_DEPLOY_SSH_HOST} sha=${_sha:0:9} rc=${_rc} label=${GO100_REMOTE_FAIL_LABEL}"
        return 1
    fi
    _rc=0
    GO100_DEPLOY_CALL_TIMEOUT=60 go100_deploy_call go100_runtime_has_sha "$GO100_REPO_DIR" "$_sha" "${_paths[@]}" || _rc=$?
    if (( _rc != 0 )); then
        if go100_deploy_comm_failed "$_rc"; then
            GO100_REMOTE_FAIL_LABEL="${_pfx}:$(go100_deploy_comm_label "$_rc")"
        else
            GO100_REMOTE_FAIL_LABEL="${_pfx}:remote_sha_lost"
        fi
        log "  GO100_REMOTE_RESTART_UNVERIFIED host=${GO100_DEPLOY_SSH_HOST} sha=${_sha:0:9} verify_rc=${_rc} label=${GO100_REMOTE_FAIL_LABEL} — 재기동 후 SHA 재검증 실패"
        return 1
    fi
    return 0
}

# DEPLOY_ONLY 와 같은 첫 20개 물리 줄에서 GO100 메타데이터를 읽는다.
go100_instruction_header() {
    local _line _number=0 _fence="" _marker
    local _fence_pattern='^[[:space:]]*(`{3,}|~{3,})(.*)$'
    while (( _number < 20 )) && IFS= read -r _line; do
        _number=$((_number + 1))
        if [[ "$_line" =~ $_fence_pattern ]]; then
            _marker="${BASH_REMATCH[1]}"
            if [[ -z "$_fence" ]]; then
                _fence="$_marker"
            elif [[ "${_marker:0:1}" == "${_fence:0:1}" && "${BASH_REMATCH[2]}" =~ ^[[:space:]]*$ ]] &&
                 (( ${#_marker} >= ${#_fence} )); then
                _fence=""
            fi
            continue
        fi
        [[ -z "$_fence" ]] || continue
        [[ "$_line" =~ ^[[:space:]]*#{2,6}[[:space:]] ]] && break
        printf '%s\n' "$_line"
    done <<< "$1"
    return 0
}

# KEY: 값 단독 줄만 선언으로 인정한다. 미지정은 빈 값, 잘못된 선언은 stderr 로 설명한다.
go100_release_header_value() {
    local _instruction="$1" _key="$2" _allowed="$3" _line _value _selected=""
    local _pattern="^[[:space:]]*${_key}[[:space:]]*:[[:space:]]*([^[:space:]]*)[[:space:]]*$"
    while IFS= read -r _line; do
        [[ "$_line" =~ $_pattern ]] || continue
        _value="${BASH_REMATCH[1]}"
        if ! [[ "$_value" =~ ^(${_allowed})$ ]]; then
            printf '%s 값 %q 오류 (허용값 %s)\n' "$_key" "$_value" "${_allowed//|/, }" >&2
            return 1
        fi
        if [[ -n "$_selected" && "$_selected" != "$_value" ]]; then
            printf '%s 값 %q / %q 충돌 (허용값 %s)\n' "$_key" "$_selected" "$_value" "${_allowed//|/, }" >&2
            return 1
        fi
        _selected="$_value"
    done < <(go100_instruction_header "$_instruction")
    printf '%s' "$_selected"
}

go100_release_units_from_instruction() {
    go100_release_header_value "${1:-}" GO100_RELEASE_TRADING_UNITS 'all|card119|none'
}

go100_release_scope_from_instruction() {
    go100_release_header_value "${1:-}" GO100_RELEASE_SCOPE 'api_only|background_only|full|card119_only'
}

go100_release_combo_valid() {
    case "$1" in
        card119_only) [[ "$2" == card119 ]] ;;
        ""|full) return 0 ;;
        *) [[ "$2" != card119 ]] ;;
    esac
}

go100_validate_release_instruction() {
    local _job_id="$1" _session_id="$2" _instruction="$3" _scope _units
    local -n _units_out="$4" _scope_out="$5"
    if ! _units=$(go100_release_units_from_instruction "$_instruction" 2>&1); then
        _fail_job "$_job_id" "$_session_id" "invalid_go100_release_units" "$_units"
        return 1
    fi
    if ! _scope=$(go100_release_scope_from_instruction "$_instruction" 2>&1); then
        _fail_job "$_job_id" "$_session_id" "invalid_go100_release_scope" "$_scope"
        return 1
    fi
    if ! go100_release_combo_valid "$_scope" "$_units"; then
        _fail_job "$_job_id" "$_session_id" "invalid_go100_release_combo" \
            "GO100 scope=${_scope:-미지정}, units=${_units:-미지정} 조합 오류. card119_only는 card119가 필수이며, card119는 scope 미지정, full, card119_only에서만 허용됩니다."
        return 1
    fi
    _units_out="$_units"
    _scope_out="$_scope"
}

# 운영 작업트리는 읽기만 한다. 기대 blob 은 작업 호스트의 릴리스 SHA 객체에서 구한다.
# queue-release 이외 모드 실행이나 스크립트 교체는 허용하지 않는다.
go100_remote_queue_release() {
    local _repo="$1" _sha="$2" _expected="$3" _units="${4:-}" _scope="${5:-}" _actual="" _script="$1/deploy-go100.sh"
    case "$_units" in ""|all|card119|none) ;; *) return 3 ;; esac
    case "$_scope" in ""|api_only|background_only|full|card119_only) ;; *) return 3 ;; esac
    go100_release_combo_valid "$_scope" "$_units" || return 3
    [[ "$_sha" =~ ^[0-9a-f]{40}$ && "$_expected" =~ ^[0-9a-f]{40}$ ]] || return 3
    [[ -f "$_script" && ! -L "$_script" && -x "$_script" ]] || return 4
    _actual=$(git -C "$_repo" hash-object --no-filters -- "$_script") || return 4
    [[ "$_actual" == "$_expected" ]] || return 5
    grep -Eq '^[[:space:]]*queue-release[[:space:]]*\)' "$_script" || return 6
    # fail-closed: 해시는 <sha>:deploy-go100.sh 기준이라 SCOPE 도입 이전 커밋의 구판 스크립트도 통과한다.
    # 구판은 GO100_RELEASE_SCOPE 를 조용히 무시하고 실매매 유닛까지 교체할 수 있으므로 scope 지정 시 지원 여부를 확인한다(rc=7).
    [[ -z "$_scope" ]] || grep -q 'GO100_RELEASE_SCOPE' "$_script" || return 7
    (
        unset GO100_RELEASE_TRADING_UNITS GO100_RELEASE_SCOPE
        [[ -z "$_scope" ]] || export GO100_RELEASE_SCOPE="$_scope"
        [[ -z "$_units" ]] || export GO100_RELEASE_TRADING_UNITS="$_units"
        cd "$_repo" && GO100_RELEASE_SHA="$_sha" "$_script" queue-release
    )
}

# 결과는 항상 deferred 이다. 등록 성공도 실제 슬롯 반영/재기동 성공을 뜻하지 않는다.
go100_queue_backend_release() {
    local _sha="$1" _source_repo="$2" _units="${3:-}" _scope="${4:-}" _expected="" _rc=0 _reason=""
    case "$_units" in ""|all|card119|none) ;; *) return 3 ;; esac
    case "$_scope" in ""|api_only|background_only|full|card119_only) ;; *) return 3 ;; esac
    go100_release_combo_valid "$_scope" "$_units" || return 3
    GO100_RELEASE_QUEUE_LABEL="go100-api:release_queue_unavailable"
    if [[ "$_sha" =~ ^[0-9a-f]{40}$ ]]; then
        _expected=$(git -C "$_source_repo" rev-parse "${_sha}:deploy-go100.sh" 2>/dev/null) || _rc=$?
    else
        _rc=3
    fi
    if (( _rc == 0 )) && [[ "$_expected" =~ ^[0-9a-f]{40}$ ]]; then
        GO100_DEPLOY_CALL_TIMEOUT=60 go100_deploy_call go100_remote_queue_release "$GO100_REPO_DIR" "$_sha" "$_expected" "$_units" "$_scope" || _rc=$?
    else
        _rc=4
    fi
    if (( _rc == 0 )); then
        GO100_RELEASE_QUEUE_LABEL="go100-api:release_queued(${_sha})"
        _reason="pending 등록, 실제 슬롯 미반영"
    elif (( _rc == 7 )); then
        _reason="release_scope_unsupported rc=7 (원격 deploy-go100.sh 가 GO100_RELEASE_SCOPE 미지원 — 대기열 미등록)"
    else
        _reason="release_queue_unavailable rc=${_rc} (스크립트 blob/모드 확인 또는 통신/등록 실패)"
    fi
    log "  GO100_BACKEND_RELEASE_DEFERRED units=${_units:-unspecified} scope=${_scope:-unspecified} sha=${_sha} label=${GO100_RELEASE_QUEUE_LABEL} reason=${_reason}"
    post_to_chat "$session_id" "[Pipeline Runner] GO100 백엔드는 릴리스 대기열/수동 blue-green 으로 반영 필요(sha=${_sha}, units=${_units:-unspecified}, scope=${_scope:-unspecified}, 사유=${_reason}): $job_id"
    return 0
}

# ── 에러 분류 ─────────────────────────────────────────────────────────
persist_auth_recovery() {
    local job_id="$1" state="$2" reason="$3" retry_count="$4"
    local max_retries="${MAX_RETRIES:-2}" retry_after_seconds="300"
    local state_sql reason_sql
    state_sql=$(sql_escape "$state")
    reason_sql=$(sql_escape "$reason")
    if [[ "$(db_exec "SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name='pipeline_jobs' AND column_name='auth_recovery_state' LIMIT 1;" 2>/dev/null | tr -d '[:space:]')" == "1" ]]; then
        db_update "UPDATE pipeline_jobs SET auth_recovery_state=${state_sql}, updated_at=NOW() WHERE job_id='${job_id}';"
    fi
    if [[ "$(db_exec "SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name='pipeline_jobs' AND column_name='auth_recovery_metadata' LIMIT 1;" 2>/dev/null | tr -d '[:space:]')" == "1" ]]; then
        db_update "UPDATE pipeline_jobs SET auth_recovery_metadata=jsonb_build_object('reason',${reason_sql},'retry_count',${retry_count},'max_retries',${max_retries},'retry_after_seconds',${retry_after_seconds},'bounded',true), updated_at=NOW() WHERE job_id='${job_id}';"
    fi
}

classify_error() {
    local exit_code="$1" stderr_file="$2" stdout_file="$3"
    local err_content=""
    [[ -f "$stderr_file" ]] && err_content=$(tail -c 4000 "$stderr_file" 2>/dev/null)
    local out_tail=""
    [[ -f "$stdout_file" ]] && out_tail=$(tail -100 "$stdout_file" 2>/dev/null)
    local combined="${err_content}${out_tail}"

    if echo "$combined" | grep -qi "invalid_refresh_token\|invalid refresh token\|refresh_token_reused"; then
        echo "invalid_refresh_token"
    elif echo "$combined" | grep -qi "login_required\|login required"; then
        echo "login_required"
    elif echo "$combined" | grep -qi "auth_expired\|authentication expired\|auth token expired\|token_expired"; then
        echo "auth_expired"
    elif echo "$combined" | grep -qi "pc[_ -]*agent.*\(offline\|unavailable\|disconnected\)\|browser[_ -]*bridge.*\(offline\|unavailable\|disconnected\)"; then
        echo "auth_recovery_pending"
    elif [[ $exit_code -eq 124 ]] || echo "$combined" | grep -qi "timed out\|operation timed out"; then
        echo "timeout"
    elif echo "$combined" | grep -qi "refresh_token_reused"; then
        echo "codex_refresh_token_reused"
    elif echo "$combined" | grep -qi "token_expired"; then
        echo "codex_token_expired"
    elif echo "$combined" | grep -qi "invalid api key\|invalid.?key"; then
        echo "invalid_api_key"
    elif echo "$combined" | grep -qi "merge conflict\|CONFLICT\|git conflict"; then
        echo "git_conflict"
    elif echo "$combined" | grep -qi "SIGKILL\|kill -9\|Killed"; then
        echo "oom_killed"
    elif echo "$combined" | grep -qi "authentication\|unauthorized\| 401 "; then
        echo "auth_error"
    elif echo "$combined" | grep -qi "hit your weekly limit\|weekly limit\|usage limit reached\|hit your limit"; then
        # 계정 주간/사용 한도 소진 — 일시적 429(rate_limit)와 구분한다.
        # 한도는 해제 시각까지 재시도해도 소용이 없고, 빈 실패 1건마다 LLM 15회가
        # 소모된다. 2026-09-19 05:37~05:44 KST 러너 4건 연속 실패가 전부
        # type=unknown 으로 기록돼 원장만 보고는 원인을 알 수 없었다.
        local quota_line=""
        quota_line=$(printf '%s\n' "$combined" | grep -iE -m1 "hit your (weekly )?limit|weekly limit|usage limit" | head -c 120)
        if [[ -n "${quota_line//[[:space:]]/}" ]]; then
            echo "llm_quota_exhausted: ${quota_line}"
        else
            echo "llm_quota_exhausted"
        fi
    elif echo "$combined" | grep -qi "rate limit\|429\|quota exceeded"; then
        local rate_line=""
        rate_line=$(printf '%s\n' "$combined" | grep -iE -m1 "rate limit|429|quota exceeded|too many requests|you've hit your limit" | head -c 80)
        if [[ -n "${rate_line//[[:space:]]/}" ]]; then
            echo "rate_limit: ${rate_line}"
        else
            echo "rate_limit"
        fi
    elif echo "$combined" | grep -qi "No space left\|ENOSPC\|disk full"; then
        echo "disk_full"
    elif echo "$combined" | grep -qi "SyntaxError\|syntax error"; then
        echo "code_syntax_error"
    elif echo "$combined" | grep -qi "build fail\|compilation error\|ModuleNotFoundError"; then
        echo "build_fail"
    elif echo "$combined" | grep -qi "permission denied\|EACCES"; then
        echo "permission_denied"
    elif echo "$combined" | grep -qi "network\|connection refused\|ETIMEDOUT\|ECONNRESET"; then
        echo "network_error"
    elif [[ $exit_code -eq 137 || $exit_code -eq 139 ]]; then
        echo "oom_killed"
    else
        echo "unknown"
    fi
}

codex_auth_disabled_until() {
    local marker="${AADS_CODEX_AUTH_DISABLED_FILE:-/tmp/aads-codex-auth-disabled-until}"
    [[ -f "$marker" ]] || return 1
    local until_ts
    until_ts=$(cat "$marker" 2>/dev/null || echo 0)
    [[ "$until_ts" =~ ^[0-9]+$ ]] || { rm -f "$marker" 2>/dev/null || true; return 1; }
    local now_ts
    now_ts=$(date +%s)
    if [[ "$until_ts" -gt "$now_ts" ]]; then
        echo "$until_ts"
        return 0
    fi
    rm -f "$marker" 2>/dev/null || true
    return 1
}

mark_codex_auth_disabled() {
    local reason="$1"
    local marker="${AADS_CODEX_AUTH_DISABLED_FILE:-/tmp/aads-codex-auth-disabled-until}"
    local ttl="${AADS_CODEX_AUTH_DISABLED_TTL:-7200}"
    [[ "$ttl" =~ ^[0-9]+$ ]] || ttl=7200
    local until_ts=$(( $(date +%s) + ttl ))
    printf '%s\n' "$until_ts" > "$marker" 2>/dev/null || true
    log "  CODEX_AUTH_DISABLED_SET reason=${reason:0:80} until_epoch=$until_ts ttl=${ttl}s"
}

# 서버가 계정 토큰을 폐기하면(401 token_revoked) 로컬 만료 검사로는 알 수 없고, 계정을
# 1순위로 고르는 한 매 시도가 401 로 죽는다(2026-10-01 CODEX_OAUTH_JINAH). 전역 마커는
# 2026-09-19 에 사다리 6칸을 통째로 skip 시킨 전력이 있어 쓰지 않고, 해당 계정만 제외한다.
# 마커 경로 규칙(키 이름의 [^A-Za-z0-9_.-] → _)은 codex_pick_account_home 의 파이썬과 같다.
codex_revoked_marker_path() {
    local key="${1:-}"
    key="${key//[^A-Za-z0-9_.-]/_}"
    printf '%s%s' "${AADS_CODEX_REVOKED_MARKER_PREFIX:-/tmp/aads-codex-revoked-}" "$key"
}

# 실패한 codex 실행의 stderr/stdout 에서 서버측 폐기 신호를 찾는다. 401 과 폐기 문구가 둘 다
# 있어야 한다. stdout 은 모델 본문이 섞일 수 있어 짧은 것(에러 본문 크기)만 본다.
codex_failure_is_token_revoked() {
    local err_file="${1:-}" out_file="${2:-}" f size
    for f in "$err_file" "$out_file"; do
        [[ -n "$f" && -s "$f" ]] || continue
        if [[ "$f" == "$out_file" && "$f" != "$err_file" ]]; then
            size=$(wc -c < "$f" 2>/dev/null || echo 999999)
            [[ "$size" -le 4096 ]] || continue
        fi
        if grep -qiE 'token_revoked|invalidated oauth token|workspace routing discovery unauthorized' "$f" 2>/dev/null \
           && grep -qE '(^|[^0-9])401([^0-9]|$)' "$f" 2>/dev/null; then
            return 0
        fi
    done
    return 1
}

mark_codex_account_revoked() {
    local key="${1:-}" reason="${2:-http401_revoked}"
    [[ -n "$key" ]] || return 0
    local ttl="${AADS_CODEX_REVOKED_TTL:-${AADS_CODEX_AUTH_DISABLED_TTL:-7200}}"
    [[ "$ttl" =~ ^[0-9]+$ ]] || ttl=7200
    local until_ts=$(( $(date +%s) + ttl ))
    printf '%s\n' "$until_ts" > "$(codex_revoked_marker_path "$key")" 2>/dev/null || true
    log "  CODEX_ACCOUNT_REVOKED_SET key=$key reason=${reason:0:60} until_epoch=$until_ts ttl=${ttl}s"
}

# ── 사전 검증 (Pre-validation) ─────────────────────────────────────────
pre_validate() {
    local job_id="$1" project="$2" session_id="$3"
    local instruction="${4:-}"
    if [[ "$project" == "GO100" ]]; then
        local _header _validated_units _validated_scope
        _header=$(go100_instruction_header "$instruction")
        if ! is_deploy_only_instruction "$_header" &&
            grep -qE '^[[:space:]]*CEO_APPROVED_DEPLOYMENT[[:space:]]*:[[:space:]]*true[[:space:]]*$' <<< "$_header"; then
            _fail_job "$job_id" "$session_id" "deploy_requires_deploy_only_header" \
                "GO100 릴리스 작업은 DEPLOY_ONLY: true 헤더로 재제출하세요."
            return 1
        fi
        go100_validate_release_instruction "$job_id" "$session_id" "$instruction" _validated_units _validated_scope || return 1
    fi
    local workdir
    if ! workdir=$(resolve_project_workdir "$project" "$instruction"); then
        fail_invalid_aads_target "$job_id" "$session_id"
        return 1
    fi

    # 방안 A: 원격 프로젝트 판별 — workdir이 서버68에 없으므로 로컬 체크 스킵
    local is_remote=false
    if is_remote_project "$project"; then
        is_remote=true
    fi

    # 1) WORKDIR 존재 여부 (로컬 프로젝트만 체크)
    if [[ "$is_remote" == "false" ]]; then
        if [[ -z "$workdir" || ! -d "$workdir" ]]; then
            _fail_job "$job_id" "$session_id" "workdir_missing" "WORKDIR 없음: ${workdir:-undefined}"
            return 1
        fi
    else
        log "  PRE_VALIDATE: 원격 프로젝트 $project — workdir 로컬 체크 스킵"
    fi

    # 2) 디스크 공간 확인 (최소 MIN_DISK_GB) — 로컬만
    if [[ "$is_remote" == "false" ]]; then
        local avail_kb
        avail_kb=$(df -k "$workdir" 2>/dev/null | tail -1 | awk '{print $4}')
        local min_kb=$((MIN_DISK_GB * 1024 * 1024))
        if [[ -n "$avail_kb" && "$avail_kb" -lt "$min_kb" ]]; then
            _fail_job "$job_id" "$session_id" "disk_full" "디스크 부족: ${avail_kb}KB < ${min_kb}KB (최소 ${MIN_DISK_GB}GB)"
            return 1
        fi
    fi

    # 3) git dirty 상태는 절대 stash하지 않는다.
    # 작업은 run_job에서 origin/main 기반 clean worktree로 격리한다.
    if [[ "$is_remote" == "false" ]]; then
        cd "$workdir"
        if is_git_workdir "$workdir"; then
            local dirty_count
            dirty_count=$(git_dirty_count "$workdir")
            log "  PRE_VALIDATE: main dirty=${dirty_count:-unknown} — clean worktree enforced"
        fi
    fi

    return 0
}

# Submission gate: instruction text is data, never shell source.
self_verify_extract() {
    python3 -c '
import glob, json, os, re, shlex, sys
workdir = sys.argv[1]
lines = sys.stdin.readlines()
header = re.compile(r"^#{2,3}[ \t]*검증(?:[ \t]*명령)?(?:[ \t]*\(.*\))?[ \t]*$")
plain_header = re.compile(r"^검증[ \t]*명령(?:[ \t]*\([^\n]*\))?[ \t]*:?[ \t]*$")
list_item = re.compile(r"^\s*(?:[-*+]|\d+[.)])[ \t]+")
heading = re.compile(r"^#")
skip_line = re.compile(r"^\s*(?:REWORK_OF:|RESUBMIT_OF:|AUTO_REWORK_OF:|RETRY_OF_LINK:|배경)")
selected = []
has_section = False
active = False
list_only = False
for line in lines:
    stripped = line.rstrip("\r\n")
    if header.match(stripped):
        has_section = True
        active = True
        list_only = False
    elif plain_header.fullmatch(stripped):
        has_section = True
        active = True
        list_only = True
    elif heading.match(stripped):
        active = False
    elif active and list_only and stripped.strip() and not list_item.match(stripped):
        active = False
    elif active and not skip_line.match(stripped):
        selected.append(line)
if not has_section:
    print("no_section\t")
    sys.exit(0)
lines = selected
seen = set()
count = omitted = 0
prefix = re.compile(r"^(?:bash scripts/run_unit_tests\.sh|scripts/run_unit_tests\.sh|pytest|python(?:3)? -m pytest|npx vitest run|npm test|npm run test|(?:npx )?tsc|ruff check)(?:\s|$)")
options_with_value = {"-k", "--keyword", "-m", "--mark", "-c", "--config", "--config-file", "-o", "--override-ini", "-p", "-r", "--report", "-W", "--warning", "-n", "--numprocesses", "--rootdir", "--ignore", "--ignore-glob", "--deselect", "--import-mode", "--capture", "--tb", "--color", "--maxfail"}
for line in lines:
    line = line.rstrip("\r\n")
    chunks = re.findall(r"`([^`\n]+)`", line)
    backticked = bool(chunks)
    if not chunks:
        # 백틱 없는 줄: 줄머리 목록 표지(- * + 1. 1))를 떼고 명령 후보로 본다.
        chunks = [re.sub(r"^(?:[-*+]|\d+[.)])[ \t]+", "", line.strip())]
    for candidate in chunks:
        candidate = candidate.strip()
        if not backticked and list_item.match(line):
            # Only a trailing, whitespace-separated parenthetical is prose.
            candidate = re.sub(r"[ \t]+\([^()\n]*\)[ \t]*$", "", candidate).rstrip()
        if not backticked:
            try:
                tokens = shlex.split(candidate)
            except ValueError:
                tokens = []
            for i, token in enumerate(tokens):
                path = token.split("::", 1)[0]
                is_path = bool(path) and os.path.exists(os.path.join(workdir, path))
                if (i and tokens[i - 1] in options_with_value) or is_path:
                    continue
                if re.search(r"[\uac00-\ud7a3\u3130-\u318f]", token) or token.startswith(("→", "⇒")):
                    trimmed = shlex.join(tokens[:i])
                    if i >= 1 and prefix.match(trimmed):
                        candidate = trimmed
                        print("trimmed_prose\t" + json.dumps({"original": line, "command": candidate}, ensure_ascii=False))
                    break
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        unsafe = any(c in candidate for c in ";&|><$`\\")
        try:
            args = shlex.split(candidate)
        except ValueError:
            args = []
        if unsafe or not args or not prefix.match(candidate):
            if backticked and re.match(r"^(?:bash|scripts/run_unit_tests\.sh|pytest|python3|npx|npm|ruff)(?:\s|$)", candidate):
                print("skipped_unsafe\t" + candidate.replace("\t", " "))
        else:
            test_args = None
            if args[0] == "pytest":
                test_args = args[1:]
            elif args[:3] in (["python", "-m", "pytest"], ["python3", "-m", "pytest"]):
                test_args = args[3:]
            elif args[:2] == ["bash", "scripts/run_unit_tests.sh"]:
                test_args = args[2:]
            elif args[0] == "scripts/run_unit_tests.sh":
                test_args = args[1:]
            if test_args == ["--review-evidence-isolated"]:
                test_args = None
            if test_args is not None:
                targets = []
                skip = False
                end_options = False
                for arg in test_args:
                    if skip:
                        skip = False
                    elif not end_options and arg == "--":
                        end_options = True
                    elif not end_options and arg.startswith("-"):
                        skip = arg in options_with_value
                    else:
                        targets.append(arg.split("::", 1)[0])
                if not targets:
                    print("skipped_no_target\t" + shlex.join(args))
                    continue
            if count < 3:
                count += 1
                print("command\t" + shlex.join(args))
            else:
                omitted += 1
if omitted:
    print(f"omitted\t{omitted}")
' "$1"
}

# 프로젝트 디렉터리($1) 또는 git-common-dir 에 연결된 주 작업트리에서 가상환경 인터프리터를 찾는다.
# 환경변수 PIPELINE_SELF_VERIFY_PYTHON 이 지정되고 실행 가능하면 그것을 최우선으로 쓴다.
# 없으면 빈 문자열을 출력해 호출부가 시스템 기본 python 을 유지하도록 한다.
self_verify_project_python() {
    local dir="$1" cand common main
    if [[ -n "${PIPELINE_SELF_VERIFY_PYTHON:-}" && -x "${PIPELINE_SELF_VERIFY_PYTHON}" ]]; then
        printf '%s' "$PIPELINE_SELF_VERIFY_PYTHON"; return 0
    fi
    for cand in "$dir/venv/bin/python" "$dir/.venv/bin/python"; do
        [[ -x "$cand" ]] && { printf '%s' "$cand"; return 0; }
    done
    common=$(git -C "$dir" rev-parse --path-format=absolute --git-common-dir 2>/dev/null) || common=""
    if [[ -n "$common" ]]; then
        main="${common%/.git}"
        if [[ "$main" != "$common" && "$main" != "$dir" ]]; then
            for cand in "$main/venv/bin/python" "$main/.venv/bin/python"; do
                [[ -x "$cand" ]] && { printf '%s' "$cand"; return 0; }
            done
        fi
    fi
    return 0
}

# argv(2번째 인자부터)의 python/python3/pytest 시작 토큰을 프로젝트 인터프리터($1)로 바꿔 NUL 구분으로 출력한다.
# $1 이 비면 원본 그대로. bash scripts/run_unit_tests.sh 같은 다른 명령은 건드리지 않는다.
self_verify_rewrite_argv() {
    local py="$1"; shift
    if [[ -n "$py" ]]; then
        case "${1:-}" in
            python|python3|python3.[0-9]*) shift; set -- "$py" "$@" ;;
            pytest) shift; set -- "$py" -m pytest "$@" ;;
        esac
    fi
    printf '%s\0' "$@"
}

# Keep the requested/project interpreter first when one was selected. For a
# plain pytest command the host executable comes before the Python module.
self_verify_run_pytest() {
    local secs="$1" out="$2" executor_file="$3"; shift 3
    local runner rc remaining output
    local deadline=$((SECONDS + secs))
    local -a runners=("$1") launch=()
    if [[ "$1" == pytest ]]; then
        shift
    else
        shift 3
        runners+=(pytest)
    fi
    [[ "${runners[0]}" == python3 ]] || runners+=(python3)
    if [[ "${1:-}" != --review-evidence-isolated && -r scripts/run_unit_tests.sh && -f scripts/run_unit_tests.sh ]] \
        && command -v docker >/dev/null 2>&1; then
        runners+=(scripts/run_unit_tests.sh)
    fi
    for runner in "${runners[@]}"; do
        case "$runner" in
            pytest) launch=(pytest) ;;
            scripts/run_unit_tests.sh) launch=(bash "$runner") ;;
            *) launch=("$runner" -m pytest) ;;
        esac
        command -v "${launch[0]}" >/dev/null 2>&1 || continue
        remaining=$((deadline - SECONDS))
        (( remaining > 0 )) || return 124
        printf '%s\n' "${launch[*]}" >"$executor_file"
        rc=0
        timeout "$remaining" "${launch[@]}" "$@" </dev/null >"$out" 2>&1 || rc=$?
        if [[ "$runner" == scripts/run_unit_tests.sh ]]; then
            return "$rc"
        fi
        (( rc == 126 || rc == 127 )) && continue
        if (( rc == 1 )) && [[ "$runner" != pytest ]]; then
            output=$(<"$out")
            [[ "$output" == *": No module named pytest" && "$output" != *$'\n'* ]] && continue
        fi
        return "$rc"
    done
    : >"$executor_file"
    printf '%s\n' "pytest 실행기 없음 (pytest, python3 -m pytest, Docker 단위 테스트)" >"$out"
    return 127
}

# 작업트리($1) 기준으로 argv(3번째 인자부터)의 glob 메타문자(* ? [)를 포함한 비옵션 인자를 확장한다.
# 셸을 거치지 않고 python glob.glob(root_dir=..., recursive=False) + sorted 로 안전하게 처리한다.
# 옵션 인자(-k 등) 및 .. 또는 절대경로는 확장하지 않고 원문을 유지한다.
# 매치 0건인 패턴 및 확장 내역은 $2(메타 파일)에 기록한다.
# 확장된 argv 는 stdout 에 NUL(\0) 구분으로 출력된다.
self_verify_expand_argv() {
    local dir="$1" meta_out="${2:-}"; shift 2
    python3 -c '
import glob, json, os, shlex, sys

worktree = os.path.abspath(sys.argv[1])
meta_file = sys.argv[2]
orig_argv = sys.argv[3:]

if not os.path.isdir(worktree):
    sys.stdout.buffer.write(b"".join(x.encode() + b"\0" for x in orig_argv))
    sys.exit(0)

OPTIONS_WITH_ARG = set([
    "-k", "--keyword", "-m", "--mark", "-c", "--config", "--config-file",
    "-o", "--override-ini", "-p", "-r", "--report", "-W", "--warning",
    "-n", "--numprocesses", "--rootdir", "--ignore", "--ignore-glob",
    "--deselect", "--import-mode", "--capture", "--tb", "--color",
    "--maxfail", "--select", "--extend-select", "--extend-ignore",
    "--exclude", "--extend-exclude", "--target-version", "-t",
    "--testNamePattern", "--reporter", "--outputFile",
])

new_argv = []
no_matches = []
expanded = []

skip_next = False
end_of_options = False

for i, arg in enumerate(orig_argv):
    if i == 0:
        new_argv.append(arg)
        continue
    if not end_of_options:
        if skip_next:
            new_argv.append(arg)
            skip_next = False
            continue
        if arg == "--":
            end_of_options = True
            new_argv.append(arg)
            continue
        if arg.startswith("-"):
            new_argv.append(arg)
            if arg in OPTIONS_WITH_ARG:
                skip_next = True
            continue

    if not any(c in arg for c in "*?["):
        new_argv.append(arg)
        continue

    if os.path.isabs(arg) or any(part == ".." for part in arg.split("/")):
        new_argv.append(arg)
        continue

    matches = sorted(glob.glob(arg, root_dir=worktree, recursive=False))
    if not matches:
        no_matches.append(arg)
        new_argv.append(arg)
        continue

    escapes = False
    for m in matches:
        resolved = os.path.realpath(os.path.join(worktree, m))
        if not (resolved == worktree or resolved.startswith(worktree + os.sep)):
            escapes = True
            break
    if escapes:
        new_argv.append(arg)
        continue

    new_argv.extend(matches)
    expanded.append((arg, matches))

sys.stdout.buffer.write(b"".join(x.encode() + b"\0" for x in new_argv))

if meta_file:
    with open(meta_file, "w", encoding="utf-8") as f:
        for pat in no_matches:
            f.write(f"[Runner self-verify] glob 매치 0건: {pat}\n")
        if expanded:
            before_str = shlex.join(orig_argv)
            after_str = shlex.join(new_argv)
            f.write(f"[Runner self-verify] glob 확장: {before_str} -> {after_str}\n")
            event_data = {
                "before": orig_argv,
                "after": new_argv,
                "patterns": [p for p, _ in expanded],
            }
            f.write(f"EVENT:self_verify_glob_expanded:{json.dumps(event_data, ensure_ascii=False)}\n")
' "$dir" "$meta_out" "$@"
}

self_verify_classify() {
    if [[ "${3:-}" == *"This is not the tsc command you are looking for"* ]] && [[ "$1" =~ ^(npx[[:space:]]+)?tsc([[:space:]]|$) ]]; then
        printf unavailable; return
    fi
    if [[ "${4:-}" == related_tests ]]; then
        case "$2" in
            2|3|4|5) printf unavailable; return ;;
            1)
                # python -m pytest uses rc=1 when pytest itself is missing.
                if [[ "${3:-}" == *": No module named pytest" && "$3" != *$'\n'* ]] \
                    || [[ "${3:-}" == *"ImportError: Error importing plugin "*": No module named "* ]]; then
                    printf unavailable; return
                fi ;;
        esac
    elif [[ "$1" == *"--review-evidence-isolated"* && "$2" != 0 ]]; then
        printf fail; return
    fi
    case "$2" in
        0) printf pass ;;
        127) printf unavailable ;;
        2) case "$1" in 'bash scripts/run_unit_tests.sh'*|'scripts/run_unit_tests.sh'*) printf unavailable ;; *) printf fail ;; esac ;;
        *) printf fail ;;
    esac
}

# Receive expanded, pre-rewrite argv and emit only pytest positional targets.
self_verify_pytest_targets() {
    case "$1" in
        pytest|scripts/run_unit_tests.sh) shift ;;
        bash) [[ "${2:-}" == scripts/run_unit_tests.sh ]] || return 0; shift 2 ;;
        python|python3)
            [[ "${2:-}" == -m && "${3:-}" == pytest ]] || return 0
            shift 3 ;;
        *) return 0 ;;
    esac
    local arg skip_next=0 end_options=0
    for arg in "$@"; do
        if (( skip_next )); then
            skip_next=0
        elif (( ! end_options )) && [[ "$arg" == -- ]]; then
            end_options=1
        elif (( ! end_options )) && [[ "$arg" == -* ]]; then
            case "$arg" in
                -k|--keyword|-m|--mark|-c|--config|--config-file|-o|--override-ini|-p|-r|--report|-W|--warning|-n|--numprocesses|--rootdir|--ignore|--ignore-glob|--deselect|--import-mode|--capture|--tb|--color|--maxfail) skip_next=1 ;;
            esac
        else
            printf '%s\0' "${arg%%::*}"
        fi
    done
}

self_verify_related_tests() {
    local dir="$1" base="$2"; shift 2
    git -C "$dir" rev-parse --is-inside-work-tree >/dev/null 2>&1 || return 0
    [[ -n "$base" ]] || base=$(resolve_job_base_sha "$dir")
    python3 -c '
import os, re, subprocess, sys
from pathlib import Path

os.chdir(sys.argv[1])
base = sys.argv[2] or "HEAD"
excluded = {Path(target).resolve() for target in sys.argv[3:] if target}
scopes = ("app/", "tests/unit/")

def paths(output):
    return {os.fsdecode(path) for path in output.split(b"\0") if path}

def matching_tests(patterns, tests):
    if not patterns or not tests:
        return set()
    result = subprocess.run(
        ["grep", "-F", "-l", "-Z", "-f", "-", "--", *tests],
        input=os.fsencode("\n".join(sorted(patterns)) + "\n"),
        stdout=subprocess.PIPE,
    )
    if result.returncode != 1:
        result.check_returncode()
    return paths(result.stdout)

changed = paths(subprocess.check_output([
    "git", "diff", "--no-renames", "--diff-filter=d", "--name-only", "-z", base, "--", *scopes,
]))
changed.update(paths(subprocess.check_output([
    "git", "ls-files", "--others", "--exclude-standard", "-z", "--", *scopes,
])))
changed_tests = set()
path_patterns = set()
modules = set()
stems = set()
common_stems = {"main", "__init__"}
for name in changed:
    path = Path(name)
    if path.suffix != ".py" or not path.is_file():
        continue
    if name.startswith("tests/unit/") and path.name.startswith("test_"):
        changed_tests.add(name)
    elif name.startswith("app/"):
        path_patterns.add(name)
        modules.add(".".join(path.with_suffix("").parts))
        if path.stem not in common_stems:
            stems.add(path.stem)

tests = set()
if modules:
    tests = {str(path) for path in Path("tests/unit").glob("test_*.py") if path.is_file()}
tests.difference_update(changed_tests)
module_patterns = []
for module in modules:
    parent, leaf = module.rsplit(".", 1)
    module_patterns.append(re.compile(r"(?<![\w.])" + re.escape(module) + r"(?!\w)"))
    module_patterns.append(re.compile(r"\bfrom\s+" + re.escape(parent) + r"\s+import\s*\(?\s*(?:\w+(?:\s+as\s+\w+)?\s*,\s*)*" + re.escape(leaf) + r"\b"))
module_matches = set()
for name in tests:
    content = Path(name).read_text(encoding="utf-8", errors="replace")
    if any(pattern.search(content) for pattern in module_patterns):
        module_matches.add(name)
path_matches = matching_tests(path_patterns, tests - module_matches)
stem_matches = matching_tests(stems, tests - module_matches - path_matches)
changed_file = os.environ.get("SELF_VERIFY_CHANGED_FILE")
if changed_file:
    with open(changed_file, "wb") as output:
        for name in sorted(changed_tests):
            if Path(name).resolve() not in excluded:
                output.write(os.fsencode(name) + b"\0")
groups = (changed_tests, module_matches, path_matches, stem_matches)
for group in groups:
    for name in sorted(group):
        if Path(name).resolve() not in excluded:
            sys.stdout.buffer.write(os.fsencode(name) + b"\0")
' "$dir" "$base" "$@"
}

# 지시서가 적은 명령과 러너가 스스로 고른 관련 시험은 따로 센다. 관련 시험만 통과한 작업을
# '통과'로 표시하면 지시서의 시험이 실행되지 않은 사실이 가려진다.
self_verify_completion_notice() {
    local ran="${SELF_VERIFY_CMD_RAN:-0}" related="${SELF_VERIFY_RELATED_RAN:-0}" omitted="${SELF_VERIFY_OMITTED:-0}" extra=""
    if (( ran > 0 )); then
        (( related == 0 )) || extra=", 관련 시험 ${related}묶음"
        if (( ${SELF_VERIFY_BAD:-0} == 0 && omitted == 0 )); then
            printf '✅ 러너 자체 검증 통과 (명령 %s건%s)' "$ran" "$extra"
        else
            (( omitted == 0 )) || extra+=", 한도 3건을 넘은 명령 ${omitted}건은 실행 안 함"
            printf '⚠️ 러너 자체 검증 일부만 실행 (통과 %s건%s)' "$ran" "$extra"
        fi
    elif (( related > 0 )); then
        printf '⚠️ 지시서 시험 미실행 — %s. 러너가 고른 관련 시험 %s묶음만 통과했습니다.' "${SELF_VERIFY_SKIP_REASON:-실행 환경 사유}" "$related"
    else
        printf '⚠️ 러너 자체 검증 미실행 — %s. AI 검수 통과는 시험 통과가 아닙니다.' "${SELF_VERIFY_SKIP_REASON:-실행 환경 사유}"
    fi
    [[ -z "${SELF_VERIFY_SCOPE_NOTE:-}" ]] || printf '%s' "$SELF_VERIFY_SCOPE_NOTE"
}

pre_review_self_verify() {
    local jid="$1" sid="$2" dir="$3" inst="$4" base="${5:-}"
    local kind cmd rc verdict count=0 summary="" out feedback secs lock_wait unsafe_count=0 unsafe_examples="" metadata glob_meta glob_summary line
    SELF_VERIFY_PREFIX=""
    SELF_VERIFY_NOTICE=""
    # VERIFY_ONLY 종결 판정용: 실제 실행해 pass 한 명령 수 / pass 가 아닌(skipped·unavailable·lock 등) 건수
    SELF_VERIFY_RAN=0
    SELF_VERIFY_BAD=0
    SELF_VERIFY_UNSAFE=0
    # 완료 알림용: 지시서 명령 통과 수 / 관련 시험 묶음 통과 수 / 3건 한도로 실행하지 않은 명령 수
    SELF_VERIFY_CMD_RAN=0
    SELF_VERIFY_RELATED_RAN=0
    SELF_VERIFY_OMITTED=0
    # 완료 알림용: 대상 없는 ruff 를 바뀐 .py 로 좁혔거나 실행하지 않은 내역(줄마다 1건)
    SELF_VERIFY_SCOPE_NOTE=""
    SELF_VERIFY_SKIP_REASON="실행 환경 사유"
    case "${PIPELINE_SELF_VERIFY:-1}" in 0|[Ff][Aa][Ll][Ss][Ee]|[Oo][Ff][Ff]|[Nn][Oo]) SELF_VERIFY_BAD=1; SELF_VERIFY_SKIP_REASON="자체 검증 꺼짐"; return 0 ;; esac
    if printf '%s\n' "$inst" | grep -Eq '^[[:space:]]*NO_SELF_VERIFY[[:space:]]*$'; then SELF_VERIFY_BAD=1; SELF_VERIFY_SKIP_REASON="자체 검증 꺼짐"; return 0; fi
    secs="${PIPELINE_SELF_VERIFY_TIMEOUT_SEC:-900}"
    [[ "$secs" =~ ^[1-9][0-9]{0,5}$ ]] || secs=900
    lock_wait="${PIPELINE_SELF_VERIFY_LOCK_WAIT_SEC:-180}"
    [[ "$lock_wait" =~ ^[0-9]{1,6}$ ]] || lock_wait=180
    local lock_budget="${PIPELINE_SELF_VERIFY_LOCK_BUDGET_SEC:-900}" lock_try lock_attempts=0 lock_waited=0 lock_start lock_left
    [[ "$lock_budget" =~ ^[0-9]{1,6}$ ]] || lock_budget=900
    local related_max="${PIPELINE_SELF_VERIFY_RELATED_MAX:-10}" no_section=0 related_attempted=0 related_out related_label output_tail tail_lines
    [[ "$related_max" =~ ^[0-9]{1,6}$ ]] || related_max=10
    related_max=$((10#$related_max))
    local -a argv=() targets=() covered_tests=() related=() changed_related=() selected_related=()
    local related_phase=0 related_left="$secs" related_changed=0 run_secs="$secs" item changed_item is_changed
    local ruff_state ruff_list ruff_names ruff_skip=""
    local -a ruff_files=()
    while IFS=$'\t' read -r kind cmd; do
        [[ -n "$kind" ]] || continue
        if [[ "$kind" == trimmed_prose ]]; then
            record_runner_event "$jid" "trimmed_prose" "" "" "" "" "" "" "$cmd" || true
            continue
        fi
        if [[ "$kind" == no_section ]]; then
            no_section=1
            continue
        fi
        if [[ "$kind" == omitted ]]; then
            SELF_VERIFY_OMITTED="$cmd"
            summary+="[Runner self-verify] 명령 한도 3건 초과 — ${cmd}건 실행하지 않음; AI 검수 진행"$'\n'
            continue
        fi
        if [[ "$kind" == skipped_missing_path || "$kind" == skipped_no_target ]]; then
            record_runner_event "$jid" "self_verify_${kind}" || true
            SELF_VERIFY_BAD=1
            summary+="[Runner self-verify] $kind: $cmd; AI 검수 진행"$'\n'
            continue
        fi
        if [[ "$kind" != command && "$kind" != related_tests ]]; then
            unsafe_count=$((unsafe_count + 1))
            SELF_VERIFY_UNSAFE=$unsafe_count
            SELF_VERIFY_BAD=1
            if (( unsafe_count <= 3 )); then unsafe_examples+="$cmd"$'\n'; fi
            continue
        fi
        glob_summary=""
        related_label=""
        tail_lines=80
        if [[ "$kind" == related_tests ]]; then
            (( related_max > 0 )) || continue
            related_phase=$((related_phase + 1))
            if (( related_phase == 1 )); then
                related_out=$(mktemp)
                # 탐색이 일찍 끝나도(비 Git 폴더 등) 아래에서 읽을 파일은 항상 있어야 한다.
                : >"${related_out}.changed"
                if ! SELF_VERIFY_CHANGED_FILE="${related_out}.changed" self_verify_related_tests "$dir" "$base" "${covered_tests[@]}" >"$related_out"; then
                    rm -f "$related_out" "${related_out}.changed"
                    record_runner_event "$jid" "self_verify_related_discovery_unavailable" || true
                    SELF_VERIFY_BAD=1
                    summary+="[Runner self-verify] related tests unavailable: 시험 탐색 실패; AI 검수 진행"$'\n'
                    related_phase=2
                    continue
                fi
                mapfile -d '' -t related < "$related_out"
                mapfile -d '' -t changed_related < "${related_out}.changed"
                rm -f "$related_out" "${related_out}.changed"
                if (( ${#related[@]} > related_max )); then
                    metadata="{\"omitted_count\":$(( ${#related[@]} - related_max ))}"
                    record_runner_event "$jid" "self_verify_related_limit" "" "" "" "" "" "" "$metadata" || true
                fi
                selected_related=("${related[@]:0:related_max}")
            fi
            related=()
            related_changed=0
            (( related_phase == 1 )) && related_changed=1
            for item in "${selected_related[@]}"; do
                is_changed=0
                for changed_item in "${changed_related[@]}"; do
                    [[ "$item" == "$changed_item" ]] && is_changed=1 && break
                done
                if (( is_changed == related_changed )); then related+=("$item"); fi
            done
            (( ${#related[@]} > 0 )) || continue
            related_attempted=1
            # 두 묶음이 나눠 쓰는 실행 예산. 잠금 대기는 빼고 실제 실행 시간만 차감한다.
            run_secs=$related_left
            if (( run_secs <= 0 )); then
                feedback="관련 시험 시간 초과 — 완료되지 않음, 그때까지 실패 0건: ${related[*]}"
                record_runner_event "$jid" "self_verify_timeout_inconclusive" || true
                SELF_VERIFY_BAD=1
                summary+="[Runner self-verify] $feedback"$'\n'
                db_update "UPDATE pipeline_jobs SET review_feedback=COALESCE(review_feedback,'') || E'\n' || $(sql_escape "$feedback"), updated_at=NOW() WHERE job_id=$(sql_escape "$jid");"
                continue
            fi
            argv=(pytest -q "${related[@]}")
            printf -v cmd '%q ' "${argv[@]}"
            cmd="${cmd% }"
            related_label="related tests: "
            tail_lines=20
            related_attempted=1
        else
            run_secs="$secs"
            (( count < 3 )) || continue
            mapfile -d '' -t argv < <(python3 -c 'import shlex,sys; sys.stdout.buffer.write(b"".join(x.encode()+b"\0" for x in shlex.split(sys.argv[1])))' "$cmd")
            glob_meta=$(mktemp)
            mapfile -d '' -t argv < <(self_verify_expand_argv "$dir" "$glob_meta" "${argv[@]}")
            if [[ -f "$glob_meta" ]]; then
                while IFS= read -r line; do
                    if [[ "$line" == EVENT:self_verify_glob_expanded:* ]]; then
                        record_runner_event "$jid" "self_verify_glob_expanded" "" "" "" "" "" "" "${line#EVENT:self_verify_glob_expanded:}" || true
                    elif [[ -n "$line" ]]; then
                        glob_summary+="$line"$'\n'
                    fi
                done < "$glob_meta"
                rm -f "$glob_meta"
            fi
            # 대상 없는 ruff 는 저장소 전체를 검사해 이번 작업과 무관한 기존 오류로 실패한다.
            # 시작 기준과 후보 커밋 사이에서 바뀐 .py 로만 좁히고, 정할 수 없으면 실행하지 않는다.
            if [[ "${argv[0]:-}" == ruff && "${argv[1]:-}" == check ]]; then
                ruff_list=$(mktemp)
                ruff_state=$(python3 -c '
import os, re, subprocess, sys
root, base, out, *args = sys.argv[1:]
takes_value = {
    "--output-format", "-o", "--output-file", "--target-version", "--extension", "--select", "--ignore",
    "--extend-select", "--extend-ignore", "--per-file-ignores", "--extend-per-file-ignores", "--fixable",
    "--unfixable", "--extend-fixable", "--exclude", "--extend-exclude", "--cache-dir", "--stdin-filename",
    "--config", "--color"}
pending = end = target = False
for arg in args:
    if pending:
        pending = False
    elif end or arg == "-" or not arg.startswith("-"):
        target = True
    elif arg == "--":
        end = True
    else:
        pending = arg in takes_value
if target or pending:  # 값이 빠진 옵션은 그대로 실행해 ruff 가 사용법 오류로 실패하게 둔다.
    print("keep")
    sys.exit()
if not re.fullmatch(r"[0-9a-f]{40}", base):
    print("시작 기준 커밋을 알 수 없음")
    sys.exit()
names = subprocess.check_output([
    "git", "-C", root, "diff", "--no-renames", "--diff-filter=d", "--name-only", "-z", base, "HEAD", "--", "*.py",
], stderr=subprocess.DEVNULL).split(b"\0")
paths = [os.path.join(os.fsencode(root), name) for name in names]
files = [name for name, path in zip(names, paths) if name and os.path.isfile(path) and not os.path.islink(path)]
if not files:
    print("이번 작업에서 바뀐 .py 파일 없음")
    sys.exit()
with open(out, "wb") as output:
    output.write(b"".join(name + b"\0" for name in files))
print("scoped")
' "$dir" "$base" "$ruff_list" "${argv[@]:2}" 2>/dev/null) || ruff_state="바뀐 파일 목록을 읽지 못함"
                mapfile -d '' -t ruff_files < "$ruff_list"
                rm -f "$ruff_list"
                if [[ "$ruff_state" == scoped ]]; then
                    printf -v ruff_names '%s, ' "${ruff_files[@]:0:5}"
                    ruff_names="${ruff_names%, }"
                    (( ${#ruff_files[@]} <= 5 )) || ruff_names+=" 외 $(( ${#ruff_files[@]} - 5 ))개"
                    [[ " ${argv[*]} " == *" -- "* ]] || argv+=(--)
                    argv+=("${ruff_files[@]}")
                    SELF_VERIFY_SCOPE_NOTE+=$'\n'"ruff 범위: \`$cmd\` 에 대상이 없어 바뀐 .py ${#ruff_files[@]}개만 검사 — ${ruff_names}"
                    cmd+=" [바뀐 .py ${#ruff_files[@]}개만: ${ruff_names}]"
                    record_runner_event "$jid" "self_verify_ruff_scoped" "" "" "" "" "" "" "{\"files\":${#ruff_files[@]}}" || true
                elif [[ "$ruff_state" != keep ]]; then
                    ruff_skip="ruff 대상 없음(${ruff_state})"
                    SELF_VERIFY_BAD=1
                    SELF_VERIFY_SCOPE_NOTE+=$'\n'"ruff 실행 안 함: \`$cmd\` — ${ruff_state}"
                    summary+="[Runner self-verify] NOT RUN: $cmd — ${ruff_skip}; 저장소 전체로 넓히지 않음; AI 검수 진행"$'\n'
                    record_runner_event "$jid" "self_verify_skipped_no_target" || true
                    continue
                fi
            fi
            if (( related_max > 0 )); then
                mapfile -d '' -t targets < <(self_verify_pytest_targets "${argv[@]}")
                covered_tests+=("${targets[@]}")
            fi
        fi
        local vpy interp
        vpy=$(self_verify_project_python "$dir")
        mapfile -d '' -t argv < <(self_verify_rewrite_argv "$vpy" "${argv[@]}")
        case "${argv[0]:-}" in
            "$vpy") interp="$vpy (프로젝트 venv)" ;;
            python|python3|python3.[0-9]*|pytest) interp="$(command -v "${argv[0]}" 2>/dev/null || echo "${argv[0]}") (시스템 python)" ;;
            *) interp="${argv[0]:-?}" ;;
        esac
        local is_tsc=0 has_project=0 is_pytest=0 run_cwd rel_cwd cwd_suffix binary
        local -a run_dirs=() run_argv=()
        if [[ "${argv[0]:-}" == pytest || ( "${argv[1]:-}" == -m && "${argv[2]:-}" == pytest ) ]]; then
            is_pytest=1
        fi
        if [[ "${argv[0]:-}" == tsc || ( "${argv[0]:-}" == npx && "${argv[1]:-}" == tsc ) ]]; then
            is_tsc=1
            for line in "${argv[@]}"; do
                case "$line" in -p|--project|--project=*|-p?*) has_project=1 ;; esac
            done
        fi
        if (( is_tsc && ! has_project )); then
            mapfile -t run_dirs < <(python3 -c '
import os, subprocess, sys
root = os.path.realpath(sys.argv[1])
if os.path.isfile(os.path.join(root, "tsconfig.json")) and os.access(os.path.join(root, "node_modules/.bin/tsc"), os.X_OK):
    print(".")
    sys.exit()
paths = sys.argv[2].splitlines()
if not paths:
    for args in (("diff", "--name-only", "HEAD"), ("ls-files", "--others", "--exclude-standard")):
        result = subprocess.run(["git", "-C", root, *args], capture_output=True, text=True)
        paths.extend(result.stdout.splitlines())
seen = set()
for path in paths:
    if not path.endswith((".ts", ".tsx")):
        continue
    current = os.path.realpath(os.path.join(root, os.path.dirname(path)))
    while current.startswith(root + os.sep):
        if os.path.isfile(os.path.join(current, "tsconfig.json")) and os.path.isfile(os.path.join(current, "package.json")):
            rel = os.path.relpath(current, root)
            if rel not in seen:
                seen.add(rel)
                print(rel)
            break
        current = os.path.dirname(current)
' "$dir" "${actual_changed_files:-}")
            ((${#run_dirs[@]})) || run_dirs=(.)
        else
            run_dirs=(.)
        fi
        for rel_cwd in "${run_dirs[@]}"; do
        if [[ "$kind" == command ]]; then
            (( count < 3 )) || break
            count=$((count + 1))
        fi
        run_cwd="$dir/$rel_cwd"
        cwd_suffix=""
        run_argv=("${argv[@]}")
        if (( is_tsc )); then
            cwd_suffix=" cwd=$rel_cwd"
            binary="$run_cwd/node_modules/.bin/tsc"
            if [[ "${argv[0]}" == npx && -x "$binary" ]]; then
                run_argv=("$binary" "${argv[@]:2}")
                interp="$binary"
            elif [[ "${argv[0]}" == tsc && -x "$binary" && "$has_project" == 0 ]]; then
                run_argv=("$binary" "${argv[@]:1}")
                interp="$binary"
            fi
        fi
        out=$(mktemp)
        local acquired="${out}.acquired" dir_ready="${out}.dir-ready" executor_file="${out}.executor" node_reason="${out}.node-reason"
        local node_helper="${RUNNER_BUILD_VERIFY_PY:-$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/runner_build_verify.py}" node_base="$base" node_args
        [[ -f "$node_helper" ]] || node_helper="/root/aads/aads-server/scripts/runner_build_verify.py"
        rc=0
        lock_start=$SECONDS
        lock_attempts=0
        # Use the same slot files as heavy-lane shims. Holding slot zero
        # serializes this gate with workers; nested shims must not reacquire it.
        # 잠금은 총 예산(lock_budget) 안에서만 재시도한다. 모든 시도의 대기는 남은 예산 이하.
        while :; do
            lock_left=$(( lock_budget - (SECONDS - lock_start) ))
            lock_try=$lock_wait
            (( lock_try > lock_left )) && lock_try=$lock_left
            if (( lock_attempts == 0 && lock_try < 1 )); then lock_try=1; fi
            (( lock_try >= 1 )) || break
            lock_attempts=$(( lock_attempts + 1 ))
            rc=0
            if [[ "${argv[0]:-}" =~ ^(npx|npm|node)$ && ! -e "$run_cwd/node_modules" && ! -L "$run_cwd/node_modules" && -f "$run_cwd/package.json" && -f "$run_cwd/package-lock.json" ]]; then
                [[ -n "$node_base" ]] || node_base=$(resolve_job_base_sha "$dir")
            fi
            if [[ "${argv[0]:-}" =~ ^(npx|npm|node)$ && ! -e "$run_cwd/node_modules" && ! -L "$run_cwd/node_modules" && -f "$run_cwd/package.json" && -f "$run_cwd/package-lock.json" ]] && python3 -c '
import json, os, subprocess, sys
worktree, cwd, base = sys.argv[1:]
try:
    rel = os.path.relpath(os.path.realpath(cwd), os.path.realpath(worktree))
    if not base or rel == ".." or rel.startswith("../"):
        sys.exit(1)
    path = "package.json" if rel == "." else rel + "/package.json"
    data = subprocess.check_output(["git", "-C", worktree, "show", base + ":" + path], stderr=subprocess.DEVNULL)
    sys.exit(0 if json.loads(data).get("name") == "aads-dashboard" else 1)
except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
    sys.exit(1)
' "$dir" "$run_cwd" "$node_base"; then
                node_args=$(python3 -c 'import json,sys; print(json.dumps(sys.argv[1:]))' "${argv[@]}")
                if [[ -f "$node_helper" ]]; then
                    python3 "$node_helper" self-node "$run_cwd" "$dir" "$node_base" "$node_reason" "$lock_try" "$acquired" "$dir_ready" "$secs" "$node_args" "$is_tsc,$has_project" >"$out" 2>&1 || rc=$?
                else
                    : >"$dir_ready"
                    printf '%s' '준비 도구 없음' >"$node_reason"
                    rc=125
                fi
            else
            (
                cd "$run_cwd" || exit 1
                lane="${RUNNER_HEAVY_DIR:-/run/aads-runner-heavy}"
                mkdir -p "$lane" || exit 125
                : >"$dir_ready"
                exec 200>>"$lane/slot-0" || exit 125
                flock -w "$lock_try" 200 || exit 125
                printf '%s' "$SECONDS" >"$acquired"
                export AADS_HEAVY_HELD=slot-0
                if (( is_tsc )) && { [[ "${argv[0]}" == npx ]] || (( ! has_project )); } && [[ ! -x "$binary" ]]; then
                    echo "TypeScript compiler unavailable"
                    exit 127
                fi
                if (( is_pytest )); then
                    self_verify_run_pytest "$run_secs" "$out" "$executor_file" "${run_argv[@]}"
                else
                    timeout "$secs" "${run_argv[@]}" </dev/null
                fi
            ) >"$out" 2>&1 || rc=$?
            fi
            [[ -f "$node_reason" ]] && break
            [[ -f "$dir_ready" && ! -f "$acquired" ]] || break
            lock_left=$(( lock_budget - (SECONDS - lock_start) ))
            (( lock_left > 0 )) || break
            sleep 1
        done
        lock_waited=$(( SECONDS - lock_start ))
        if [[ -f "$node_reason" ]]; then
            local reason
            reason=$(<"$node_reason")
            record_runner_event "$jid" "self_verify_unavailable" || true
            SELF_VERIFY_BAD=1
            summary+="[Runner self-verify] verdict=unavailable — node_modules 준비 불가: ${reason}(러너 환경 사유 — 작업자 결함 아님)"$'\n'
            db_update "UPDATE pipeline_jobs SET review_feedback=COALESCE(review_feedback,'') || E'\n' || $(sql_escape "node_modules 준비 불가: ${reason}(러너 환경 사유 — 작업자 결함 아님)"), updated_at=NOW() WHERE job_id=$(sql_escape "$jid");"
            rm -f "$out" "$acquired" "$dir_ready" "$executor_file" "$node_reason"
            continue
        fi
        if [[ ! -f "$dir_ready" ]]; then
            record_runner_event "$jid" "self_verify_skipped_bad_dir" || true
            SELF_VERIFY_BAD=1
            summary+="[Runner self-verify] skipped: bad directory; AI 검수 진행"$'\n'
            rm -f "$out" "$acquired"
            break
        fi
        rm -f "$dir_ready"
        if [[ ! -f "$acquired" ]]; then
            metadata=$(python3 -c 'import json,sys; print(json.dumps({"waited_s":int(sys.argv[1]), "attempts":int(sys.argv[2])}))' "$lock_waited" "$lock_attempts")
            record_runner_event "$jid" "self_verify_lock_unavailable" "" "" "" "" "" "" "$metadata" || true
            SELF_VERIFY_BAD=1
            summary+="[Runner self-verify] NOT RUN: lock unavailable after ${lock_waited}s (러너 인프라 사유 — 작업자 결함 아님); AI 검수 진행"$'\n'
            rm -f "$out"
            break
        fi
        local classify_cmd="$cmd" executor="" feedback_head=""
        if [[ -f "$executor_file" ]]; then
            executor=$(<"$executor_file")
            if [[ "$executor" == 'bash scripts/run_unit_tests.sh' ]]; then
                classify_cmd="$executor"
                interp="$executor"
            elif [[ -z "$executor" ]]; then
                interp="unavailable"
            elif [[ "$executor" != "${run_argv[0]}" && "$executor" != "${run_argv[0]} -m pytest" ]]; then
                interp="$executor (시스템 python)"
            fi
        fi
        if [[ "$kind" == related_tests ]]; then
            related_left=$(( related_left - (SECONDS - $(<"$acquired")) ))
        fi
        rm -f "$acquired" "$executor_file"
        output_tail=$(tail -n "$tail_lines" "$out")
        verdict=$(self_verify_classify "$classify_cmd" "$rc" "$(cat "$out")" "$kind")
        # ruff 가 오류를 찾았으면(rc=1) 시작 기준 커밋의 같은 파일에도 있던 오류인지 비교해 늘어난 것만 실패로 본다.
        # 메시지의 줄 번호는 줄이 밀리기만 해도 바뀌므로 비교에서 뺀다. 비교하지 못하면 실패 판정을 그대로 둔다.
        local ruff_compare="" ruff_result="" ruff_note="" ruff_new ruff_existing
        if [[ "$kind" == command && "$verdict" == fail && "$rc" == 1 && "${run_argv[0]:-}" == ruff && "${run_argv[1]:-}" == check ]]; then
            ruff_compare=$(cd "$run_cwd" && timeout "$secs" python3 -c '
import collections, json, os, re, subprocess, sys
root, base, *args = sys.argv[1:]
def stop(reason):
    print("unknown\n" + reason)
    sys.exit()
with_value = {"--select", "--ignore", "--extend-select", "--extend-ignore", "--target-version"}
flags = {"--no-cache", "--isolated", "--preview", "--no-preview", "--quiet", "-q", "--no-fix"}
options, targets, i = [], [], 0
while i < len(args):
    arg = args[i]
    name = arg.split("=", 1)[0]
    if arg == "--":
        targets += args[i + 1:]
        break
    if arg == "-" or not arg.startswith("-"):
        if arg == "-":
            stop("표준 입력 검사는 비교하지 않음")
        targets.append(arg)
    elif name in with_value or name == "--output-format":
        width = 1 if "=" in arg else 2
        if name != "--output-format":
            options += args[i:i + width]
        i += width - 1
    elif arg in flags:
        options.append(arg)
    else:
        stop("비교를 지원하지 않는 옵션 " + name)
    i += 1
if not re.fullmatch(r"[0-9a-f]{40}", base):
    stop("시작 기준 커밋을 알 수 없음")
def git(*command):
    return subprocess.run(["git", "-C", root, *command], check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout
def ruff(extra, **source):
    result = subprocess.run(["ruff", "check", *options, "--output-format", "json", *extra],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **source)
    if result.returncode not in (0, 1):
        raise ValueError("ruff rc")
    return json.loads(result.stdout)
def key(row):
    return row["code"] or "syntax", re.sub(r"\bline \d+", "line N", row["message"])
try:
    tree = {}
    for entry in git("ls-tree", "-r", "-z", base).split(b"\0")[:-1]:
        meta, path = entry.split(b"\t", 1)
        mode, _, blob = meta.split()
        if mode in (b"100644", b"100755"):
            tree[os.fsdecode(path)] = blob.decode()
    moved = {}
    fields = iter(git("diff", "-M", "--diff-filter=R", "--name-status", "-z", base, "HEAD").split(b"\0")[:-1])
    for _ in fields:
        old = os.fsdecode(next(fields))
        moved[os.fsdecode(next(fields))] = old
    found = collections.defaultdict(list)
    for row in ruff(["--", *targets], stdin=subprocess.DEVNULL):
        found[os.path.relpath(os.path.realpath(row["filename"]), os.path.realpath(root))].append(row)
    if not found:
        raise ValueError("no rows")
    kept, added, lines = 0, 0, []
    for path, rows in sorted(found.items()):
        blob = tree.get(moved.get(path, path))
        before = collections.Counter()
        if blob:
            # 같은 설정과 같은 경로로 검사하도록 기준 커밋의 내용을 표준 입력으로 넘긴다.
            before.update(map(key, ruff(["--stdin-filename", path, "-"], input=git("cat-file", "blob", blob))))
        groups = collections.defaultdict(list)
        for row in rows:
            groups[key(row)].append(row["location"]["row"])
        for (code, message), places in groups.items():
            more = max(0, len(places) - before[code, message])
            added += more
            kept += len(places) - more
            if more:
                where = ", ".join(map(str, places[:5])) + (" 등" if len(places) > 5 else "")
                lines.append(f"{path}: {code} {message} — 기준 {before[code, message]}건 → 지금 {len(places)}건 (줄 {where})")
except (OSError, ValueError, KeyError, TypeError, StopIteration, subprocess.SubprocessError):
    stop("시작 기준과 비교하지 못함")
print(f"compared {added} {kept}")
print("\n".join(line[:300] for line in lines[:12]))
if len(lines) > 12:
    print(f"외 {len(lines) - 12}종")
' "$dir" "$base" "${run_argv[@]:2}" </dev/null 2>/dev/null) || ruff_compare=$'unknown\n시작 기준과 비교하지 못함'
            ruff_result="${ruff_compare%%$'\n'*}"
            if [[ "$ruff_result" =~ ^compared\ ([0-9]+)\ ([0-9]+)$ ]]; then
                # 이벤트 기록 함수도 =~ 를 쓰므로 BASH_REMATCH 는 다른 함수를 부르기 전에 옮겨 둔다.
                ruff_new="${BASH_REMATCH[1]}"
                ruff_existing="${BASH_REMATCH[2]}"
                ruff_note="새 오류 ${ruff_new}건, 시작 기준에도 있던 오류 ${ruff_existing}건"
                record_runner_event "$jid" "self_verify_ruff_compared" "" "" "" "" "" "" "{\"new\":${ruff_new},\"existing\":${ruff_existing}}" || true
                if [[ "$ruff_new" == 0 ]]; then
                    verdict=pass
                    output_tail="$ruff_note"
                else
                    output_tail="$ruff_note"$'\n'"${ruff_compare#*$'\n'}"
                fi
            else
                ruff_note="시작 기준과 비교하지 못해 전체 오류로 판정(${ruff_compare#*$'\n'})"
                output_tail+=$'\n'"$ruff_note"
            fi
            SELF_VERIFY_SCOPE_NOTE+=$'\n'"ruff 비교: \`$cmd\` — $ruff_note"
        fi
        if [[ "$kind" == related_tests && "$related_changed" == 0 && "$rc" == 124 ]] && python3 -c '
import re, sys
text = open(sys.argv[1], encoding="utf-8", errors="replace").read()
text = re.sub(r"\x1b\[[0-9;]*m", "", text)
progress = re.findall(r"(?m)^(?:.*?\.py(?:::\S+)?\s+)?([.sxfEXF]+)(?:\s+\[\s*\d+%\])?\s*$", text)
failed = re.search(r"(?m)^.*\b(?:FAILED|ERROR)\b.*$", text)
sys.exit(0 if progress and not failed and not any(re.search(r"[FE]", row) for row in progress) else 1)
' "$out"; then
            verdict=timeout_inconclusive
        fi
        feedback="[Runner self-verify] $related_label$cmd rc=$rc interpreter=$interp$cwd_suffix"$'\n'"$output_tail"
        rm -f "$out"
        summary+="[Runner self-verify] $related_label$cmd rc=$rc interpreter=$interp$cwd_suffix"
        if [[ "$kind" == related_tests && "$verdict" == unavailable ]]; then
            summary+=" — unavailable; AI 검수 진행"
        fi
        [[ -z "$ruff_note" ]] || summary+=" — ruff ${ruff_note}"
        summary+=$'\n'
        if [[ -n "$glob_summary" ]]; then
            summary+="$glob_summary"
            feedback+=$'\n'"$glob_summary"
        fi
        if [[ "$verdict" == timeout_inconclusive ]]; then
            line="관련 시험 시간 초과 — 완료되지 않음, 그때까지 실패 0건: ${related[*]}"
            summary+="[Runner self-verify] $line"$'\n'
            feedback+=$'\n'"$line"
            db_update "UPDATE pipeline_jobs SET review_feedback=COALESCE(review_feedback,'') || E'\n' || $(sql_escape "$feedback"), updated_at=NOW() WHERE job_id=$(sql_escape "$jid");"
        fi
        if [[ "$verdict" == fail ]]; then
            if [[ "$rc" == 124 ]]; then output_tail="시간 초과 — $output_tail"; feedback+=$'\n'"시간 초과"; fi
            feedback+=$'\n''수정 재호출 생략: 워커 실행은 run_job 내부의 모델/토큰/재시도 장부에 결합되어 독립 재호출 함수가 없음.'
            summary+="[Runner self-verify] 수정 재호출 생략: 워커 실행은 run_job 내부의 모델/토큰/재시도 장부에 결합되어 독립 재호출 함수가 없음."$'\n'
            SELF_VERIFY_PREFIX="$summary"
            SELF_VERIFY_BAD=1
            # VERIFY_ONLY no_changes 분기는 실패를 error 가 아니라 cancelled/no_changes(unverified)로 종결한다.
            if [[ "${SELF_VERIFY_NO_FAIL_JOB:-0}" == 1 ]]; then return 1; fi
            db_update "UPDATE pipeline_jobs SET review_feedback=COALESCE(review_feedback,'') || E'\n' || $(sql_escape "$feedback"), updated_at=NOW() WHERE job_id=$(sql_escape "$jid");"
            if [[ "$kind" != related_tests ]]; then
                output_tail=$(printf '%s\n' "$feedback" | tail -n 20)
            fi
            _fail_job "$jid" "$sid" "self_verify_failed" "$related_label$cmd rc=$rc — $output_tail"
            return 1
        fi
        record_runner_event "$jid" "self_verify_${verdict}" || true
        if [[ "$verdict" == pass ]]; then
            SELF_VERIFY_RAN=$((SELF_VERIFY_RAN + 1))
            if [[ "$kind" == related_tests ]]; then
                SELF_VERIFY_RELATED_RAN=$((SELF_VERIFY_RELATED_RAN + 1))
            else
                SELF_VERIFY_CMD_RAN=$((SELF_VERIFY_CMD_RAN + 1))
            fi
        else
            SELF_VERIFY_BAD=1
        fi
        if [[ "$verdict" == unavailable ]]; then
            if [[ -z "$SELF_VERIFY_NOTICE" && ( "$rc" == 127 || "$executor" == 'bash scripts/run_unit_tests.sh' ) ]]; then
                SELF_VERIFY_NOTICE="테스트 미실행 — 실행할 수 없는 자가검증 명령이 있습니다."
                feedback_head="$(sql_escape "$SELF_VERIFY_NOTICE") || E'\n' || "
            fi
            db_update "UPDATE pipeline_jobs SET review_feedback=${feedback_head}COALESCE(review_feedback,'') || E'\n' || $(sql_escape "$feedback"), updated_at=NOW() WHERE job_id=$(sql_escape "$jid");"
        fi
        done
    done < <(
        printf '%s\n' "$inst" | self_verify_extract "$dir"
        printf 'related_tests\nrelated_tests\n'
    )
    if (( unsafe_count > 0 )); then
        metadata=$(python3 -c 'import json,sys; print(json.dumps({"count":int(sys.argv[1]), "examples":sys.argv[2].splitlines()[:3]}))' "$unsafe_count" "$unsafe_examples")
        record_runner_event "$jid" "skipped_unsafe" "" "" "" "" "" "" "$metadata" || true
    fi
    # 관련 시험이 돌았더라도 지시서 명령이 0건이면 그 사유를 알림에 남긴다.
    if (( no_section )); then
        SELF_VERIFY_SKIP_REASON="지시서에 검증 절 없음"
    elif (( count == 0 )); then
        SELF_VERIFY_SKIP_REASON="${ruff_skip:-검증 절에 실행할 수 있는 명령 없음}"
    fi
    if (( count == 0 && ! related_attempted )); then
        SELF_VERIFY_BAD=1
        if (( no_section )); then
            record_runner_event "$jid" "self_verify_skipped_no_section" || true
            summary+="[Runner self-verify] skipped: 지시서에 '## 검증 명령' 또는 '## 검증' 절 없음 — AI 검수 진행"$'\n'
        else
            record_runner_event "$jid" "self_verify_skipped_no_cmd" || true
        fi
    fi
    SELF_VERIFY_PREFIX="$summary"
    return 0
}

# RUNNER_BUILD_VERIFY: 지시서가 지정한 빌드·게이트 명령을 작업자 대신 러너가 리뷰 전에 실행한다(H7).
# 줄이 없으면 아무 일도 하지 않는다. 파싱·판정은 scripts/runner_build_verify.py (명령은 argv 로만 전달).
# 결과 머리 '[Runner build-verify] ...' 는 SELF_VERIFY_PREFIX 에 붙어 리뷰 입력으로 넘어간다.
pre_review_build_verify() {
    local jid="$1" sid="$2" dir="$3" inst="$4"
    local helper="${RUNNER_BUILD_VERIFY_PY:-$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/runner_build_verify.py}"
    [[ -f "$helper" ]] || helper="/root/aads/aads-server/scripts/runner_build_verify.py"
    printf '%s\n' "$inst" | grep -Eq '^[[:space:]]*RUNNER_BUILD_VERIFY:' || return 0
    if [[ ! -f "$helper" ]]; then
        record_runner_event "$jid" "build_verify_unavailable" || true
        SELF_VERIFY_PREFIX="${SELF_VERIFY_PREFIX:-}[Runner build-verify] runner_build_verify.py 없음 — 지시서의 RUNNER_BUILD_VERIFY 를 실행하지 못함(러너 동기화 누락)"$'\n'
        return 0
    fi
    local secs lock_wait kind expect rel envs argv_json cmd rc verdict out feedback summary="" line frontend base
    base=$(resolve_job_base_sha "$dir")
    secs="${PIPELINE_BUILD_VERIFY_TIMEOUT_SEC:-2400}"
    [[ "$secs" =~ ^[1-9][0-9]{0,5}$ ]] || secs=2400
    while IFS=$'\t' read -r kind expect rel envs argv_json; do
        [[ -n "$kind" ]] || continue
        [[ "$envs" == "-" ]] && envs=""
        if [[ "$kind" != command ]]; then
            record_runner_event "$jid" "build_verify_unavailable" || true
            summary+="[Runner build-verify] $kind: $argv_json; 실행하지 않음"$'\n'
            continue
        fi
        local -a argv=() run_argv=()
        mapfile -d '' -t argv < <(python3 -c 'import json,sys; sys.stdout.buffer.write(b"".join(x.encode()+b"\0" for x in json.loads(sys.argv[1])))' "$argv_json")
        cmd="${argv[*]}"
        [[ -n "$envs" ]] && cmd="$envs $cmd"
        frontend=false
        lock_wait="${PIPELINE_SELF_VERIFY_LOCK_WAIT_SEC:-180}"
        [[ "$lock_wait" =~ ^[0-9]{1,6}$ ]] || lock_wait=180
        if python3 "$helper" is_frontend_build "$argv_json"; then
            frontend=true
            lock_wait="${PIPELINE_BUILD_VERIFY_LOCK_WAIT_SEC:-3600}"
            [[ "$lock_wait" =~ ^[0-9]{1,6}$ ]] || lock_wait=3600
        fi
        out=$(mktemp)
        rc=0
        python3 "$helper" execute "$dir" "$rel" "$envs" "$argv_json" "$secs" "$lock_wait" "$base" >"$out" 2>&1 || rc=$?
        if [[ "$frontend" == false && "$rc" == 125 ]] && grep -q '^build_verify_lane_unavailable ' "$out"; then
            record_runner_event "$jid" "build_verify_unavailable" || true
            summary+="[Runner build-verify] $cmd skipped: directory/lock unavailable; AI 검수 진행"$'\n'
            rm -f "$out"
            continue
        fi
        if grep -q '^build_verify_env_missing reason=' "$out"; then
            record_runner_event "$jid" "build_verify_env_missing" || true
            verdict=fail
            cmd+=" — 코드 결함 아님: 러너 빌드 환경 누락"
        else
            verdict=$(python3 "$helper" classify "$rc" "$expect")
        fi
        if [[ "$frontend" == true && ( "$rc" == 125 || "$rc" == 124 ) ]]; then verdict=fail; fi
        line="[Runner build-verify] $cmd rc=$rc expect=$expect verdict=$verdict"
        feedback="$line"$'\n'"$(tail -n 80 "$out")"
        rm -f "$out"
        summary+="$feedback"$'\n'
        record_runner_event "$jid" "build_verify_${verdict}" || true
        if [[ "$verdict" == fail ]]; then
            SELF_VERIFY_PREFIX="${SELF_VERIFY_PREFIX:-}${summary}"
            db_update "UPDATE pipeline_jobs SET review_feedback=COALESCE(review_feedback,'') || E'\n' || $(sql_escape "$feedback"), updated_at=NOW() WHERE job_id=$(sql_escape "$jid");"
            _fail_job "$jid" "$sid" "self_verify_failed" "$cmd rc=$rc expect=$expect — $(printf '%s\n' "$feedback" | tail -n 20)"
            return 1
        fi
    done < <(printf '%s\n' "$inst" | python3 "$helper" extract "$dir")
    SELF_VERIFY_PREFIX="${SELF_VERIFY_PREFIX:-}${summary}"
    return 0
}

# 빠른 실패 헬퍼 — 에러 상태 전환 + error_detail 기록
_fail_job() {
    local job_id="$1" session_id="$2" error_type="$3" detail="$4"
    local recorded_error="${5:-$error_type}"
    log "  FAIL_FAST job=$job_id type=$error_type: $detail"
    local safe_detail safe_error
    safe_detail=$(sql_escape "$detail")
    safe_error=$(sql_escape "$recorded_error")
    db_update "UPDATE pipeline_jobs SET status='error', phase='error',
               $(runner_artifact_commit_sql "$job_id")error_detail=${safe_error},
               result_output=${safe_detail},
               completed_at=NOW(), updated_at=NOW() WHERE job_id='${job_id}';"
    record_runner_event "$job_id" "job_terminal" "error" "error" "" "" "" "" "{\"error_detail\":\"${error_type}\"}"
    post_to_chat "$session_id" "❌ [Pipeline Runner] 사전 검증 실패 (${error_type}): ${detail:0:500}"
    _reap_job_test_containers "$job_id" || true
    _notify_ai "$job_id"
}

# ── 프로젝트 Lock 체크 (동시실행 방지) ──────────────────────────────────
# 같은 프로젝트에서 running/claimed 작업이 있으면 1(locked) 반환
check_project_lock() {
    local project="$1" exclude_job_id="$2"
    local running_count
    running_count=$(db_exec "SELECT count(*) FROM pipeline_jobs
                             WHERE project='${project}' AND status IN ('running','claimed')
                             AND job_id != '${exclude_job_id}' $(runner_pool_host_scope_sql);" 2>/dev/null)
    running_count="${running_count// /}"
    if [[ -n "$running_count" && "$running_count" -ge "${MAX_CONCURRENT_PER_PROJECT}" ]]; then
        echo "$running_count"
        return 1
    fi
    return 0
}

# 작업 완료/에러 후 같은 프로젝트의 다음 queued 작업을 자동 시작 대기열로 승격
promote_next_queued() {
    local project="$1"
    # running/claimed 작업이 아직 있으면 승격하지 않음
    local still_running
    still_running=$(db_exec "SELECT count(*) FROM pipeline_jobs
                             WHERE project='${project}' AND status IN ('running','claimed') $(runner_pool_host_scope_sql);" 2>/dev/null)
    still_running="${still_running// /}"
    if [[ -n "$still_running" && "$still_running" -ge "${MAX_CONCURRENT_PER_PROJECT}" ]]; then
        return 0
    fi

    # AADS-211: depends_on 체크 — 의존 작업이 done이 아닌 queued 작업은 스킵
    local next_job
    next_job=$(db_exec "SELECT job_id FROM pipeline_jobs
                        WHERE project='${project}' AND status='queued' AND phase IN ('queued','coding')
                          AND (depends_on IS NULL OR EXISTS (
                               SELECT 1 FROM pipeline_jobs dep
                               WHERE dep.job_id = pipeline_jobs.depends_on AND dep.status = 'done'))
                        ORDER BY CASE WHEN instruction ~* '(^|[[:space:]])PRIORITY:[[:space:]]*P0' THEN 1 ELSE 0 END DESC,
                                 CASE WHEN logs @> '[{\"event\": \"file_conflict_dependency_requeued\"}]'::jsonb THEN 1 ELSE 0 END DESC,
                                 COALESCE(priority, 0) DESC, created_at ASC LIMIT 1;" 2>/dev/null) || true
    next_job="${next_job// /}"
    if [[ -n "$next_job" ]]; then
        log "  PROMOTE_READY: 프로젝트 $project 의 다음 대기 작업 $next_job — 메인루프에서 곧 클레임"
    fi
}

cleanup_blocked_dependencies() {
    local released blocked_existing blocked_missing

    # ── 자동 부여된 의존성은 부모가 죽으면 풀어준다 (AADS-RUNNER-AUTODEP-RELEASE) ──
    # 2026-09-16, 잡 하나가 error 로 끝나자 뒤에 줄 서 있던 잡 4개가 연쇄로 취소됐다
    # (5a2953e2 → 863c0791, 97dcd84b → e7597fb8). 네 건 모두 사람이 건 의존성이 아니라
    # **같은 파일을 만진다는 이유로 시스템이 자동으로 건 것**이었다. 서로 다른 세션의
    # 작업이 남의 실패에 끌려 죽었다.
    #
    # 자동 의존성의 목적은 같은 파일을 동시에 고치지 않게 줄을 세우는 것 하나뿐이다.
    # 부모가 terminal 로 끝났으면 그 파일을 더 건드리지 않는다 — 줄 설 이유가 사라진다.
    # 그래서 취소가 아니라 **의존성만 풀고 대기열에 그대로 남긴다.**
    # 사람이 명시한 depends_on 은 "저게 끝나야 이게 의미가 있다" 는 뜻이므로 종전대로 취소한다.
    # 2026-09-19 추가 — cancelled 는 실패가 아니다.
    #
    # 이날 배치 릴리스 체인 5건이 통째로 멈췄다. 선두가 cancelled(중복이라 OPS 가
    # 거둔 것)로 끝나자 뒤의 4건이 "선행 작업이 cancelled 라 자동 진행 불가"로
    # 연쇄 취소 대상이 됐다. 그런데 cancelled 는 대부분 **중복·대체·수동 회수**이고,
    # "이 일을 하지 말라"는 뜻이 아니다. 뒤 작업은 여전히 해야 한다.
    # 그래서 명시적 depends_on 이라도 부모가 cancelled 면 **취소하지 않고 의존성만 푼다.**
    # 진짜 실패(error/rejected/rejected_done)는 종전대로 뒤를 막는다.
    #
    # 2026-10-06 예외 — blocked_dependency 로 취소된 부모는 "취소"가 아니라 상류 실패의 전파다.
    # 체인 runner-1d168a6d → runner-f3378426 → runner-1fc518dc(둘 다 명시 depends_on):
    # 1d168a6d 가 error(approval_commit_failed) 로 끝나 f3378426 이 blocked_dependency 로 취소되자,
    # 위 규칙이 그 취소를 "실패 아님"으로 읽어 1fc518dc 의 의존성을 풀었고 선행 결과 없이 시작됐다.
    # 그래서 cancelled 면제는 phase<>'blocked_dependency' 일 때만 적용하고, 그 경우는 아래
    # blocked_existing 가 자식도 blocked_dependency 로 연쇄 차단한다(원 상류를 error_detail 에 남김).
    #
    # 2026-11-06 예외 — no_changes 로 취소된 부모도 "취소"가 아니라 산출물 없음이다.
    # runner-2602a50f 가 no_changes(기반 커밋 없음)로 cancelled 되자 위 규칙이 명시 depends_on 후속
    # runner-86430d62·8a3b6504·f92de71a·bbd01643 의 의존성을 풀었다. 4건이 선행 결과 없이 시작돼
    # 3건은 no_changes, 1건은 API 없이 화면만 만들어 반려됐다. no_changes 는 중복·대체·수동 회수가
    # 아니라 "선행이 산출물을 못 냈다"는 뜻이므로 blocked_dependency 와 같이 취급한다.
    # 판정은 error_detail 접두 'no_changes' (기록 지점이 'no_changes' 또는 'no_changes: <첫 줄>' 을 쓴다).
    # 자동 부여(file_conflict_auto_dependency) 의존성은 종전대로 풀린다. (DEPLOY_ONLY 예외는 2026-11-30 폐지 — 아래 blocked_existing 주석 참조)
    released=$(db_exec "UPDATE pipeline_jobs p SET depends_on=NULL,
                        review_feedback=COALESCE(p.review_feedback,'') || E'\n[Runner Guard] 선행 작업 ' || p.depends_on || ' 이 ' || dep.status || CASE WHEN dep.status='cancelled' AND COALESCE(dep.phase,'') <> 'blocked_dependency' AND COALESCE(dep.error_detail,'') NOT LIKE 'no_changes%' THEN ' 로 끝났다 — 취소는 실패가 아니므로 의존성만 풀고 단독 실행한다' ELSE ' 로 끝나 같은 파일을 더 건드리지 않는다 — 자동 부여된 의존성을 풀고 단독 실행한다' END,
                        updated_at=NOW()
                        FROM pipeline_jobs dep
                        WHERE p.depends_on = dep.job_id
                          AND p.status='queued'
                          AND p.phase IN ('queued','coding')
                          AND dep.status IN ('error','rejected','rejected_done','cancelled')
                          AND (p.logs @> '[{\"event\": \"file_conflict_auto_dependency\"}]'::jsonb
                               OR (dep.status = 'cancelled' AND COALESCE(dep.phase,'') <> 'blocked_dependency'
                                   AND COALESCE(dep.error_detail,'') NOT LIKE 'no_changes%'))
                        RETURNING p.job_id;" 2>/dev/null) || true

    blocked_existing=$(db_exec "UPDATE pipeline_jobs p SET status='cancelled',
                                phase='blocked_dependency',
                                error_detail='blocked_dependency: parent ' || p.depends_on || ' is ' || dep.status
                                    || CASE WHEN dep.phase='blocked_dependency'
                                            THEN ' (root ' || COALESCE(substring(dep.error_detail from 'root ([A-Za-z0-9_-]+)'),
                                                                       substring(dep.error_detail from 'parent ([A-Za-z0-9_-]+) is'),
                                                                       dep.job_id) || ')'
                                            WHEN dep.status='cancelled' AND COALESCE(dep.error_detail,'') LIKE 'no_changes%'
                                            THEN '(no_changes)'
                                            ELSE '' END,
                                review_feedback=COALESCE(p.review_feedback,'') || E'\n[Runner Guard] 선행 작업 ' || p.depends_on || ' 상태가 ' || dep.status || '라 자동 진행 불가 — blocked_dependency로 종결',
                                completed_at=NOW(), updated_at=NOW()
                                FROM pipeline_jobs dep
                                WHERE p.depends_on = dep.job_id
                                  AND p.status='queued'
                                  AND p.phase IN ('queued','coding')
                                  AND (dep.status IN ('error','rejected','rejected_done')
                                       OR (dep.status='cancelled' AND (dep.phase='blocked_dependency'
                                                                 OR COALESCE(dep.error_detail,'') LIKE 'no_changes%')))
                                  AND NOT (p.logs @> '[{\"event\": \"file_conflict_auto_dependency\"}]'::jsonb)
                                  -- 릴리스 잡(DEPLOY_ONLY)도 예외가 아니다 (AADS-RUNNER-DEPLOY-DEPENDENCY-DEADLOCK-20261130).
                                  -- 명시 depends_on 이 실패한 부모를 가리키면 claim(dep.status='done' 만 허용)이 영구히
                                  -- 통과하지 못해 배포잡이 queued 로 남는다(오류 사전 runner.deploy_only_failed_dependency_queue_stall).
                                  -- 파일충돌 자동 의존은 위 NOT 조건으로 이미 제외되어 released 가 풀어준다.
                                RETURNING p.job_id;" 2>/dev/null) || true
    blocked_missing=$(db_exec "UPDATE pipeline_jobs p SET status='cancelled',
                               phase='blocked_dependency',
                               error_detail='blocked_dependency: parent ' || p.depends_on || ' is missing',
                               review_feedback=COALESCE(p.review_feedback,'') || E'\n[Runner Guard] 선행 작업 ' || p.depends_on || ' 이 DB에 없어 자동 진행 불가 — blocked_dependency로 종결',
                               completed_at=NOW(), updated_at=NOW()
                               WHERE p.status='queued'
                                 AND p.phase IN ('queued','coding')
                                 AND p.depends_on IS NOT NULL
                                 AND NOT (p.logs @> '[{\"event\": \"file_conflict_auto_dependency\"}]'::jsonb)
                                 AND NOT EXISTS (
                                     SELECT 1 FROM pipeline_jobs dep
                                     WHERE dep.job_id = p.depends_on
                                 )
                               RETURNING p.job_id;" 2>/dev/null) || true
    if [[ -n "$released" ]]; then
        log "  AUTODEP_RELEASED ${released//$'\n'/,} — 부모가 terminal 이라 자동 의존성 해제, 대기열 유지"
    fi
    if [[ -n "$blocked_existing$blocked_missing" ]]; then
        log "  BLOCKED_DEPENDENCY_CLEANUP existing=${blocked_existing//$'\n'/,} missing=${blocked_missing//$'\n'/,}"
    fi

    warn_stuck_dependency_queue
    apply_batch_release_directive
}

# 교착 안전망 — 부모가 terminal(done 이외)인데 queued 로 남은 잡을 경고한다.
#
# claim SQL 은 dep.status='done' 만 허용하므로, 취소 분기(cleanup_blocked_dependencies)와
# 해제 분기 어느 쪽에도 걸리지 않은 잡은 영구히 claim 되지 않는다. 2026-09-30 에는
# 그런 잡 하나가 큐 선두에서 2시간 40분간 조용히 큐 전체를 세웠다.
# 여기서는 상태를 바꾸지 않는다 — 보이게 만드는 것까지만 한다.
#
# 대기 경과 = 부모가 terminal 이 된 시각(없으면 잡 생성 시각) 중 늦은 쪽부터의 분.
# 부모가 방금 끝나 가드가 곧 처리할 잡을 경고하지 않도록 임계(기본 30분)를 둔다.
# 환경변수: DEP_STUCK_WARN_MIN(30) / DEP_STUCK_CHECK_INTERVAL_SEC(300) / DEP_STUCK_REWARN_SEC(1800)
_dep_stuck_sql() {
    local warn_min="$1"
    printf '%s' "SELECT p.job_id, COALESCE(p.depends_on,''), COALESCE(dep.status,'missing'),
        FLOOR(EXTRACT(EPOCH FROM (NOW() - GREATEST(p.created_at, COALESCE(dep.completed_at, dep.updated_at)))) / 60)::int,
        COALESCE(p.chat_session_id,'')
      FROM pipeline_jobs p
      LEFT JOIN pipeline_jobs dep ON dep.job_id = p.depends_on
      WHERE p.status='queued'
        AND p.depends_on IS NOT NULL
        AND (dep.job_id IS NULL OR dep.status IN ('error','rejected','rejected_done','cancelled'))
        AND NOW() - GREATEST(p.created_at, COALESCE(dep.completed_at, dep.updated_at)) >= INTERVAL '${warn_min} minutes'
      ORDER BY p.created_at;"
}

declare -gA _DEP_STUCK_WARNED=()
_DEP_STUCK_LAST_CHECK=0

warn_stuck_dependency_queue() {
    local warn_min="${DEP_STUCK_WARN_MIN:-30}"
    local check_iv="${DEP_STUCK_CHECK_INTERVAL_SEC:-300}"
    local rewarn_iv="${DEP_STUCK_REWARN_SEC:-1800}"
    [[ "$warn_min" =~ ^[0-9]{1,5}$ ]] || warn_min=30
    [[ "$check_iv" =~ ^[0-9]{1,6}$ ]] || check_iv=300
    [[ "$rewarn_iv" =~ ^[0-9]{1,6}$ ]] || rewarn_iv=1800

    local now
    now=$(date +%s)
    (( now - _DEP_STUCK_LAST_CHECK >= check_iv )) || return 0
    _DEP_STUCK_LAST_CHECK=$now

    local rows
    rows=$(db_exec "$(_dep_stuck_sql "$warn_min")" 2>/dev/null) || return 0
    [[ -n "$rows" ]] || return 0

    local s_job s_parent s_pstatus s_wait s_session last msg
    while IFS=$'\x1e' read -r s_job s_parent s_pstatus s_wait s_session; do
        [[ "$s_job" =~ ^[a-zA-Z0-9_-]+$ ]] || continue
        last="${_DEP_STUCK_WARNED[$s_job]:-0}"
        (( now - last >= rewarn_iv )) || continue
        _DEP_STUCK_WARNED[$s_job]=$now
        msg="⚠️ [Pipeline Runner] 큐 교착 의심: ${s_job} 이 선행 ${s_parent}(status=${s_pstatus}) 때문에 ${s_wait}분째 queued 로 남아 있다 — claim 조건(dep.status='done')을 영원히 만족하지 못한다. 자동 조치는 하지 않았다. 수동 확인 필요(선행 재실행 또는 depends_on 해제/취소)."
        log "  DEP_STUCK_WARN job=$s_job parent=$s_parent parent_status=$s_pstatus wait_min=$s_wait"
        post_to_chat "$s_session" "$msg" || true
    done <<< "$rows"
}

# 배치 릴리스 창이 열려 있으면 새로 들어온 잡에도 같은 지시를 붙인다.
#
# 2026-09-18 에 대기 잡 4건을 "커밋·푸시까지만" 으로 묶어 배포를 1회로 줄였는데,
# 편입이 **수동 UPDATE** 라 그 뒤 들어온 잡은 매번 샜다. 09-18 에 2건, 09-19 에
# runner-90cf3402 가 또 샜다 — 샌 잡은 자기 혼자 배포해 "배포가 잦다" 는 문제를
# 되살린다. 제출 경로(API·MCP·수동 INSERT)가 여럿이라 한 곳을 고쳐서는 못 막는다.
# 큐를 보는 이 자리에서 붙이면 경로와 무관하게 걸린다.
#
# 창의 정의: 같은 프로젝트에 배치 지시를 단 잡이 아직 살아 있으면(queued/running/
# review_hold) 창이 열린 것으로 본다. 그 잡들이 모두 끝나면 자동으로 닫힌다.
# 릴리스 잡(DEPLOY_ONLY)에는 붙이지 않는다 — 붙이면 자기가 자기를 막는다.
apply_batch_release_directive() {
    local attached
    attached=$(db_exec "UPDATE pipeline_jobs p
                        SET instruction = p.instruction || E'\n\n## [OPS 배치 릴리스 지시 — 자동 부착]\n이 잡은 커밋까지만 수행한다. 빌드·배포·재기동은 금지한다.\npush 이후의 릴리스는 별도 DEPLOY_ONLY 잡이 최신 origin/main 을 1회 배포하여 이 잡을 포함해 일괄 반영한다.',
                            updated_at=NOW()
                        WHERE p.status='queued'
                          AND p.phase IN ('queued','coding')
                          AND p.instruction NOT ILIKE '%OPS 배치 릴리스 지시%'
                          AND p.instruction NOT ILIKE '%DEPLOY_ONLY%'
                          AND EXISTS (SELECT 1 FROM pipeline_jobs q
                                      WHERE q.project = p.project
                                        AND q.job_id <> p.job_id
                                        AND q.status IN ('queued','running','review_hold')
                                        AND q.instruction ILIKE '%OPS 배치 릴리스 지시%')
                        RETURNING p.job_id;" 2>/dev/null) || true
    if [[ -n "$attached" ]]; then
        log "  BATCH_DIRECTIVE_ATTACHED ${attached//$'\n'/,} — 배치 릴리스 창이 열려 있어 커밋·푸시까지만 수행하도록 편입"
    fi
}

# ── 중복 작업 확인 ─────────────────────────────────────────────────────
compute_instruction_hash() {
    echo -n "${2}:${1}" | sha256sum | cut -d' ' -f1 | head -c 16
}

check_duplicate() {
    local job_id="$1" project="$2" instruction="$3"
    local inst_hash
    inst_hash=$(compute_instruction_hash "$instruction" "$project")

    # instruction_hash 저장
    db_update "UPDATE pipeline_jobs SET instruction_hash='${inst_hash}' WHERE job_id='${job_id}';"

    # 같은 프로젝트에서 running 상태 작업이 이미 있으면 → queued로 되돌림 (동시 실행 방지)
    local running_count
    if running_count=$(check_project_lock "$project" "$job_id"); then
        : # lock 없음 — 계속 진행
    else
        log "  LOCK: 프로젝트 $project 에 running 작업 ${running_count}개 — $job_id 를 queued로 되돌림"
        db_update "UPDATE pipeline_jobs SET status='queued', phase='queued', updated_at=NOW() WHERE job_id='${job_id}';"
        return 1
    fi

    # 중복 제출 방지: 10분 내 done이면 경고, 진행 중인 동일 작업이 있으면 차단.
    # 이미 cancelled/dedup_blocked 인 작업은 "진행 중"이 아니다 — 예전에는 NOT IN (done,error,
    # rejected_done) 이라 제출 측 dedup 으로 취소된 형제를 근거로 자신을 취소해 둘 다 사라졌다
    # (runner-62f55395 ↔ runner-7f065ebd, 2026-10-02). queued/claimed 끼리는 (created_at, job_id)
    # 가 앞선 쪽만 근거가 되므로 동시에 서로를 취소하는 일도 없다.
    local dup_job
    dup_job=$(db_exec "SELECT d.job_id FROM pipeline_jobs d, pipeline_jobs me
                       WHERE me.job_id='${job_id}'
                         AND d.project='${project}'
                         AND d.instruction_hash='${inst_hash}'
                         AND d.job_id != me.job_id
                         AND COALESCE(d.phase,'') <> 'dedup_blocked'
                         AND (
                           (d.status NOT IN ('done','error','rejected_done','cancelled','queued','claimed'))
                           OR (d.status IN ('queued','claimed')
                               AND (d.created_at, d.job_id) < (me.created_at, me.job_id))
                           OR (d.status = 'done' AND d.updated_at > NOW() - INTERVAL '10 minutes')
                         )
                       LIMIT 1;" 2>/dev/null) || true
    if [[ -n "$dup_job" ]]; then
        dup_job="${dup_job// /}"
        # 10분 내 done이거나 아직 진행 중이면 차단
        local dup_status dup_phase
        dup_status=$(db_exec "SELECT status FROM pipeline_jobs WHERE job_id='${dup_job}';" 2>/dev/null) || true
        dup_status="${dup_status// /}"
        dup_phase=$(db_exec "SELECT COALESCE(phase,'') FROM pipeline_jobs WHERE job_id='${dup_job}';" 2>/dev/null) || true
        dup_phase="${dup_phase// /}"
        # 취소 직전 재확인: 가리키는 작업이 그 사이 취소/종료됐으면 자신이 진행한다.
        if [[ -z "$dup_status" || "$dup_status" =~ ^(cancelled|error|rejected_done)$ || "$dup_phase" == "dedup_blocked" ]]; then
            log "  DEDUP_SKIP: 기존 작업 $dup_job 이 이미 비활성(${dup_status:-없음}/${dup_phase}) — $job_id 는 계속 진행"
        elif [[ "$dup_status" != "done" ]]; then
            log "  DEDUP_BLOCK: 동일 작업 진행 중: $dup_job ($dup_status) — $job_id 차단"
            db_update "UPDATE pipeline_jobs SET status='cancelled', phase='dedup_blocked',
                       error_detail='dedup_blocked: 기존 작업 ${dup_job} 계속 진행',
                       review_feedback=E'[중복 차단] 동일 작업 진행 중: ${dup_job} (${dup_status})',
                       completed_at=NOW(), updated_at=NOW() WHERE job_id='${job_id}';"
            record_runner_event "$job_id" "job_terminal" "cancelled" "dedup_blocked" "" "" "" "" "{\"reason\":\"dedup_blocked\",\"existing_job\":\"${dup_job}\"}"
            return 1
        else
            log "  DEDUP_WARN: 10분 내 동일 작업 완료: $dup_job (계속 실행하되 경고)"
            db_update "UPDATE pipeline_jobs SET review_feedback=COALESCE(review_feedback,'') || E'\n[DEDUP 경고] 유사 작업: ${dup_job}',
                       updated_at=NOW() WHERE job_id='${job_id}';"
        fi
    fi

    return 0
}

# ── 프로세스 생존 확인 (watchdog) ──────────────────────────────────────
# 이 러너가 가져간 작업만(서버 정보 없는 옛 작업 포함). runner_pid 는 그 작업을 돌린 서버의
# 프로세스 번호라 다른 서버에서 kill -0/kill 하면 안 된다. 2026-11-04 116 watchdog 가
# contabo42 작업(pid 48727)을 116 에서 찾지 못해 WATCHDOG_DEAD_PROCESS 로 error 전환했고,
# 42 는 그 상태를 보고 정상 실행 중이던 작업을 스스로 종료했다(runner-9b48ed0c).
runner_own_jobs_sql() {
    printf "AND (runner_host IS NULL OR runner_host = '%s')" "${RUNNER_HOST_NAME//\'/\'\'}"
}

_watchdog_check() {
    local filter="$1"
    # 모델 실행과 리뷰는 서로 다른 예산을 사용한다. 리뷰 진입 시 updated_at을
    # 갱신하므로 긴 모델 실행 직후 정상 리뷰가 전체 job 상한에 잘리지 않는다.
    local timed_out
    timed_out=$(db_exec "UPDATE pipeline_jobs SET status='error', phase='error',
                         error_detail='timeout_max_runtime',
                         review_feedback=COALESCE(review_feedback,'') || E'\n[Watchdog] 단계별 최대 실행시간 초과 타임아웃',
                         completed_at=NOW(), updated_at=NOW()
                         WHERE status='running'
                           AND started_at IS NOT NULL
                           AND (
                             (phase = 'ai_review'
                              AND updated_at < NOW() - INTERVAL '${AADS_REVIEW_MAX_RUNTIME} seconds')
                             OR
                             (phase IS DISTINCT FROM 'ai_review'
                              AND started_at < NOW() - INTERVAL '${MAX_JOB_RUNTIME} seconds')
                           )
                           $filter $(runner_own_jobs_sql)
                         RETURNING job_id;" 2>/dev/null) || true
    if [[ -n "$timed_out" ]]; then
        log "  WATCHDOG_TIMEOUT: $timed_out"
        # 타임아웃된 작업의 session_id 조회 → 채팅 알림 + AI 자동 반응
        for t_job in $timed_out; do
            t_job="${t_job// /}"
            [[ -z "$t_job" ]] && continue
            local t_session t_project t_pid t_scope
            IFS=$'\x1e' read -r t_session t_project t_pid t_scope <<< "$(db_exec "SELECT chat_session_id, project, runner_pid, COALESCE(parallel_group, '') FROM pipeline_jobs WHERE job_id='${t_job}';" 2>/dev/null || true)"
            t_session="${t_session// /}"
            t_project="${t_project// /}"
            t_pid="${t_pid// /}"
            t_scope="${t_scope// /}"
            if [[ "$t_pid" =~ ^[1-9][0-9]*$ ]] && kill -0 "$t_pid" 2>/dev/null; then
                pkill -TERM -P "$t_pid" 2>/dev/null || true
                kill -TERM "$t_pid" 2>/dev/null || true
            fi
            db_update "UPDATE pipeline_jobs SET runner_pid=NULL WHERE job_id='${t_job}' AND status='error';" || true
            _release_work_lock "$t_project" "$t_job" "$t_scope"
            post_to_chat "$t_session" "⏰ [Pipeline Runner] 단계별 실행시간 초과: $t_job — 자동 종료됨"
            record_runner_event "$t_job" "job_terminal" "error" "error" "" "" "" "" "{\"error_detail\":\"timeout_max_runtime\"}"
            _notify_ai "$t_job"
            promote_next_queued "${t_project// /}"
        done
    fi

    # running 상태이면서 runner_pid가 설정된 작업 — 프로세스 생존 확인
    local stale_rows
    stale_rows=$(db_exec "SELECT job_id, runner_pid FROM pipeline_jobs
                          WHERE status='running' AND runner_pid IS NOT NULL
                          $filter $(runner_own_jobs_sql);" 2>/dev/null) || true

    if [[ -n "$stale_rows" ]]; then
        while IFS=$'\x1e' read -r s_job_id s_pid; do
            s_pid="${s_pid// /}"
            s_job_id="${s_job_id// /}"
            [[ -z "$s_job_id" || -z "$s_pid" ]] && continue
            # 프로세스가 죽었는지 확인
            if ! kill -0 "$s_pid" 2>/dev/null; then
                log "  WATCHDOG_DEAD_PROCESS: job=$s_job_id pid=$s_pid — error로 전환"
                db_update "UPDATE pipeline_jobs SET status='error', phase='error',
                           error_detail='process_died',
                           review_feedback=COALESCE(review_feedback,'') || E'\n[Watchdog] Claude Code 프로세스(PID=${s_pid}) 죽음 감지',
                           completed_at=NOW(), updated_at=NOW() WHERE job_id='${s_job_id}' AND status='running';"
                record_runner_event "$s_job_id" "job_terminal" "error" "error" "" "" "" "" "{\"error_detail\":\"process_died\",\"runner_pid\":\"${s_pid}\"}"
                # 채팅 알림 + AI 자동 반응 트리거
                local d_session
                d_session=$(db_exec "SELECT chat_session_id FROM pipeline_jobs WHERE job_id='${s_job_id}';" 2>/dev/null) || true
                d_session="${d_session// /}"
                post_to_chat "$d_session" "💀 [Pipeline Runner] 프로세스 사망 감지 (PID=${s_pid}): $s_job_id — 자동 에러 처리됨"
                _notify_ai "$s_job_id"
                local d_project
                d_project=$(db_exec "SELECT project FROM pipeline_jobs WHERE job_id='${s_job_id}';" 2>/dev/null) || true
                promote_next_queued "${d_project// /}"
            fi
        done <<< "$stale_rows"
    fi
}

# AI 리뷰 응답(JSON, stdin)에서 반려 사유 한 줄을 꺼낸다.
# issues 는 배열 / JSON 인코딩 문자열 / 평문 / null 로 온다. 해석 가능하면 fromjson 으로 풀고
# (사유 안의 따옴표는 그대로 둔다), 비어 있으면 feedback(객체 또는 JSON 문자열).summary 로 대체한다.
# 해석 불가한 입력은 빈 문자열 — 호출부가 실패를 삼키지 않도록 항상 exit 0.
parse_review_issues() {
    jq -r '
        def unwrap: if type == "string" then (. as $s | try fromjson catch $s) else . end;
        def joined: map(select(. != null and . != "") | if type == "string" then . else tojson end) | join("; ");
        (.issues | unwrap) as $iss
        | (.feedback | unwrap) as $fb
        | (if ($iss | type) == "array" then ($iss | joined)
           elif ($iss | type) == "string" then $iss
           elif $iss == null then ""
           else ($iss | tojson) end) as $text
        | if $text != "" then $text
          else (if ($fb | type) == "object" then ($fb.summary // "")
                elif ($fb | type) == "string" then $fb
                else "" end
                | if type == "string" then . else tojson end)
          end
    ' 2>/dev/null || true
}

# C1: 채팅방 메시지 — session_id는 UUID 포맷 검증
post_to_chat() {
    local session_id="$1" content="$2"
    # anomaly 가드: 이미 error로 마킹된 job에 성공 메시지 차단
    if [[ -n "${job_id:-}" && "$content" == *"✅"* && "$content" == *"배포 완료"* ]]; then
        local _cur_status=""
        _cur_status=$(get_job_status "$job_id" 2>/dev/null || echo "")
        if [[ "$_cur_status" == "error" ]]; then
            log "ANOMALY BLOCKED: error 상태 job에 성공 메시지 차단 ($job_id): $content"
            return 0
        fi
    fi
    # UUID 포맷 검증 (C1: SQL 인젝션 방지)
    if [[ ! "$session_id" =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]]; then
        log "  WARN: invalid session_id, skip chat post"
        return 0
    fi
    local safe_content
    safe_content=$(sql_escape "$content")
    # intent 를 명시한다. 2026-09-17 까지 이 INSERT 는 intent 를 비워 뒀고,
    # 화면은 러너 메시지를 본문 문자열('[Pipeline Runner]')로만 알아볼 수
    # 있었다. 그 결과 7일간 525건이 전부 숨김으로 묻혀, 러너가 32분을
    # 일하는 동안 대화창은 완전히 조용했다(세션 9fa305c5 실측).
    #
    # is_hidden 은 그대로 true 로 둔다 — DB 트리거가 intent='pipeline_runner'
    # + model_used 빈값이면 숨김으로 찍는다. 메시지 수·목록 미리보기를
    # 건드리지 않으려는 것이고, 화면 노출은 조회 필터가 따로 허용한다.
    db_update "INSERT INTO chat_messages (id, session_id, role, content, intent, created_at)
               VALUES (gen_random_uuid(), '${session_id}'::uuid, 'assistant',
                       ${safe_content}, 'pipeline_runner', NOW());" || true
}

# C4: 원자적 Job 클레임 — UPDATE ... RETURNING으로 동시 실행 방지
# 프로젝트별 동시실행 Lock: 같은 프로젝트에 running/claimed 작업이 있으면 claim하지 않음
claim_queued_job() (
    # Both engine services on one host share this lock. Keep it until the
    # queued -> claimed UPDATE commits, so the last server slot cannot race.
    if [[ -n "${MAX_CONCURRENT_SERVER:-}" ]]; then
        [[ "$MAX_CONCURRENT_SERVER" =~ ^[1-9][0-9]{0,2}$ && -n "$1" ]] || return 1
        exec 8>"${RUNNER_CAPACITY_LOCK_FILE:-/tmp/pipeline-runner-capacity.lock}"
        flock -x 8 || return 1
        local server_running
        server_running=$(db_exec "SELECT count(*) FROM pipeline_jobs WHERE status IN ('running','claimed') $1 $(runner_pool_host_scope_sql);") || return 1
        server_running="${server_running//[[:space:]]/}"
        [[ "$server_running" =~ ^[0-9]+$ ]] || return 1
        (( server_running < MAX_CONCURRENT_SERVER )) || return 0
    fi
    _claim_queued_job "$1"
)

# GO100 개발 작업은 허용목록 호스트(GO100_DEV_RUNNER_HOSTS, 기본 contabo92)의 러너만 claim 한다.
# 목록 밖 러너는 GO100 중 DEPLOY_ONLY 헤더 작업만 가져간다. 빈 값은 제한 해제가 아니라 기본값이다.
# 호스트 판정은 RUNNER_HOST_NAME 하나로 한다(본문 문자열·REWORK 로 호스트를 정하지 않는다).
go100_dev_runner_hosts() {
    local raw="${GO100_DEV_RUNNER_HOSTS:-contabo92}" item out="" sep=""
    local -a items
    IFS=',' read -r -a items <<< "$raw"
    for item in "${items[@]}"; do
        item="${item#"${item%%[![:space:]]*}"}"
        item="${item%"${item##*[![:space:]]}"}"
        [[ "$item" =~ ^[A-Za-z0-9_.-]+$ ]] || continue
        out+="${sep}${item}"; sep=","
    done
    printf '%s' "${out:-contabo92}"
}

go100_dev_host_allowed() {
    local item
    local -a items
    IFS=',' read -r -a items <<< "$(go100_dev_runner_hosts)"
    for item in "${items[@]}"; do
        [[ "$item" == "${RUNNER_HOST_NAME:-}" ]] && return 0
    done
    return 1
}

# 목록 밖 러너가 건너뛴 사실을 GO100_DEV_SKIP_LOG_SEC(기본 600)초에 1회만 log 로 남기고,
# 허용 호스트가 GO100_DEV_WAIT_MARK_SEC(기본 900)초 넘게 가져가지 않은 queued 작업에
# error_detail 사유만 남긴다(status 는 queued 그대로). 실패해도 claim 에는 영향이 없다.
go100_dev_skip_note() {
    local hosts stamp now last interval mark_sec count
    hosts="$(go100_dev_runner_hosts)"
    interval="${GO100_DEV_SKIP_LOG_SEC:-600}"; [[ "$interval" =~ ^[0-9]{1,6}$ ]] || interval=600
    mark_sec="${GO100_DEV_WAIT_MARK_SEC:-900}"; [[ "$mark_sec" =~ ^[0-9]{1,6}$ ]] || mark_sec=900
    stamp="${LOG_DIR:-/tmp}/.go100_dev_skip_${RUNNER_HOST_NAME//[^A-Za-z0-9_.-]/_}"
    now=$(date +%s)
    last=$(cat "$stamp" 2>/dev/null || echo 0); [[ "$last" =~ ^[0-9]+$ ]] || last=0
    (( now - last >= interval )) || return 0
    printf '%s' "$now" > "$stamp" 2>/dev/null || true
    count=$(db_exec "SELECT count(*) FROM pipeline_jobs p WHERE p.status='queued' AND p.project='GO100' AND NOT (${DEPLOY_ONLY_HEADER_SQL});" 2>/dev/null) || return 0
    count="${count//[[:space:]]/}"
    [[ "$count" =~ ^[1-9][0-9]*$ ]] || return 0
    log "  GO100_DEV_CLAIM_SKIPPED host=${RUNNER_HOST_NAME} allowed=${hosts} queued=${count} reason=go100_dev_runner_host_allowlist — 허용 호스트 러너가 가져갈 때까지 대기" >&2
    db_exec "UPDATE pipeline_jobs p SET error_detail='waiting_for_go100_dev_runner_host:${hosts}'
             WHERE p.status='queued' AND p.project='GO100' AND NOT (${DEPLOY_ONLY_HEADER_SQL})
               AND p.error_detail IS NULL AND p.created_at < NOW() - (${mark_sec} * INTERVAL '1 second');" >/dev/null 2>&1 || true
}

# claim SQL 에 더할 조건. 허용 호스트는 빈 문자열(SQL 바이트 불변).
go100_dev_claim_sql() {
    go100_dev_host_allowed && return 0
    go100_dev_skip_note
    printf ' AND NOT (p.project=%s AND NOT (%s))' "'GO100'" "$DEPLOY_ONLY_HEADER_SQL"
}

_claim_queued_job() {
    local filter="$1"
    local engine_predicate model_return_expr overflow_alias="" overflow_return=""
    if [[ -n "${RUNNER_OVERFLOW_OF:-}" ]]; then
        overflow_alias=" AS p"
        overflow_return=", (SELECT COALESCE(($(runner_overflow_reason_sql)), 'unknown') FROM ($(runner_overflow_primary_sql)) o)"
    fi
    if [[ "$RUNNER_ENGINE_MODE" == "litellm" ]]; then
        engine_predicate="AND COALESCE(NULLIF(p.worker_model, ''), NULLIF(p.model, ''), '') LIKE 'litellm:%'"
        model_return_expr="COALESCE(NULLIF(worker_model, ''), NULLIF(model, ''), 'auto')"
    else
        engine_predicate="AND NOT (COALESCE(NULLIF(p.worker_model, ''), NULLIF(p.model, ''), '') LIKE 'litellm:%' AND p.project IN ('GO100','KIS','SF','NTV2'))"
        model_return_expr="COALESCE(NULLIF(worker_model, ''), NULLIF(model, ''), 'auto')"
    fi
    engine_predicate+=" AND (COALESCE(NULLIF(p.worker_model, ''), NULLIF(p.model, ''), '') !~ '^(antigravity(:|-|$)|gemini-4-argon-|gemini-3\\.8-flash-|claude-(opus|sonnet)-5-5-(high|medium|low)$|gpt-oss-120b-)' OR NOT EXISTS (SELECT 1 FROM llm_api_keys WHERE provider='antigravity' AND (manual_disabled OR NOT is_active)))"
    # Avoid hosts never take AGY jobs or jobs previously switched away from AGY.
    local agy_model="COALESCE(NULLIF(p.worker_model, ''), NULLIF(p.model, ''), '')"
    local agy_regex='^(antigravity(:|-|$)|gemini-4-argon-|gemini-3\.8-flash-|claude-(opus|sonnet)-5-5-(high|medium|low)$|gpt-oss-120b-)'
    local avoid_host=0 fallback_enabled=0 host_item
    local -a avoid_hosts
    IFS=',' read -r -a avoid_hosts <<< "${AGY_AVOID_ONLY_HOSTS-contabo14}"
    for host_item in "${avoid_hosts[@]}"; do
        host_item="${host_item#"${host_item%%[![:space:]]*}"}"
        host_item="${host_item%"${host_item##*[![:space:]]}"}"
        [[ -n "$host_item" && "$host_item" == "$RUNNER_HOST_NAME" ]] && avoid_host=1
    done
    if (( avoid_host )); then
        engine_predicate+=" AND ${agy_model} !~ '${agy_regex}' AND NOT EXISTS (SELECT 1 FROM pipeline_runner_events e WHERE e.job_id=p.job_id AND e.event_type='agy_fallback_model_switch')"
    elif ! timeout 10 python3 "$RUNNER_ANTIGRAVITY_EXEC" --preflight-local >/dev/null 2>&1; then
        if [[ "$RUNNER_ENGINE_MODE" != "litellm" ]] && command -v codex >/dev/null 2>&1; then
            local fallback_seconds="${AGY_FALLBACK_AFTER_SEC:-600}"
            [[ "$fallback_seconds" =~ ^[0-9]{1,6}$ ]] || fallback_seconds=600
            fallback_enabled=1
            engine_predicate+=" AND (${agy_model} !~ '${agy_regex}' OR p.updated_at <= NOW() - (${fallback_seconds} * INTERVAL '1 second'))"
        else
            engine_predicate+=" AND ${agy_model} !~ '${agy_regex}'"
        fi
    fi
    # UTF-8 바이트 hex로 반환해 줄바꿈/RS/pipe를 포함한 원문을 보존한다.
    # AADS-211: depends_on 체크 — 의존 작업이 done이 아니면 스킵
    # RUNNER_ENGINE_MODE=litellm: litellm:* 작업만 claim. general은 원격 litellm 작업을 전용 러너에 넘김.
    # 어느 서버가 집었는지 남긴다. runner_pid 는 숫자라 호스트를 구분하지 못한다.
    local claim_result
    if (( fallback_enabled )); then
        claim_result=$(runner_overflow_db_claim "UPDATE pipeline_jobs${overflow_alias} SET status='claimed', runner_host='${RUNNER_HOST_NAME}', runner_pid=NULL, updated_at=NOW(),
             error_detail = CASE WHEN starts_with(error_detail, 'waiting_for_go100_dev_runner_host:') THEN NULL ELSE error_detail END
             WHERE job_id = (
                SELECT p.job_id FROM pipeline_jobs p
                WHERE p.status='queued' AND p.phase IN ('queued','coding') $filter ${RUNNER_MH_CLAIM_EXTRA:-} $(runner_pool_claim_extra_sql)$(runner_overflow_claim_sql)$(go100_dev_claim_sql)
                  AND NOT EXISTS (
                       SELECT 1 FROM goals g
                       WHERE g.paused_at IS NOT NULL AND g.tenant_id = p.tenant_id
                         AND (g.id = p.goal_id OR g.id IN (
                              SELECT m.goal_id FROM milestones m
                              WHERE m.id = p.milestone_id AND m.tenant_id = p.tenant_id
                         ) OR g.id IN (
                              SELECT l.goal_id FROM goal_task_links l
                              WHERE l.task_type = 'pipeline_job' AND l.task_id = p.job_id
                                AND l.tenant_id = p.tenant_id AND l.link_state = 'active'
                         )))
                  AND (p.depends_on IS NULL OR EXISTS (
                       SELECT 1 FROM pipeline_jobs dep
                       WHERE dep.job_id = p.depends_on AND dep.status = 'done'))
                  AND (SELECT COUNT(*) FROM pipeline_jobs r
                       WHERE r.project = p.project
                         AND r.status IN ('running', 'claimed')
                         AND r.job_id != p.job_id $(runner_pool_host_scope_sql r)) < ${MAX_CONCURRENT_PER_PROJECT:-6}
                  ${engine_predicate}
                ORDER BY CASE WHEN p.instruction ~* '(^|[[:space:]])PRIORITY:[[:space:]]*P0' THEN 1 ELSE 0 END DESC,
                         CASE WHEN p.logs @> '[{\"event\": \"file_conflict_dependency_requeued\"}]'::jsonb THEN 1 ELSE 0 END DESC,
                         COALESCE(p.priority, 0) DESC, p.created_at ASC LIMIT 1
                FOR UPDATE SKIP LOCKED
             )
             RETURNING job_id, project, encode(convert_to(instruction, 'UTF8'), 'hex'), chat_session_id, max_cycles, ${model_return_expr}, COALESCE(size,'M'), COALESCE(parallel_group,'')${overflow_return};") || return $?
        if [[ -n "$claim_result" ]]; then
            local rs=$'\036' prefix rest original_model job_id safe_host safe_job metadata
            prefix="$claim_result"
            for _ in {1..5}; do
                [[ "$prefix" == *"$rs"* ]] || { printf '%s\n' "$claim_result"; return 0; }
                prefix="${prefix#*"$rs"}"
            done
            original_model="${prefix%%"$rs"*}"
            if [[ "$original_model" =~ ^(antigravity(:|-|$)|gemini-4-argon-|gemini-3\.8-flash-|claude-(opus|sonnet)-5-5-(high|medium|low)$|gpt-oss-120b-) ]]; then
                job_id="${claim_result%%"$rs"*}"
                safe_job=$(sql_escape "$job_id"); safe_host=$(sql_escape "$RUNNER_HOST_NAME")
                db_update "UPDATE pipeline_jobs SET worker_model='codex:gpt-6.1-terra' WHERE job_id=${safe_job} AND status='claimed' AND runner_host=${safe_host};" || return $?
                metadata=$(python3 -c 'import json,sys; print(json.dumps(dict(original_model=sys.argv[1], reason="no_agy_host_within_timeout", host=sys.argv[2])))' "$original_model" "$RUNNER_HOST_NAME")
                record_runner_event "$job_id" "agy_fallback_model_switch" "" "" "" "" "" "" "$metadata"
                rest="${prefix#"$original_model"}"
                claim_result="${claim_result%"$prefix"}codex:gpt-6.1-terra${rest}"
            fi
            printf '%s\n' "$claim_result"
        fi
    else
        runner_overflow_db_claim "UPDATE pipeline_jobs${overflow_alias} SET status='claimed', runner_host='${RUNNER_HOST_NAME}', runner_pid=NULL, updated_at=NOW(),
             error_detail = CASE WHEN starts_with(error_detail, 'waiting_for_go100_dev_runner_host:') THEN NULL ELSE error_detail END
             WHERE job_id = (
                SELECT p.job_id FROM pipeline_jobs p
                WHERE p.status='queued' AND p.phase IN ('queued','coding') $filter ${RUNNER_MH_CLAIM_EXTRA:-} $(runner_pool_claim_extra_sql)$(runner_overflow_claim_sql)$(go100_dev_claim_sql)
                  AND NOT EXISTS (
                       SELECT 1 FROM goals g
                       WHERE g.paused_at IS NOT NULL AND g.tenant_id = p.tenant_id
                         AND (g.id = p.goal_id OR g.id IN (
                              SELECT m.goal_id FROM milestones m
                              WHERE m.id = p.milestone_id AND m.tenant_id = p.tenant_id
                         ) OR g.id IN (
                              SELECT l.goal_id FROM goal_task_links l
                              WHERE l.task_type = 'pipeline_job' AND l.task_id = p.job_id
                                AND l.tenant_id = p.tenant_id AND l.link_state = 'active'
                         )))
                  AND (p.depends_on IS NULL OR EXISTS (
                       SELECT 1 FROM pipeline_jobs dep
                       WHERE dep.job_id = p.depends_on AND dep.status = 'done'))
                  AND (SELECT COUNT(*) FROM pipeline_jobs r
                       WHERE r.project = p.project
                         AND r.status IN ('running', 'claimed')
                         AND r.job_id != p.job_id $(runner_pool_host_scope_sql r)) < ${MAX_CONCURRENT_PER_PROJECT:-6}
                  ${engine_predicate}
                ORDER BY CASE WHEN p.instruction ~* '(^|[[:space:]])PRIORITY:[[:space:]]*P0' THEN 1 ELSE 0 END DESC,
                         CASE WHEN p.logs @> '[{\"event\": \"file_conflict_dependency_requeued\"}]'::jsonb THEN 1 ELSE 0 END DESC,
                         COALESCE(p.priority, 0) DESC, p.created_at ASC LIMIT 1
                FOR UPDATE SKIP LOCKED
             )
             RETURNING job_id, project, encode(convert_to(instruction, 'UTF8'), 'hex'), chat_session_id, max_cycles, ${model_return_expr}, COALESCE(size,'M'), COALESCE(parallel_group,'')${overflow_return};"
    fi
}

# 러너 재기동 직후 status=claimed / started_at NULL 로 고착된 작업을 되돌린다
# (runner-14f2dd22, 2026-10-02). claim 은 DB 에서만 일어나고 run_job 서브셸이 죽으면
# 그 행을 아무도 running 으로 올리지 않는다. 살아 있는 서브셸(_bg_jobs)의 job 은 제외하고,
# 같은 호스트의 다른 엔진 러너가 집은 작업을 건드리지 않도록 이 엔진이 claim 하는 집합으로만 한정한다.
reclaim_orphan_claims() {
    local _entry _pid _jid _live="" _engine_pred _rows
    for _pid in "${!_bg_jobs[@]}"; do
        kill -0 "$_pid" 2>/dev/null || continue
        _entry="${_bg_jobs[$_pid]}"
        _jid="${_entry%%|*}"
        [[ "$_jid" =~ ^[A-Za-z0-9_-]+$ ]] && _live+="${_live:+,}'${_jid}'"
    done
    [[ -n "${_current_job_id:-}" && "$_current_job_id" =~ ^[A-Za-z0-9_-]+$ ]] && _live+="${_live:+,}'${_current_job_id}'"
    if [[ "$RUNNER_ENGINE_MODE" == "litellm" ]]; then
        _engine_pred="AND COALESCE(NULLIF(worker_model, ''), NULLIF(model, ''), '') LIKE 'litellm:%'"
    else
        _engine_pred="AND NOT (COALESCE(NULLIF(worker_model, ''), NULLIF(model, ''), '') LIKE 'litellm:%' AND project IN ('GO100','KIS','SF','NTV2'))"
    fi
    _rows=$(db_exec "UPDATE pipeline_jobs SET status='queued', phase='queued', runner_host=NULL, updated_at=NOW()
                     WHERE status='claimed'
                       AND runner_host=$(sql_escape "$RUNNER_HOST_NAME")
                       AND started_at IS NULL
                       AND updated_at < NOW() - INTERVAL '2 minutes'
                       ${_live:+AND job_id NOT IN (${_live})}
                       ${_engine_pred}
                     RETURNING job_id;" 2>/dev/null) || return 0
    while IFS= read -r _jid; do
        _jid="${_jid// /}"
        [[ -n "$_jid" ]] || continue
        log "  ORPHAN_CLAIM_REQUEUE job=${_jid} host=${RUNNER_HOST_NAME} — claimed/started_at NULL 고아를 queued 로 회수"
        record_runner_event "$_jid" "job_requeued" "queued" "queued" "" "" "" "" "{\"error_detail\":\"orphan_claim_requeued\"}"
    done <<< "$_rows"
}

# claim 결과의 instruction_hex를 Bash 내장 printf로 디코딩한다. 외부 도구
# 의존성이 없고, 잘못된 hex는 호출자가 fail-closed 처리한다.
decode_claim_instruction() {
    local hex="$1" escaped="" i byte
    decoded_instruction=""
    [[ "$hex" =~ ^([[:xdigit:]]{2})*$ ]] || return 2
    [[ -n "$hex" ]] || return 1
    for ((i=0; i<${#hex}; i+=2)); do
        byte="${hex:i:2}"
        escaped+="\\x${byte}"
    done
    printf -v decoded_instruction '%b' "$escaped"
    [[ -n "$decoded_instruction" ]] || return 1
}

dispatch_claimed_job() {
    local pending="$1" job_id project instruction_hex session_id max_cycles job_model job_size parallel_group
    local decode_rc
    IFS=$'\x1e' read -r job_id project instruction_hex session_id max_cycles job_model job_size parallel_group <<< "$pending"
    [[ -n "$job_id" && -n "$project" ]] || return 0
    decoded_instruction=""
    decode_claim_instruction "$instruction_hex" || {
        decode_rc=$?
        if (( decode_rc == 1 )); then
            _fail_job "$job_id" "$session_id" "EMPTY_INSTRUCTION" "Claimed job instruction is empty"
        else
            _fail_job "$job_id" "$session_id" "INVALID_INSTRUCTION_HEX" "Claimed job instruction is not valid UTF-8 hex"
        fi
        return 0
    }
    run_job "$job_id" "$project" "$decoded_instruction" "$session_id" "${max_cycles:-3}" "${job_model:-litellm:minimax-m2.7}" "${job_size:-M}" "${parallel_group:-}" &
    _bg_jobs[$!]="${job_id}|${session_id}"
    log "  BG_START: job=$job_id pid=$! (parallel)"
}

# ── 러너 풀: 배포 위임 · 서버 단위 상한 · 한가한 서버 우선 (2026-11-04) ─────────────
# 기획: docs/design/20261104_AADS_러너 풀 이전과 AI 실행 중계 분산 실행 기획.md
# 모두 환경변수로 켤 때만 동작한다. 설정이 없는 러너(116·contabo14·카페24)는 기존과 같다.
#
# RUNNER_DEPLOY_DELEGATE_HOST (예: server-116)
#   이 러너는 코딩·테스트·커밋까지만 하고 배포는 그 호스트의 러너가 한다.
#   - 기본은 승인·반려 작업을 배포 호스트에 맡긴다. RUNNER_DELEGATE_PUSH_ONLY_ENABLE_FILE 이
#     있으면 파일 수정 시각 이후 승인된 자기 작업 중 push 전용 작업만 직접 처리한다.
#   - DEPLOY_ONLY 릴리스 작업을 가져가지 않는다.
#   - 승인 대기/승인 상태인 자기 작업의 커밋을 배포 호스트 저장소(refs/runner-handoff/<job>)로
#     보낸다. 승인 대기 중 작업 폴더는 실행 호스트에만 둔다. 배포 러너가 승인된 작업을
#     클레임하면 deploy_restore_missing_handoff 에서 해당 SHA 의 작업 폴더를 복구한다.
# RUNNER_CAPACITY_SCOPE=host
#   MAX_CONCURRENT_SERVER·MAX_CONCURRENT_PER_PROJECT 를 프로젝트 전체가 아니라 이 서버가
#   돌리는 작업 수로 센다. 없으면 기존처럼 프로젝트 전체 기준이다.
# RUNNER_CLAIM_MAX_PSI (예: 40)
#   이 서버의 CPU PSI some avg60 이 기준을 넘으면 이번 주기에는 새 작업을 받지 않는다.
#   진행 중 작업과 배포·반려 처리에는 영향이 없다.
RUNNER_DEPLOY_DELEGATE_HOST="${RUNNER_DEPLOY_DELEGATE_HOST:-}"
RUNNER_DELEGATE_PUSH_ONLY_ENABLE_FILE="${RUNNER_DELEGATE_PUSH_ONLY_ENABLE_FILE:-/var/lib/aads-runner/delegate-push-only.enabled}"
RUNNER_CAPACITY_SCOPE="${RUNNER_CAPACITY_SCOPE:-}"
RUNNER_CLAIM_MAX_PSI="${RUNNER_CLAIM_MAX_PSI:-}"
RUNNER_HANDOFF_STATE_DIR="${RUNNER_HANDOFF_STATE_DIR:-/var/lib/aads-runner/handoff}"
RUNNER_POOL_BUSY_STATE=""

runner_is_deploy_delegate() { [[ -n "$RUNNER_DEPLOY_DELEGATE_HOST" ]]; }

# 동시 실행 계산을 이 서버로 좁히는 SQL 조각. $1 = 테이블 별칭(없으면 별칭 없이).
runner_pool_host_scope_sql() {
    [[ "$RUNNER_CAPACITY_SCOPE" == "host" ]] || return 0
    local col="runner_host"
    [[ -n "${1:-}" ]] && col="${1}.runner_host"
    printf "AND %s = '%s'" "$col" "${RUNNER_HOST_NAME//\'/\'\'}"
}

# 작업 선택에 더할 조건. 배포 위임 러너는 DEPLOY_ONLY 릴리스 작업을 가져가지 않는다.
runner_pool_claim_extra_sql() {
    runner_is_deploy_delegate || return 0
    printf 'AND NOT (%s)' "$DEPLOY_ONLY_HEADER_SQL"
}

# 보조 호스트의 신규 queued claim만 제한한다. 빈 설정은 SQL 바이트도 바꾸지 않는다.
RUNNER_OVERFLOW_OF="${RUNNER_OVERFLOW_OF:-}"
RUNNER_OVERFLOW_STALE_SEC="${RUNNER_OVERFLOW_STALE_SEC:-$(( ${RUNNER_HEARTBEAT_SEC:-60} * 3 > 600 ? ${RUNNER_HEARTBEAT_SEC:-60} * 3 : 600 ))}"
RUNNER_OVERFLOW_GRACE_SEC="${RUNNER_OVERFLOW_GRACE_SEC:-120}"
RUNNER_OVERFLOW_YIELD_STATE=""

runner_overflow_primary_sql() {
    local host stale="${RUNNER_OVERFLOW_STALE_SEC:-$(( ${RUNNER_HEARTBEAT_SEC:-60} * 3 > 600 ? ${RUNNER_HEARTBEAT_SEC:-60} * 3 : 600 ))}"
    host=$(sql_escape "$RUNNER_OVERFLOW_OF")
    [[ "$stale" =~ ^[0-9]{1,6}$ ]] || stale="$(( ${RUNNER_HEARTBEAT_SEC:-60} * 3 > 600 ? ${RUNNER_HEARTBEAT_SEC:-60} * 3 : 600 ))"
    printf '%s' "SELECT
      (SELECT count(*) FROM pipeline_jobs WHERE status IN ('running','claimed') AND runner_host=$host) AS running,
      COALESCE((SELECT max_concurrent FROM runner_host_policy WHERE host=$host),
               (SELECT max_concurrent FROM pipeline_runner_hosts WHERE host=$host)) AS capacity,
      NOT EXISTS (SELECT 1 FROM pipeline_runner_hosts WHERE host=$host
                  AND last_seen_at >= NOW() - ($stale * INTERVAL '1 second')) AS stale"
}

runner_overflow_condition_sql() {
    local grace="${RUNNER_OVERFLOW_GRACE_SEC:-120}"
    [[ "$grace" =~ ^[0-9]{1,6}$ ]] || grace=120
    case "$1" in
        full) printf '%s' 'o.running >= o.capacity' ;;
        stale) printf '%s' 'o.stale' ;;
        deploy_only) printf '(%s)' "$DEPLOY_ONLY_HEADER_SQL" ;;
        grace)
            # queued.updated_at은 의존성 해제·피드백에서도 바뀐다. 부모 완료 후부터 유예한다.
            printf '%s' "GREATEST(p.created_at, (SELECT COALESCE(dep.completed_at, dep.updated_at)
                FROM pipeline_jobs dep WHERE dep.job_id=p.depends_on AND dep.status='done'))
                < NOW() - ($grace * INTERVAL '1 second')" ;;
    esac
}

runner_overflow_reason_sql() {
    local reason
    printf 'CASE'
    for reason in full stale deploy_only grace; do
        printf " WHEN (%s) THEN '%s'" "$(runner_overflow_condition_sql "$reason")" "$reason"
    done
    printf ' ELSE NULL END'
}

runner_overflow_claim_sql() {
    [[ -n "${RUNNER_OVERFLOW_OF:-}" ]] || return 0
    local reason separator=""
    printf ' AND EXISTS (SELECT 1 FROM (%s) o WHERE (' "$(runner_overflow_primary_sql)"
    for reason in full stale deploy_only grace; do
        printf '%s(%s)' "$separator" "$(runner_overflow_condition_sql "$reason")"
        separator=' OR '
    done
    printf '))'
}

# 수락 사유는 UPDATE와 같은 DB 스냅샷에서 RETURNING한다. 호출자에게는 기존 8열만 반환한다.
runner_overflow_db_claim() {
    [[ -n "${RUNNER_OVERFLOW_OF:-}" ]] || { db_exec "$1"; return $?; }
    local result reason
    result=$(db_exec "$1") || return $?
    [[ -n "$result" ]] || return 0
    reason="${result##*$'\x1e'}"
    result="${result%$'\x1e'*}"
    case "$reason" in
        full|stale|deploy_only|grace)
            log "  CLAIM_OVERFLOW reason=$reason primary=$RUNNER_OVERFLOW_OF" >&2 ;;
    esac
    printf '%s\n' "$result"
}

# 메인 루프에서 호출해 서브셸 밖에 양보 상태를 보존한다. 진단은 입장 판정에 쓰지 않는다.
runner_overflow_log_claim() {
    [[ -n "${RUNNER_OVERFLOW_OF:-}" ]] || return 0
    if [[ -n "${1:-}" ]]; then
        RUNNER_OVERFLOW_YIELD_STATE=""
        return 0
    fi
    local row running capacity reason state filter="${2:-}"
    row=$(db_exec "SELECT running, COALESCE(capacity::text,'?'), CASE
        WHEN running >= capacity THEN 'full' WHEN stale THEN 'stale'
        WHEN EXISTS (SELECT 1 FROM pipeline_jobs p WHERE p.status='queued'
            AND p.phase IN ('queued','coding') $filter ${RUNNER_MH_CLAIM_EXTRA:-}
            $(runner_pool_claim_extra_sql)
            AND (p.depends_on IS NULL OR EXISTS (SELECT 1 FROM pipeline_jobs dep
                WHERE dep.job_id=p.depends_on AND dep.status='done'))
            AND ($(runner_overflow_reason_sql)) IS NULL) THEN 'yield'
        ELSE 'idle' END
        FROM ($(runner_overflow_primary_sql)) o;" 2>/dev/null) || return 0
    IFS=$'\x1e' read -r running capacity reason <<< "$row"
    [[ "$running" =~ ^[0-9]+$ ]] || return 0
    if [[ "$reason" == "yield" ]]; then
        state="$RUNNER_OVERFLOW_OF:$running/$capacity"
        if [[ "$RUNNER_OVERFLOW_YIELD_STATE" != "$state" ]]; then
            log "  CLAIM_YIELD_TO_PRIMARY primary=$RUNNER_OVERFLOW_OF primary_running=$running/$capacity"
            RUNNER_OVERFLOW_YIELD_STATE="$state"
        fi
    else
        RUNNER_OVERFLOW_YIELD_STATE=""
    fi
}

runner_cpu_psi_avg60() {
    awk '/^some/ {for (i = 1; i <= NF; i++) if ($i ~ /^avg60=/) {sub("avg60=", "", $i); print $i}}' \
        "${RUNNER_PSI_FILE:-/proc/pressure/cpu}" 2>/dev/null
}

# 0 = 새 작업을 받아도 된다, 1 = 바쁘니 이번 주기는 양보한다. 상태가 바뀔 때만 로그를 남긴다.
runner_claim_psi_ok() {
    [[ "$RUNNER_CLAIM_MAX_PSI" =~ ^[0-9]+$ ]] || return 0
    local v
    v=$(runner_cpu_psi_avg60)
    [[ "$v" =~ ^[0-9]+([.][0-9]+)?$ ]] || return 0
    if awk -v v="$v" -v m="$RUNNER_CLAIM_MAX_PSI" 'BEGIN { exit !(v > m) }'; then
        if [[ "$RUNNER_POOL_BUSY_STATE" != "busy" ]]; then
            log "  CLAIM_DEFERRED_BUSY psi_avg60=${v} > ${RUNNER_CLAIM_MAX_PSI} — 새 작업을 받지 않음(한가한 서버 우선)"
            RUNNER_POOL_BUSY_STATE="busy"
        fi
        return 1
    fi
    if [[ "$RUNNER_POOL_BUSY_STATE" == "busy" ]]; then
        log "  CLAIM_RESUMED psi_avg60=${v} <= ${RUNNER_CLAIM_MAX_PSI}"
    fi
    RUNNER_POOL_BUSY_STATE="ok"
    return 0
}

# 한 작업의 커밋을 배포 호스트의 인계 ref로 보낸다. 0 = 완료.
runner_deploy_handoff_one() {
    local job_id="$1" sha="$2" host="$RUNNER_DEPLOY_DELEGATE_HOST"
    local wt="/tmp/aads-wt-${job_id}" head="" common="" main=""
    [[ "$job_id" =~ ^[A-Za-z0-9_-]+$ && "$sha" =~ ^[0-9a-f]{40}$ && -n "$host" ]] || return 1
    [[ -d "$wt" ]] || { log "  DEPLOY_HANDOFF_SKIP job=$job_id — 작업 폴더 없음 $wt"; return 1; }
    head=$(git -C "$wt" rev-parse HEAD 2>/dev/null) || return 1
    [[ "$head" == "$sha" ]] || { log "  DEPLOY_HANDOFF_SKIP job=$job_id — HEAD(${head:0:12}) != commit_hash(${sha:0:12})"; return 1; }
    common=$(git -C "$wt" rev-parse --git-common-dir 2>/dev/null) || return 1
    [[ "$common" == /* ]] || common="$wt/$common"
    main=$(dirname "$(realpath -m "$common")")
    [[ "$main" =~ ^/[A-Za-z0-9._/-]+$ ]] || return 1
    timeout "${RUNNER_HANDOFF_PUSH_TIMEOUT:-300}" git -C "$wt" push -q "${host}:${main}" \
        "${sha}:refs/runner-handoff/${job_id}" 2>/dev/null || { log "  DEPLOY_HANDOFF_PUSH_FAILED job=$job_id host=$host"; return 1; }
    return 0
}

# 매 주기 호출. 이 서버가 만든 승인 대기·승인 작업 중 아직 넘기지 않은 것을 넘긴다.
runner_deploy_handoff_sweep() {
    runner_is_deploy_delegate || return 0
    mkdir -p "$RUNNER_HANDOFF_STATE_DIR" 2>/dev/null || return 0
    local rows job_id sha session_id mark
    rows=$(db_exec "SELECT job_id, COALESCE(commit_hash,''), COALESCE(chat_session_id::text,'') FROM pipeline_jobs
                    WHERE runner_host=$(sql_escape "$RUNNER_HOST_NAME")
                      AND status IN ('awaiting_approval','approved')
                      AND updated_at > NOW() - INTERVAL '7 days';" 2>/dev/null) || return 0
    while IFS=$'\x1e' read -r job_id sha session_id; do
        [[ -n "$job_id" && -n "$sha" ]] || continue
        mark="$RUNNER_HANDOFF_STATE_DIR/${job_id}.${sha:0:12}"
        [[ -f "${mark}.done" ]] && continue
        if runner_deploy_handoff_one "$job_id" "$sha"; then
            touch "${mark}.done"
            log "  DEPLOY_HANDOFF_OK job=$job_id sha=${sha:0:12} host=$RUNNER_DEPLOY_DELEGATE_HOST"
        elif [[ ! -f "${mark}.failed" ]]; then
            touch "${mark}.failed"
            [[ -n "$session_id" ]] && post_to_chat "$session_id" "⚠️ [Pipeline Runner] 배포 서버 인계 실패: $job_id — 승인해도 배포 단계에서 막힐 수 있습니다. 러너 로그 DEPLOY_HANDOFF_* 를 확인하세요."
        fi
    done <<< "$rows"
}

# ── 운영 폴더 동기화 함수 (2026-11-04) ─────────────────────────────────────────
# RUNNER_LIVE_SYNC_PROJECTS(쉼표 구분)에 든 프로젝트만 운영 폴더를 승인 SHA 까지 ff-only 로 옮긴다.
# 반환: 0 = 운영 HEAD 가 승인 SHA 를 포함(원래 포함이거나 동기화 성공)
#       1 = 동기화 실패(재기동 금지) — 사유는 RUNNER_LIVE_SYNC_REASON
#       2 = 대상 아님(운영 폴더를 건드리지 않음, 경고만) — 정본화 전 GO100 등
RUNNER_LIVE_SYNC_PROJECTS="${RUNNER_LIVE_SYNC_PROJECTS:-}"
RUNNER_LIVE_SYNC_REASON=""
runner_live_sync_enabled() {
    case ",${RUNNER_LIVE_SYNC_PROJECTS}," in
        *",$1,"*) return 0 ;;
    esac
    return 1
}
runner_sync_live_workdir() {
    local project="$1" wd="$2" sha="$3" files="${4:-}" overlap=""
    RUNNER_LIVE_SYNC_REASON=""
    [[ "$project" == "AADS" ]] && return 0
    if [[ -z "$wd" ]] || ! git -C "$wd" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        RUNNER_LIVE_SYNC_REASON="workdir_missing"
        return 2
    fi
    [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || { RUNNER_LIVE_SYNC_REASON="sha_invalid"; return 1; }
    if git -C "$wd" merge-base --is-ancestor "$sha" HEAD 2>/dev/null; then
        return 0
    fi
    if ! runner_live_sync_enabled "$project"; then
        RUNNER_LIVE_SYNC_REASON="not_enabled"
        return 2
    fi
    if ! git -C "$wd" cat-file -e "${sha}^{commit}" 2>/dev/null; then
        timeout "${RUNNER_LIVE_SYNC_FETCH_TIMEOUT:-120}" git -C "$wd" fetch -q origin 2>/dev/null \
            || { RUNNER_LIVE_SYNC_REASON="fetch_failed"; return 1; }
    fi
    if [[ -n "$files" ]]; then
        overlap=$(comm -12 \
            <(git -C "$wd" status --porcelain 2>/dev/null | cut -c4- | sed 's#^.* -> ##' | sort -u) \
            <(printf '%s\n' "$files" | sed '/^$/d' | sort -u) 2>/dev/null)
        if [[ -n "$overlap" ]]; then
            RUNNER_LIVE_SYNC_REASON="dirty_overlap:$(printf '%s' "$overlap" | head -3 | tr '\n' ',')"
            return 1
        fi
    fi
    if ! git -C "$wd" merge --ff-only "$sha" >/dev/null 2>&1; then
        git -C "$wd" merge --abort >/dev/null 2>&1 || true
        RUNNER_LIVE_SYNC_REASON="ff_only_failed"
        return 1
    fi
    if ! git -C "$wd" merge-base --is-ancestor "$sha" HEAD 2>/dev/null; then
        RUNNER_LIVE_SYNC_REASON="head_mismatch"
        return 1
    fi
    return 0
}

claim_approved_job() {
    local filter="$1" alias="" enabled_at
    local eligible="(status='approved' OR (status='queued'
                    AND phase='deploy_handoff_wait'
                    AND logs @> '[{\"event\":\"deploy_handoff_wait\"}]'::jsonb
                    AND updated_at < NOW() - INTERVAL '30 seconds'))"
    if [[ -n "${RUNNER_DEPLOY_DELEGATE_HOST:-}" ]]; then
        [[ -f "${RUNNER_DELEGATE_PUSH_ONLY_ENABLE_FILE:-}" ]] || return 0
        enabled_at=$(date -r "$RUNNER_DELEGATE_PUSH_ONLY_ENABLE_FILE" +%s.%N) || return 1
        [[ "$enabled_at" =~ ^[0-9]+\.[0-9]{9}$ ]] || return 1
        # updated_at 은 승인 뒤에도 바뀐다. 승인 시각이 없는 행은 인계 대상으로 남긴다.
        alias=" p"
        eligible="p.status='approved' AND p.project <> 'KIS'
                    AND p.runner_host=$(sql_escape "$RUNNER_HOST_NAME")
                    AND EXTRACT(EPOCH FROM p.approved_at) > $enabled_at
                    AND ($PUSH_ONLY_HEADER_SQL) AND NOT ($DEPLOY_ONLY_HEADER_SQL)
                    AND p.instruction !~* '(^|\\n)[[:blank:]]*(DEPLOY|BUILD|RESTART)(_ONLY|_REQUIRED)?[[:blank:]]*:[[:blank:]]*(true|yes|on|1)\\y'
                    AND regexp_replace(p.instruction, '(?n)^[[:blank:]]*GO100_RELEASE_TRADING_UNITS: none[[:blank:]]*\\r?$', '', 'g') !~* '(^|\\n)[[:blank:]]*(GO100_RELEASE_SCOPE|GO100_RELEASE_TRADING_UNITS)[[:blank:]]*:'
                    AND p.instruction !~* '(?n)^[[:blank:]]*PUSH_ONLY[[:blank:]]*:(?![[:blank:]]*true$PUSH_ONLY_VALUE_END_SQL)'
                    AND p.instruction !~* '(?n)^[[:blank:]]*(DEPLOY|RELEASE)_POLICY[[:blank:]]*:(?![[:blank:]]*push_only$PUSH_ONLY_VALUE_END_SQL)'"
    fi
    db_exec "UPDATE pipeline_jobs SET status='deploying', phase='deploying', updated_at=NOW()
             WHERE job_id = (
                SELECT job_id FROM pipeline_jobs${alias}
                WHERE $eligible $filter
                ORDER BY updated_at ASC LIMIT 1
                FOR UPDATE SKIP LOCKED
             )
             RETURNING job_id, project, chat_session_id;"
}

claim_rejected_job() {
    local filter="$1"
    db_exec "UPDATE pipeline_jobs SET status='rolling_back', phase='rolling_back', updated_at=NOW()
             WHERE job_id = (
                SELECT job_id FROM pipeline_jobs
                WHERE status='rejected' $filter
                ORDER BY updated_at ASC LIMIT 1
                FOR UPDATE SKIP LOCKED
             )
             RETURNING job_id, project, chat_session_id;"
}

# ── review_hold dirty 산출물 복구 (AADS-REVIEWHOLD-DIRTY-STRAND-P0) ──
#
# 검수 전 커밋(commit_job_worktree_for_approval)이 도입되기 전 버전의 러너가
# 남긴 review_hold 잡은 워크트리가 dirty 하고 commit_hash 가 NULL 이다.
# 스위퍼는 그 워크트리를 커밋하지 못한다 — 스위퍼가 커밋을 만들면 pre-commit
# 훅(API 키 탐지·ruff·단위테스트)을 거치지 않은 리비전이 승인 큐로 올라간다.
# 그래서 역할을 나눈다:
#   스위퍼: 재검수 APPROVE + "워크트리 변경 == 검수받은 git_diff" 확정 →
#           error_detail='review_hold_recovery_pending' 표시만 남긴다.
#   러너(여기): 그 표시를 보고 **기존 커밋 경로로만** 재진입한다.
# 두 프로세스는 DB 플래그로만 만난다 — 어느 쪽도 상대 스크립트를 부르지 않는다.
#
# phase 는 'review_hold' 그대로 둔다. 대시보드 보드 상태(_TASK_BOARD_STATUS_SQL)가
# phase='review_hold' 로 이 칸을 판정하므로, 여기서 phase 를 바꾸면 복구 대기 중인
# 잡이 보드에서 'error' 로 보인다.
claim_review_hold_recovery_job() {
    local filter="$1"
    db_exec "UPDATE pipeline_jobs SET error_detail='review_hold_recovery_committing', updated_at=NOW()
             WHERE job_id = (
                SELECT job_id FROM pipeline_jobs
                WHERE status='review_hold'
                  AND error_detail='review_hold_recovery_pending'
                  AND commit_hash IS NULL $filter
                ORDER BY updated_at ASC LIMIT 1
                FOR UPDATE SKIP LOCKED
             )
             RETURNING job_id, project, chat_session_id;"
}

recover_review_hold_job() {
    local job_id="$1" project="$2" session_id="$3"
    local worktree_dir="/tmp/aads-wt-${job_id}"
    local instruction main_workdir base_sha commit_sha raw_commit_sha now_status

    instruction=$(get_job_instruction "$job_id")
    if ! main_workdir=$(resolve_project_workdir "$project" "$instruction"); then
        fail_invalid_aads_target "$job_id" "$session_id"
        return 1
    fi

    # 산출물이 사라졌으면 복구할 것이 없다 — 구조적 terminal.
    if [[ ! -d "$worktree_dir" ]] || [[ "$(git -C "$worktree_dir" rev-parse --is-inside-work-tree 2>/dev/null || true)" != "true" ]]; then
        log "  REVIEW_HOLD_RECOVERY_NO_ARTIFACT job=$job_id worktree=$worktree_dir"
        db_update "UPDATE pipeline_jobs SET status='error', phase='review_hold_no_artifact',
                   error_detail='review_hold_no_artifact',
                   review_feedback=COALESCE(review_feedback,'') || E'\n[Runner] review_hold 복구 불가 — 워크트리 소실: ${worktree_dir}',
                   completed_at=NOW(), updated_at=NOW()
                   WHERE job_id='${job_id}' AND status='review_hold';"
        record_runner_event "$job_id" "job_terminal" "error" "review_hold_no_artifact" "" "" "" "" "{\"error_detail\":\"review_hold_no_artifact\"}"
        _notify_ai "$job_id"
        return 1
    fi

    base_sha=$(resolve_job_base_sha "$worktree_dir")
    log "▶ REVIEW_HOLD_RECOVERY job=$job_id project=$project worktree=$worktree_dir base=${base_sha:0:12}"

    # 기존 승인 커밋 경로 그대로 — pre-commit 훅을 거치고 --no-verify 를 쓰지 않는다.
    stage_allowed_ignored_files "$job_id" "$worktree_dir" "$instruction" -f
    raw_commit_sha=$(commit_job_worktree_for_approval "$job_id" "$session_id" "$worktree_dir" "$main_workdir" "$instruction" "$base_sha") || return 1
    commit_sha=$(printf '%s' "$raw_commit_sha" | tr -d '\r' | grep -oE '[0-9a-f]{40}' | tail -n1) || commit_sha=""
    if [[ -z "$commit_sha" || "$(git -C "$worktree_dir" rev-parse HEAD 2>/dev/null || true)" != "$commit_sha" ]]; then
        _fail_job "$job_id" "$session_id" "review_hold_recovery_sha_mismatch" "review_hold 복구 커밋 SHA 와 runner worktree HEAD 불일치"
        return 1
    fi

    db_update "UPDATE pipeline_jobs SET status='awaiting_approval', phase='awaiting_approval',
               commit_hash='${commit_sha}',
               error_detail=NULL, runner_pid=NULL,
               approval_requested_at=NOW(),
               review_feedback=COALESCE(review_feedback,'') || E'\n[Runner] review_hold 산출물 복구 커밋 완료 — ${commit_sha}',
               updated_at=NOW()
               WHERE job_id='${job_id}' AND status='review_hold';"
    now_status=$(db_exec "SELECT status FROM pipeline_jobs WHERE job_id='${job_id}';" 2>/dev/null || true)
    now_status="${now_status// /}"
    if [[ "$now_status" != "awaiting_approval" ]]; then
        _fail_job "$job_id" "$session_id" "review_hold_recovery_persist_failed" "복구 커밋 ${commit_sha} 은 만들었으나 승인 상태 저장 실패 — 워크트리 보존"
        return 1
    fi

    log "  REVIEW_HOLD_RECOVERED job=$job_id sha=$commit_sha — 승인 대기로 이동"
    record_runner_event "$job_id" "approval_requested" "awaiting_approval" "awaiting_approval" "" "" "" "" "{\"commit_hash\":\"${commit_sha}\",\"source\":\"review_hold_recovery\"}"
    runner_handover_record "$job_id" "awaiting_approval"
    post_to_chat "$session_id" "🔁 [Pipeline Runner] review_hold 산출물 복구 완료: $job_id — 재검수를 통과한 diff 그대로 커밋(${commit_sha:0:8})하고 승인 대기로 옮겼습니다. 푸시·배포는 기존 승인 경로에서 진행됩니다."
    _notify_ai "$job_id"
    return 0
}

# ── 종료 상태 부활 방지 (AADS-RUNNER-TERMINATE-CLAIMED-RESURRECT-20261012) ──
# claim(status='claimed') 뒤 워크트리 준비에 40초~2분이 걸린다. 이 구간에 terminate_task 가
# status='error' 를 쓰면, 상태 조건 없는 START UPDATE 가 그것을 'running' 으로 덮어 작업이
# 되살아났다(runner-90cd9729, runner-3cac1d43). 시작 전이는 claimed/queued 에서만 허용한다.
# 외부가 정한 종료 상태는 러너가 이기지 않는다 — 후처리(POST_PROCESS_ABORTED_TERMINAL)와
# AI 리뷰 진입(AND status='running')이 이미 같은 원칙이고 START 만 빠져 있었다.
_abort_job_terminal_before_work() {
    local job_id="$1" project="$2" parallel_group="$3" tag="$4" event="$5" cur_status="$6"
    log "  ${tag} job=$job_id status=${cur_status:-unknown}"
    record_runner_event "$job_id" "$event" "${cur_status:-unknown}" "start" "" "" "" "" "{\"observed_status\":\"${cur_status:-unknown}\",\"runner_host\":\"${RUNNER_HOSTNAME:-}\"}" || true
    _release_work_lock "$project" "$job_id" "$parallel_group"
    # 종료 상태(error 등)면 기존 즉시 회수 경로가 워크트리를 정리한다. 비종료 상태는 내부에서 보존된다.
    _reclaim_finished_worktree "$job_id" || true
    _current_job_id=""
    _current_session_id=""
    [[ "$(cat /tmp/.pipeline_current_job 2>/dev/null)" == "$job_id" ]] && rm -f /tmp/.pipeline_current_job
    return 0
}

# 워크트리 준비 직전 확인. claimed 가 아니면(terminate/cancel 이 이미 상태를 바꿨다) 워크트리를 만들지 않는다.
# 상태를 읽지 못한 경우(빈 값)는 판단 불가이므로 통과시키고, 아래 START 가드가 최종 판정한다.
guard_claimed_before_worktree() {
    local job_id="$1" project="$2" parallel_group="${3:-}" cur_status
    cur_status=$(get_job_status "$job_id")
    if [[ -n "$cur_status" && "$cur_status" != "claimed" ]]; then
        _abort_job_terminal_before_work "$job_id" "$project" "$parallel_group" "CLAIM_LOST_BEFORE_WORKTREE" "claim_lost_before_worktree" "$cur_status"
        return 1
    fi
    return 0
}

# START 전이. 'claimed'/'queued' 에서만 running 으로 바꾸고, 결과가 running 이 아니면 CLI 를 띄우지 않는다.
mark_job_started_or_abort() {
    local job_id="$1" project="$2" parallel_group="${3:-}" cur_status
    db_update "UPDATE pipeline_jobs SET status='running', phase='claude_code_work',
               runner_pid=${BASHPID}, started_at=NOW(), updated_at=NOW()
               WHERE job_id='${job_id}' AND status IN ('claimed','queued');"
    cur_status=$(get_job_status "$job_id")
    if [[ "$cur_status" != "running" ]]; then
        _abort_job_terminal_before_work "$job_id" "$project" "$parallel_group" "START_ABORTED_TERMINAL" "start_aborted_terminal" "$cur_status"
        return 1
    fi
    return 0
}

# ── 재작업 실제 실행 차감 (AADS-GOAL-RETRY-EXECUTION-ACCOUNTING-IMPLEMENT-20261014) ──
# started_at 은 관찰값일 뿐이다(AGENTS.md 규칙 5: 실제 모델 호출 직전에만 증가). 대기·claim·릴레이 슬롯·
# 의존성 대기·승인만·제출 거절·시작 전 취소는 여기까지 오지 않으므로 차감되지 않는다.
# RETRY_OF_LINK 재작업만 DB 차감 함수를 부른다. 기본 장부의 2행 UNIQUE 상한은 유지하고,
# 초과 실행은 CEO 승인 예외 장부에서만 1회 허용한다. 장부 확인/이벤트 저장 실패는 fail closed.
# 한 job 안의 여러 모델 시도·폴백은 같은 job_id 라 다시 차감되지 않는다.
retry_execution_charge_or_abort() {
    local job_id="$1" session_id="$2" project="$3" parallel_group="${4:-}" instruction="$5" model="${6:-}"
    printf '%s\n' "$instruction" | grep -qE '^RETRY_OF_LINK: [^[:space:]]+[[:space:]]*$' || return 0
    local row="" outcome="" used="" lineage=""
    row=$(db_exec "SELECT r->>'outcome', COALESCE(r->>'used',''), COALESCE(r->>'lineage','')
                   FROM (SELECT charge_goal_retry_execution_with_exception('${job_id}', 2) AS r) t;" 2>/dev/null | head -n1) || row=""
    IFS=$'\x1e' read -r outcome used lineage <<< "$row"
    case "$outcome" in
        charged)
            log "  RETRY_EXECUTION_CHARGED job=$job_id lineage=${lineage}"
            record_runner_event "$job_id" "retry_execution_charged" "running" "claude_code_work" "$model" "" "" "" "{\"lineage\":\"${lineage}\"}" || true
            return 0 ;;
        exception_charged)
            # 소비와 approval_ref 이벤트는 DB 함수가 같은 트랜잭션으로 기록했다.
            log "  RETRY_CAP_EXCEPTION_CONSUMED job=$job_id lineage=${lineage}"
            return 0 ;;
        already_charged|not_retry) return 0 ;;
    esac
    local reason="${outcome:-ledger_unavailable}"
    log "  RETRY_EXECUTION_BLOCKED job=$job_id outcome=$reason used=${used:-?} lineage=${lineage:-?}"
    db_update "UPDATE pipeline_jobs SET status='error', phase='retry_execution_blocked',
               error_detail='retry_execution_${reason}',
               result_output='재작업 실제 실행 한도(계보당 2회) 또는 장부 확인 실패로 모델을 시작하지 않았다: ${reason}',
               completed_at=NOW(), updated_at=NOW() WHERE job_id='${job_id}' AND status='running';" 2>/dev/null || true
    post_to_chat "$session_id" "🛑 [재작업 한도] 모델을 시작하지 않았습니다 (${reason}, 계보 사용 ${used:-?}/2) — job=$job_id"
    _abort_job_terminal_before_work "$job_id" "$project" "$parallel_group" "RETRY_EXECUTION_BLOCKED" "retry_execution_blocked" "error"
    return 1
}

# ── 목업 게이트 스크립트 자체가 실패했을 때(rc 가 0/10/20 이 아님: 예외·timeout 124·python 부재 127) ──
# 적용 대상 판정은 서버 규칙(mockup_gate_rules.classify)만 쓴다 — 지시서 문구 grep 으로 판정하지 않는다.
#   $1=rc $2=게이트 스크립트 경로 $3=job_id, 지시서는 stdin.
#   return 0 = 계속 진행, 1 = 워커를 시작하지 않는다.
# 모드: off → 진행. classify 가 "적용 안 됨" → 진행. 적용 또는 판정 불가 → enforce 면 차단(fail-closed),
#       shadow 면 진행하되 MOCKUP_GATE_SHADOW 위반 로그를 남긴다. 모드 값이 깨져 있으면 enforce 로 본다(규칙과 동일).
# 실행 중인 다른 작업은 건드리지 않는다.
_mockup_gate_on_script_error() {
    local rc="$1" gate_script="$2" job_id="$3" instruction mode cls_rc=0 applicable
    instruction=$(cat)
    mode=$(printf '%s' "${MOCKUP_GATE_MODE:-shadow}" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')
    case "$mode" in off|shadow|enforce) ;; *) mode="enforce" ;; esac
    if [ "$mode" = "off" ]; then
        log "  MOCKUP_GATE job=$job_id script_error rc=$rc mode=off (continuing)"
        return 0
    fi
    printf '%s' "$instruction" | timeout 10 python3 "$gate_script" --classify-only --instruction-file - >/dev/null 2>&1 || cls_rc=$?
    case "$cls_rc" in
        0)  log "  MOCKUP_GATE job=$job_id script_error rc=$rc classify=not_applicable (continuing)"
            return 0 ;;
        11) applicable="applicable" ;;
        *)  applicable="unknown(classify_rc=$cls_rc)" ;;
    esac
    if [ "$mode" = "enforce" ]; then
        log "  MOCKUP_GATE job=$job_id script_error rc=$rc classify=$applicable mode=enforce (fail-closed)"
        return 1
    fi
    log "  MOCKUP_GATE_SHADOW job=$job_id violation=gate_script_error rc=$rc classify=$applicable mode=shadow (continuing)"
    return 0
}

# ── 작업 실행 ─────────────────────────────────────────────────────────
# ACCT 저장소가 이 러너에 설정되어 있는지 검사한다. ACCT 가 아니면 항상 통과.
acct_repo_ready() {
    local project="$1" workdir="${2:-}"
    [[ "$project" == "ACCT" ]] || return 0
    [[ -n "$workdir" ]] || return 1
    git -C "$workdir" rev-parse --git-dir >/dev/null 2>&1 || return 1
}

# ACCT 작업이 aads-server 저장소(AADS_ACCT_REPO_DIR 의 origin)에서 도는지 판별한다. 정규식은 테스트용으로만 덮어쓴다.
acct_repo_is_aads_server() {
    local project="$1" workdir="${2:-}" origin_url=""
    [[ "$project" == "ACCT" && -n "$workdir" ]] || return 1
    origin_url=$(git -C "$workdir" config --get remote.origin.url 2>/dev/null) || return 1
    origin_url="${origin_url,,}"
    [[ "$origin_url" =~ ${AADS_SERVER_ORIGIN_RE:-[:/]moongoby-go100/aads-server(\.git)?/?$} ]]
}


# Standalone for remote runners, which may not have the API Python package.
# Keep the support ladder identical to session_effort.resolve_for_provider.
runner_effort_payload() {
    python3 - "$@" <<'PYCODE'
import json, sys
requested, model, provider, previous = sys.argv[1:]
ladder = ('low', 'medium', 'high', 'xhigh', 'max')
m = model.removeprefix('codex:').removeprefix('litellm:').lower()
supported = ()
if provider == 'codex_cli':
    supported = ladder[:-1]
elif provider == 'claude_cli':
    if any(k in m for k in ('fable-5','mythos-5','opus-5','sonnet-5','opus-4-8','opus-4-7')):
        supported = ladder
    elif any(k in m for k in ('opus-4-6','sonnet-4-6')):
        supported = ('low','medium','high','max')
    elif 'opus-4-5' in m:
        supported = ladder[:3]
elif provider == 'litellm' and m == 'gpt-6-sol':
    # ReAct always uses tools: same rule as resolve_for_provider(has_tools=True).
    supported = ladder
value = None
if requested in ladder and supported:
    value = min(supported, key=lambda x: (abs(ladder.index(x)-ladder.index(requested)), ladder.index(x)))
    if provider == 'litellm':
        value = 'none'
print(json.dumps(dict(model=model, provider=provider,
    value=(value if value is not None else '미지원(모델 기본값)') if requested else '모델 기본값', sent=value,
    fallback_from=previous if previous and previous != model else None), ensure_ascii=False))
PYCODE
}

# 컨테이너 경로(container:<이름>)는 이미지에 구워진 /app/scripts/litellm_runner.py 를 docker exec 로 검사한다.
# fail-closed: 컨테이너 없음·docker 오류(125 등)·grep 미발견은 모두 미지원으로 취급해 인자를 넘기지 않는다.
runner_script_supports_effort() {
    local script="$1"
    if [[ "$script" == container:* ]]; then
        docker exec "${script#container:}" grep -q -- '--reasoning-effort' /app/scripts/litellm_runner.py >/dev/null 2>&1
    else
        grep -q -- '--reasoning-effort' "$script"
    fi
}

runner_prepare_effort() {
    local job_id="$1" model="$2" provider="$3" previous="$4" script="${5:-}" requested="" payload="" sent="" safe_job safe_payload
    runner_effort_args=()
    safe_job=$(sql_escape "$job_id")
    requested=$(_psql_cmd -At -c "SELECT COALESCE(to_jsonb(p)->>'reasoning_effort_requested', (SELECT e->>'value' FROM jsonb_array_elements(COALESCE(p.logs,'[]'::jsonb)) WITH ORDINALITY AS t(e,n) WHERE e->>'event'='effort_requested' ORDER BY n DESC LIMIT 1), '') FROM pipeline_jobs p WHERE job_id=$safe_job;" 2>/dev/null) || requested="__lookup_failed__"
    if [[ "$requested" != "__lookup_failed__" ]]; then
        payload=$(runner_effort_payload "$requested" "$model" "$provider" "$previous") || payload=""
        sent=$(python3 -c 'import json,sys;print(json.loads(sys.argv[1])["sent"] or "")' "$payload" 2>/dev/null) || payload=""
    fi
    if [[ "$requested" == "__lookup_failed__" || -z "$payload" ]]; then
        log "WARNING: effort lookup failed job=$job_id; using model default"
        payload=$(python3 -c 'import json,sys; print(json.dumps(dict(model=sys.argv[1], provider=sys.argv[2], value="모델 기본값", sent=None, note="effort lookup failed", fallback_from=sys.argv[3] if sys.argv[3] and sys.argv[3] != sys.argv[1] else None), ensure_ascii=False))' "$model" "$provider" "$previous") || return 0
        sent=""
    elif [[ "$provider" == litellm && -n "$sent" && -n "$script" ]] && ! runner_script_supports_effort "$script"; then
        payload=$(python3 -c 'import json,sys; p=json.loads(sys.argv[1]); p.update(sent=None, note="runner script unsupported"); print(json.dumps(p, ensure_ascii=False))' "$payload") || return 0
        sent=""
    fi
    if [[ -n "$sent" ]]; then
        case "$provider" in
            claude_cli) runner_effort_args=(--effort "$sent") ;;
            codex_cli) runner_effort_args=(-c "model_reasoning_effort=\"$sent\"") ;;
            litellm) runner_effort_args=(--reasoning-effort "$sent") ;;
        esac
    fi
    safe_payload=$(sql_escape "$payload")
    # Dynamic SQL is needed so pre-migration schemas can still run jobs.
    db_update "DO \$effort\$ BEGIN
        IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name='pipeline_jobs' AND column_name='reasoning_effort_applied') THEN
            EXECUTE 'UPDATE pipeline_jobs SET reasoning_effort_applied=\$1 WHERE job_id=\$2' USING $safe_payload::jsonb, $safe_job;
        END IF;
        UPDATE pipeline_jobs SET logs=COALESCE((SELECT jsonb_agg(e) FROM jsonb_array_elements(COALESCE(logs,'[]'::jsonb)) e WHERE e->>'event' IS DISTINCT FROM 'effort_applied'),'[]'::jsonb) || jsonb_build_array(jsonb_build_object('event','effort_applied','ts',NOW(),'applied',$safe_payload::jsonb)) WHERE job_id=$safe_job;
    END \$effort\$;" || log "WARNING: effort applied record failed job=$job_id"
    log "effort_applied job=$job_id $payload"
}

run_job() {
    SELF_VERIFY_PREFIX="" SELF_VERIFY_NOTICE="" SELF_VERIFY_RAN=0 SELF_VERIFY_BAD=0 SELF_VERIFY_UNSAFE=0
    SELF_VERIFY_CMD_RAN=0 SELF_VERIFY_RELATED_RAN=0 SELF_VERIFY_OMITTED=0 SELF_VERIFY_SCOPE_NOTE="" SELF_VERIFY_SKIP_REASON="실행 환경 사유"
    local effort_previous_model=""
    local job_id="$1" project="$2" instruction="$3" session_id="$4" max_cycles="$5" job_model="${6:-auto}" job_size="${7:-M}" parallel_group="${8:-}"

    # 작업 시작마다 산출물 폴더 보장 (AADS-RUNNER-ARTIFACT-DIR-PER-JOB-20261116)
    if ! ensure_artifact_dir; then
        log "  ARTIFACT_DIR_MKDIR_FAIL job=$job_id dir=$ARTIFACT_DIR"
        _fail_job "$job_id" "$session_id" "artifact_dir_unavailable" "산출물 디렉터리 생성 실패: $ARTIFACT_DIR"
        return 1
    fi

    local output_file="$ARTIFACT_DIR/${job_id}.out" err_file="$ARTIFACT_DIR/${job_id}.err"
    local workdir
    if ! workdir=$(resolve_project_workdir "$project" "$instruction"); then
        fail_invalid_aads_target "$job_id" "$session_id"
        return 1
    fi
    local main_workdir="$workdir"
    local target_repo="default"
    if is_aads_dashboard_instruction "$project" "$instruction"; then
        target_repo="aads-dashboard"
    fi

    # 전역 변수 설정 — cleanup()에서 러너 종료 시 현재 작업을 에러로 마킹하기 위함
    _current_job_id="$job_id"
    _current_session_id="$session_id"
    # 서브셸 전파용 파일 기록 — 부모 셸 또는 재시작된 러너가 읽어 잔여 작업 정리
    echo "$job_id" > /tmp/.pipeline_current_job

    # M4: 프로젝트 화이트리스트 검증
    if [[ ! " $VALID_PROJECTS " =~ " $project " ]]; then
        _fail_job "$job_id" "$session_id" "invalid_project" "허용되지 않은 프로젝트: $project"
        return 1
    fi

    # ACCT 저장소 미설정: 잠금·모델 시작 전에 종결한다.
    if ! acct_repo_ready "$project" "$workdir"; then
        _fail_job "$job_id" "$session_id" "acct_repo_not_configured" \
            "ACCT 저장소가 이 러너에 설정되지 않았습니다 — AADS_ACCT_REPO_DIR" "acct_repo_not_configured"
        return 1
    fi

    # ── Redis 잠금 (1단계: 작업 잠금) ──
    local lock_result
    local work_lock_scope_param=""
    [[ -n "$parallel_group" ]] && work_lock_scope_param="&scope=${parallel_group}"
    # 상한 단일 출처: Redis 작업잠금 상한을 API env 기본값(6)에 맡기지 않고 러너의
    # MAX_CONCURRENT_PER_PROJECT 를 그대로 넘긴다 (API 가 min(max,50) 으로 클램프).
    local work_lock_max_param=""
    [[ "${MAX_CONCURRENT_PER_PROJECT:-}" =~ ^[1-9][0-9]{0,2}$ ]] && work_lock_max_param="&max=${MAX_CONCURRENT_PER_PROJECT}"
    lock_result=$(curl -sf -X POST -H "X-Monitor-Key: internal" "${AADS_API_URL}/api/v1/ops/locks/work/acquire?project=${project}&session_id=${job_id}${work_lock_scope_param}${work_lock_max_param}" 2>/dev/null) || true
    if echo "$lock_result" | grep -q '"acquired":false'; then
        local holder
        holder=$(echo "$lock_result" | python3 -c "import sys,json; print(json.load(sys.stdin).get('holder','unknown'))" 2>/dev/null) || holder="unknown"
        log "  REDIS_LOCK: $project 작업 중 (holder=$holder) — $job_id queued로 되돌림"
        db_update "UPDATE pipeline_jobs SET status='queued', phase='queued', updated_at=NOW() WHERE job_id='${job_id}';"
        return 0
    fi

    # ── 사전 검증 (Pre-validation) ──
    pre_validate "$job_id" "$project" "$session_id" "$instruction" || { _release_work_lock "$project" "$job_id" "$parallel_group"; return 1; }

    # ── 목업 승인 bundle 실행 직전 재검증 (submit 때와 같은 bundle, 같은 규칙) ──
    # 0=통과/해당없음, 10=승인 상태가 맞지 않음, 20=게이트 판정 불가. 10·20 은 워커를 시작하지 않는다.
    # 실행 중인 다른 작업은 건드리지 않는다.
    local _mockup_out _mockup_rc=0 _mockup_script
    _mockup_script="$(dirname "${BASH_SOURCE[0]}")/verify_mockup_approval.py"
    _mockup_out=$(runner_mockup_pre_execution "$job_id" "$instruction" 2>&1) || _mockup_rc=$?
    # 게이트 스크립트 자체의 오류(rc 가 0/10/20 이 아님)는 서버 규칙으로 적용 여부를 다시 판정한다.
    # 지시서 문구가 없다는 이유로 통과시키지 않는다 — enforce 에서 판정 불가는 차단(fail-closed).
    if [ "$_mockup_rc" -ne 0 ] && [ "$_mockup_rc" -ne 10 ] && [ "$_mockup_rc" -ne 20 ]; then
        if printf '%s' "$instruction" | _mockup_gate_on_script_error "$_mockup_rc" "$_mockup_script" "$job_id"; then
            _mockup_rc=0
        fi
    elif [ "$_mockup_rc" -eq 0 ] && printf '%s' "$_mockup_out" | grep -q '"shadow": true'; then
        log "  MOCKUP_GATE_SHADOW job=$job_id ${_mockup_out:0:300}"
    fi
    if [ "$_mockup_rc" -ne 0 ]; then
        log "  MOCKUP_GATE job=$job_id rc=$_mockup_rc ${_mockup_out:0:300}"
        _fail_job "$job_id" "$session_id" "mockup_approval_required" "목업 승인 bundle 검증 실패(rc=$_mockup_rc): ${_mockup_out:0:300}"
        _release_work_lock "$project" "$job_id" "$parallel_group"
        return 1
    fi

    # ── 중복 작업 확인 ──
    check_duplicate "$job_id" "$project" "$instruction" || { _release_work_lock "$project" "$job_id" "$parallel_group"; return 0; }

    local use_worktree=false
    local worktree_dir=""
    local resume_brief=""

    # 로컬 Git 프로젝트는 항상 origin/main 기반 clean worktree에서만 실행한다.
    # main workdir fallback은 세션 간 변경 혼입과 최신 main 이탈을 만들기 때문에 금지한다.
    if is_git_workdir "$workdir"; then
        guard_claimed_before_worktree "$job_id" "$project" "$parallel_group" || return 1
        worktree_dir="/tmp/aads-wt-${job_id}"
        local avail_gb
        avail_gb=$(df --output=avail -BG /tmp 2>/dev/null | tail -1 | tr -d ' G') || avail_gb=999
        if [[ "$avail_gb" -lt 5 ]]; then
            _fail_job "$job_id" "$session_id" "worktree_disk_low" "clean worktree 생성 공간 부족: ${avail_gb}GB < 5GB"
            _release_work_lock "$project" "$job_id" "$parallel_group"
            _cleanup_artifacts "$job_id"
            promote_next_queued "$project"
            _current_job_id=""
            _current_session_id=""
            rm -f /tmp/.pipeline_current_job
            return 1
        fi
        ensure_rework_base_or_fail "$job_id" "$session_id" "$workdir" "$instruction" || {
            _release_work_lock "$project" "$job_id" "$parallel_group"
            promote_next_queued "$project"
            _current_job_id=""
            _current_session_id=""
            rm -f /tmp/.pipeline_current_job
            return 1
        }
        prepare_clean_job_worktree "$job_id" "$project" "$session_id" "$workdir" "$worktree_dir" resume_brief || {
            _release_work_lock "$project" "$job_id" "$parallel_group"
            # 이전 시도가 아직 .out/.err를 쓰고 있을 수 있어 산출물은 보존한다.
            promote_next_queued "$project"
            _current_job_id=""
            _current_session_id=""
            rm -f /tmp/.pipeline_current_job
            return 1
        }
        workdir="$worktree_dir"
        use_worktree=true
    else
        _fail_job "$job_id" "$session_id" "worktree_required" "로컬 프로젝트는 Git clean worktree가 필수입니다: ${workdir:-undefined}"
        _release_work_lock "$project" "$job_id" "$parallel_group"
        _cleanup_artifacts "$job_id"
        promote_next_queued "$project"
        _current_job_id=""
        _current_session_id=""
        rm -f /tmp/.pipeline_current_job
        return 1
    fi

    log "▶ START job=$job_id project=$project target=${target_repo} parallel_group=${parallel_group:-none} workdir=$workdir"
    # FIX(INVALID_GIT_DIFF): Claude 실행 전 HEAD SHA 캡처
    local pre_exec_sha
    pre_exec_sha=$(git -C "$workdir" rev-parse HEAD 2>/dev/null) || pre_exec_sha=""
    # runner_pid must identify the stable per-job subshell, not a short-lived
    # model CLI child. During model fallback the child exits normally before
    # the next attempt starts; publishing that PID lets the watchdog race the
    # fallback loop and misclassify a live job as process_died.
    mark_job_started_or_abort "$job_id" "$project" "$parallel_group" || return 1
    # LR01/LR03: 실행 위치 receipt + 워커 우선순위. 계측 실패는 null 로 남기고 작업은 계속한다.
    local _job_runner_pid="$BASHPID" _queue_wait_s="" _worker_nice=0 _worker_nice_applied=false
    local review_owner_epoch=""
    review_owner_epoch=$(db_exec "SELECT (extract(epoch FROM started_at)*1000000)::bigint
         FROM pipeline_jobs WHERE job_id=$(sql_escape "$job_id") AND status='running'
          AND runner_pid=$_job_runner_pid AND runner_host=$(sql_escape "$RUNNER_HOST_NAME");") || review_owner_epoch=""
    local _worker_nice_cmd=() _job_cpu_ms_total=0 _job_cpu_measured=false _job_started_epoch="${EPOCHSECONDS:-$(date +%s)}"
    _queue_wait_s=$(db_exec "SELECT floor(EXTRACT(EPOCH FROM (started_at - created_at)))::bigint FROM pipeline_jobs WHERE job_id='${job_id}';" 2>/dev/null | head -n1 | tr -d '[:space:]') || _queue_wait_s=""
    _worker_nice=$(runner_worker_nice_value "$instruction")
    (( _worker_nice > 0 )) && _worker_nice_cmd=(nice -n "$_worker_nice")
    runner_heavy_job_env "$instruction" "$job_id" "${project:-}" || true
    record_runner_event "$job_id" "job_started" "running" "claude_code_work" "$job_model" "" "$job_size" "" "{\"runner_host\":\"${RUNNER_HOSTNAME}\",\"parallel_group\":\"${parallel_group:-}\",$(runner_job_receipt_fields "$_job_runner_pid" "$pre_exec_sha" "$_worker_nice" "$_queue_wait_s")}"
    post_to_chat "$session_id" "🔧 [Pipeline Runner] 작업 시작: ${instruction:0:200}"

    # H5: 모델+계정 폴백 (같은 모델 2계정 시도 후 다음 모델)
    # AADS-211: DB runner_model_config 기반 모델 선택 (CEO 대시보드 연동)
    # FIX-4: 빈 모델명 가드
    [[ "$job_model" == "litellm:" || -z "$job_model" ]] && { log "  EMPTY_MODEL job=$job_id — fallback to auto"; job_model="auto"; }
    job_model=$(normalize_runner_model "$job_model")

    # Snapshot lives in CLAUDE_EXEC_SNAPSHOT_FILE (last success); [] denies all, no file = offline fallback.
    local claude_execution_checked_at=-120
    local MODEL_CYCLE
    if [[ "$job_model" == "auto" ]]; then
        # worker_model 미지정 → DB에서 size별 모델 우선순위 조회
        local db_models
        db_models=$(get_db_model_cycle "$job_size") || db_models=""
        if [[ -n "$db_models" ]]; then
            MODEL_CYCLE=()
            while IFS= read -r m; do
                append_model_for_attempts "$m"
            done <<< "$db_models"
            log "  DB_MODEL_CONFIG job=$job_id size=$job_size models=${MODEL_CYCLE[*]}"
        else
            # DB 조회 실패 → 하드코딩 폴백
            log "  DB_MODEL_CONFIG_FAIL job=$job_id → fallback to hardcoded"
            local claude_fb
            claude_fb="claude-sonnet-5-5"
            MODEL_CYCLE=("litellm:minimax-m2.7" "litellm:minimax-m2.7" "$claude_fb" "$claude_fb")
        fi
    elif [[ "$job_model" == antigravity:* ]]; then
        # Antigravity 명시 지정은 고정이다 — 실패해도 Claude/Codex/LiteLLM 으로 바꾸지 않고 작업을 오류로 끝낸다.
        MODEL_CYCLE=("$job_model")
        log "  ANTIGRAVITY_PINNED job=$job_id model=$job_model fallback=none"
    else
        # worker_model 명시 지정 → 지정 모델 우선, 이후에도 CEO 설정/리뷰 라우팅 순서로 폴백
        local db_models
        db_models=$(get_db_model_cycle "$job_size") || db_models=""
        MODEL_CYCLE=()
        append_model_for_attempts "$job_model"
        if [[ -n "$db_models" ]]; then
            while IFS= read -r m; do
                [[ "$(normalize_runner_model "$m")" != "$job_model" ]] && append_model_for_attempts "$m"
            done <<< "$db_models"
        fi
        if [[ ${#MODEL_CYCLE[@]} -le 2 ]]; then
            local claude_primary claude_secondary
            case "$job_size" in
                XL)      claude_primary="claude-sonnet-5-5"; claude_secondary="claude-opus-5-5" ;;
                L|M)     claude_primary="claude-sonnet-5-5"; claude_secondary="claude-opus-5-5" ;;
                S|XS|*)  claude_primary="claude-sonnet-5-5"; claude_secondary="claude-haiku-4-5-20251001" ;;
            esac
            append_model_for_attempts "$claude_primary"
            append_model_for_attempts "$claude_secondary"
        fi
        log "  DB_MODEL_CONFIG_OVERRIDE job=$job_id size=$job_size models=${MODEL_CYCLE[*]}"
    fi
    dedupe_model_cycle_for_attempt_caps
    log "  MODEL_CYCLE_CAPPED job=$job_id size=$job_size total=${#MODEL_CYCLE[@]} models=${MODEL_CYCLE[*]}"
    # TOKEN_CYCLE 동적 생성 (MODEL_CYCLE 길이에 맞춤)
    local TOKEN_CYCLE=()
    # AADS-RUNNER-SLOT-DEPRIORITIZE (2026-09-14)
    # 한도가 소진된 계정을 첫 시도에서 뒤로 미룬다. 2026-09-14 실측: 계정1 이 주간한도
    # 429(resets Sep 16, 3am KST) 라 매 job 이 attempt 1 을 40초씩 헛썼다. 최종 status 는
    # done 이라 상태만 봐서는 보이지 않는 낭비였다.
    # 만료 시각이 지나면 파일을 지우지 않아도 스스로 원래 순서(1,2,1,2)로 돌아간다 —
    # 사람이 되돌리는 것을 잊어도 안전하게 복귀한다.
    local _slot_first=1
    if [[ -f /root/.claude/slot_limits.env ]]; then
        # shellcheck disable=SC1091
        source /root/.claude/slot_limits.env 2>/dev/null || true
    fi
    local _slot1_until="${AADS_RUNNER_SLOT1_LIMITED_UNTIL:-0}"
    [[ "$_slot1_until" =~ ^[0-9]+$ ]] || _slot1_until=0
    if (( _slot1_until > $(date +%s) )); then
        _slot_first=2
        log "  SLOT_DEPRIORITIZE job=$job_id 계정1 한도소진(until=$_slot1_until) → 계정2 우선"
    fi
    # AADS-RUNNER-SLOT4 (2026-09-19): 계정 사다리를 DB 에서 받는다.
    # 한도가 남은 계정만 priority 순으로 돈다. DB 조회가 실패하거나 남은 계정이
    # 하나도 없으면 아래 기존 2슬롯 경로로 조용히 폴백한다(동작 보존).
    local AVAIL_SLOTS=() _db_slot_line="" _db_slots=""
    _db_slots=$(get_db_anthropic_slots) || _db_slots=""
    if [[ -n "$_db_slots" ]]; then
        while IFS= read -r _db_slot_line; do
            [[ -n "$_db_slot_line" ]] && AVAIL_SLOTS+=("$_db_slot_line")
        done <<< "$_db_slots"
    fi
    if [[ ${#AVAIL_SLOTS[@]} -gt 0 ]]; then
        log "  DB_SLOT_CYCLE job=$job_id available=${AVAIL_SLOTS[*]} (llm_api_keys priority 순)"
        for ((i=0; i<${#MODEL_CYCLE[@]}; i++)); do
            TOKEN_CYCLE+=("${AVAIL_SLOTS[$(( i % ${#AVAIL_SLOTS[@]} ))]}")
        done
    else
        log "  DB_SLOT_CYCLE_FAIL job=$job_id → 기존 2슬롯 경로로 폴백"
        for ((i=0; i<${#MODEL_CYCLE[@]}; i++)); do
            if [[ "$_slot_first" == "2" ]]; then
                TOKEN_CYCLE+=($(( (i + 1) % 2 + 1 )))
            else
                TOKEN_CYCLE+=($(( i % 2 + 1 )))
            fi
        done
    fi
    # AADS-RUNNER-SLOT-LEASE (2026-09-14): 대여 토큰을 job 마다 다시 읽는다.
    # 스크립트 상단의 source 는 데몬 기동 시 딱 한 번만 돈다. 슬롯이 없는 서버
    # (contabo14 / cafe24_114)는 contabo116 이 10분마다 밀어 넣는 임시 accessToken 으로
    # 사는데, 기동 시점 값을 붙들고 있으면 만료되는 순간 그 데몬은 재시작 전까지
    # 전량 실패한다. 여기서 다시 읽으면 데몬을 안 건드려도 항상 최신 출입증을 쓴다.
    # 슬롯 자격증명이 있는 contabo116 에서는 이 파일이 없어 아무 일도 하지 않는다.
    # shellcheck disable=SC1091
    source /root/scripts/runner.env 2>/dev/null || true
    local TOKEN_1="${ANTHROPIC_AUTH_TOKEN:-}"
    local TOKEN_2="${ANTHROPIC_AUTH_TOKEN_2:-}"
    # C-4: 빈 토큰 가드 — 둘 다 비어있으면 즉시 실패 처리
    # 단, 슬롯 자격증명이 살아 있으면 고정 토큰이 없어도 실행 가능하므로 차단하지 않는다.
    local _slot_auth_available=""
    _slot_auth_available="$(slot_credentials_file 1 || slot_credentials_file 2 || slot_credentials_file 3 || slot_credentials_file 4 || slot_credentials_file 5 || leased_slot_token 1 || leased_slot_token 2 || leased_slot_token 3 || leased_slot_token 4 || leased_slot_token 5 || true)"
    if [[ -z "$TOKEN_1" && -z "$TOKEN_2" && -z "$_slot_auth_available" ]] \
        && model_cycle_requires_anthropic_auth "${MODEL_CYCLE[@]}"; then
        local _auth_wait_rc=0
        runner_wait_for_anthropic_auth || _auth_wait_rc=$?
        [[ "$_auth_wait_rc" != 2 ]] || return 1
        [[ "$_auth_wait_rc" != 0 ]] || _slot_auth_available="waited"
    fi
    if [[ -z "$TOKEN_1" && -z "$TOKEN_2" && -z "$_slot_auth_available" ]] \
        && model_cycle_requires_anthropic_auth "${MODEL_CYCLE[@]}"; then
        log "FATAL: ANTHROPIC_AUTH_TOKEN / _2 모두 비어있음 — job=$job_id 실패 처리"
        db_update "UPDATE pipeline_jobs SET status='error', phase='token_missing',
                   error_detail='token_missing',
                   review_feedback=COALESCE(review_feedback,'') || E'\n[Auth] ANTHROPIC_AUTH_TOKEN / ANTHROPIC_AUTH_TOKEN_2 모두 비어있음',
                   completed_at=NOW(), updated_at=NOW() WHERE job_id='$job_id'" 2>/dev/null || true
        record_runner_event "$job_id" "job_terminal" "error" "token_missing" "$job_model" "" "$job_size" "" "{\"error_detail\":\"token_missing\"}"
        post_to_chat "$session_id" "🔴 [러너 토큰 없음] ANTHROPIC_AUTH_TOKEN 확인 필요 — job=$job_id"
        return 1
    fi
    if [[ -z "$TOKEN_1" && -z "$TOKEN_2" && -z "$_slot_auth_available" ]]; then
        log "  ANTIGRAVITY_NO_ANTHROPIC_AUTH job=$job_id Anthropic 자격증명 없이 진행 (인증이 필요 없는 후보 있음)"
    fi
    # TOKEN_1이 비면 TOKEN_2로 대체
    [[ -z "$TOKEN_1" ]] && TOKEN_1="$TOKEN_2" && log "  WARN: TOKEN_1 비어있음 → TOKEN_2로 대체"
    local total_attempts=${#MODEL_CYCLE[@]}  # 6회
    local attempt=0 exit_code=0
    local codex_base_before="" codex_base_after="" codex_started=0
    while [[ $attempt -lt $total_attempts ]]; do
        exit_code=0
        # 시도 시작 직전 취소 확인 — terminate_task 가 status 를 바꿨다면 다음 모델(폴백)을 띄우지 않는다.
        if _cancel_abort_if_terminal "$job_id" "$project" "$parallel_group"; then
            return 1
        fi
        cd "$workdir"
        local current_model="${MODEL_CYCLE[$attempt]}"
        # 2026-09-12: 접두사 없는 Codex 모델명(gpt-*)이 Claude CLI 경로로 잘못 라우팅되어
        # MODEL_CONTRACT_REJECTED(unsupported_claude_model) 무한 루프를 유발하는 문제 방지 — codex: 접두사 자동 보정
        if [[ "$current_model" == gpt-* ]]; then
            log "  MODEL_PREFIX_NORMALIZED job=$job_id from=$current_model to=codex:$current_model"
            current_model="codex:${current_model}"
        fi
        local effective_model="$current_model"
        local token_slot="${TOKEN_CYCLE[$attempt]}"
        local cycle_num=$(( attempt / 2 + 1 ))

        # 계정 스위치: 토큰 교체 (R-AUTH)
        # 1순위 — 릴레이 슬롯 자격증명(refresh 가능). CLI 가 만료 전 스스로 갱신하므로
        #          고정 토큰처럼 한 번 죽으면 끝나는 상태가 되지 않는다.
        # 2순위 — .env 고정 oat 토큰 (슬롯이 없는 서버의 기존 경로).
        # Claude Code CLI는 OAuth 토큰을 CLAUDE_CODE_OAUTH_TOKEN으로 받아야 한다.
        # oat 토큰을 ANTHROPIC_API_KEY에 넣으면 x-api-key 경로로 전송되어 Invalid API key가 발생한다.
        # 인증이 필요 없는 후보(codex·antigravity·litellm)는 이 토큰 전환 전체를 우회한다 —
        # Anthropic 자격증명이 하나도 없어도 TOKEN_SWITCH_SKIP/continue 로 시도를 건너뛰지 않는다.
        local slot_cred_file="" leased_token=""
        if model_requires_anthropic_auth "$current_model"; then
            slot_cred_file="$(slot_credentials_file "$token_slot" || true)"
            if [[ -z "$slot_cred_file" ]]; then
                leased_token="$(leased_slot_token "$token_slot" || true)"
            fi
            if [[ -z "$slot_cred_file" && -z "$leased_token" && -z "$TOKEN_1" && -z "$TOKEN_2" ]]; then
                runner_refresh_fixed_tokens
            fi
        fi
        if ! model_requires_anthropic_auth "$current_model"; then
            unset CLAUDE_CODE_OAUTH_TOKEN 2>/dev/null || true
            unset ANTHROPIC_API_KEY 2>/dev/null || true
            unset ANTHROPIC_BASE_URL 2>/dev/null || true
            log "  TOKEN_SWITCH_NOT_NEEDED job=$job_id model=$current_model Anthropic 자격증명 불필요"
        elif [[ -n "$slot_cred_file" ]]; then
            # 래퍼가 격리 HOME 에 자격증명을 staging 하고 CLAUDE_CODE_OAUTH_TOKEN 을 unset 한다.
            # 여기서 고정 토큰을 export 하면 래퍼가 지우기 전까지 우선순위가 뒤집히므로 지운다.
            unset CLAUDE_CODE_OAUTH_TOKEN 2>/dev/null || true
            unset ANTHROPIC_API_KEY 2>/dev/null || true
            unset ANTHROPIC_BASE_URL 2>/dev/null || true
            log "  TOKEN_SWITCH job=$job_id → 계정${token_slot} via slot_credentials (refreshable)"
        elif [[ -n "$leased_token" ]]; then
            export CLAUDE_CODE_OAUTH_TOKEN="$leased_token"
            unset ANTHROPIC_API_KEY 2>/dev/null || true
            unset ANTHROPIC_BASE_URL 2>/dev/null || true
            log "  TOKEN_SWITCH job=$job_id → 계정${token_slot} via central_lease (access-only)"
        elif [[ "$token_slot" == "2" && -n "$TOKEN_2" ]]; then
            export CLAUDE_CODE_OAUTH_TOKEN="$TOKEN_2"
            unset ANTHROPIC_API_KEY 2>/dev/null || true
            unset ANTHROPIC_BASE_URL 2>/dev/null || true
            log "  TOKEN_SWITCH job=$job_id → 계정2 via CLAUDE_CODE_OAUTH_TOKEN"
        elif [[ "$token_slot" == "1" && -n "$TOKEN_1" ]]; then
            export CLAUDE_CODE_OAUTH_TOKEN="$TOKEN_1"
            unset ANTHROPIC_API_KEY 2>/dev/null || true
            unset ANTHROPIC_BASE_URL 2>/dev/null || true
        else
            log "  TOKEN_SWITCH_SKIP job=$job_id 계정${token_slot} 사용 가능한 자격증명/lease 없음"
            attempt=$((attempt + 1))
            continue
        fi

        # H6: instruction 크기 제한 (50KB)
        local safe_instruction="${instruction:0:50000}"

        # AAG 착수 브리프 (AADS-AAG-BRIEF-001/002/003): 정적분석이 이미 아는 사실을 워커에게 먼저 준다.
        # 실행 파일: ① 저장소 사본(있으면 그것이 정답) ② 호스트 공용 사본(AAG_BRIEF_BIN, 기본
        # /root/scripts/aag-brief.py) — brief.py 는 러너 것이라 프로젝트 저장소마다 복제하지 않는다.
        # 브리프 생성 실패가 본 작업을 실패시켜서는 안 되므로 전부 `|| true` 로 흘린다.
        local aag_brief="" aag_step0_hint="" aag_brief_lines=0
        local approved_document_brief=""
        local aag_brief_bin="" aag_brief_source="" aag_out="" aag_skip_reason="no_output_or_timeout"
        local aag_v2_enabled="${AAG_V2_RUNNER_ENABLED:-0}"
        local aag_token_var="AAG_SCANNER_TOKEN_${project^^}"
        aag_token_var="${aag_token_var//-/_}"
        local aag_scanner_token="${!aag_token_var:-${AAG_SCANNER_TOKEN:-}}"
        local aag_token_file_var="${aag_token_var}_FILE"
        local aag_scanner_token_file="${!aag_token_file_var:-${AAG_SCANNER_TOKEN_FILE:-}}"
        if [[ -z "$aag_scanner_token" && -n "$aag_scanner_token_file" && -r "$aag_scanner_token_file" ]]; then
            IFS= read -r aag_scanner_token < "$aag_scanner_token_file" || aag_scanner_token=""
        fi
        local aag_repo_var="AAG_REPOSITORY_ID_${project^^}"
        aag_repo_var="${aag_repo_var//-/_}"
        local aag_ref_var="AAG_TARGET_REF_${project^^}"
        aag_ref_var="${aag_ref_var//-/_}"
        local aag_repository_id="${!aag_repo_var:-}" aag_target_ref="${!aag_ref_var:-}"
        local aag_ins="$ARTIFACT_DIR/${job_id}.aaginst"
        printf '%s' "$safe_instruction" > "$aag_ins" 2>/dev/null || true

        if [[ "$aag_v2_enabled" =~ ^(1|true|yes|on)$ ]]; then
            # v2 is fail-closed for provenance: a missing credential or central
            # snapshot skips the advisory brief.  It never silently presents a
            # local v1 graph as authoritative.  Set AAG_V2_RUNNER_ENABLED=0 to
            # perform the explicit rollback to the legacy renderer.
            aag_brief_source="central_v2"
            if [[ -n "$aag_scanner_token" ]]; then
                local aag_api_base="${AADS_API_URL%/}"
                local aag_payload="${aag_ins}.json"
                local aag_headers="${aag_ins}.headers"
                [[ "$aag_api_base" == */api/v1 ]] || aag_api_base="${aag_api_base}/api/v1"
                if (umask 077; printf 'X-AAG-Scanner-Token: %s\nX-AAG-Consumer: pipeline-runner\n' "$aag_scanner_token" > "$aag_headers") && \
                    python3 -c 'import json,sys; p={"project":sys.argv[2],"target":open(sys.argv[1],encoding="utf-8").read()}; p.update({"repository_id":sys.argv[3]} if sys.argv[3] else {}); p.update({"target_ref":sys.argv[4]} if sys.argv[4] else {}); print(json.dumps(p))' \
                    "$aag_ins" "$project" "$aag_repository_id" "$aag_target_ref" > "$aag_payload" 2>/dev/null; then
                    aag_out=$(curl -sf --max-time 20 -X POST \
                        -H "Content-Type: application/json" \
                        -H "@${aag_headers}" \
                        --data-binary "@${aag_payload}" \
                        "${aag_api_base}/aag/v2/runner-brief" 2>/dev/null) || aag_out=""
                    # Only the server-rendered brief_text of a non-fallback response reaches the
                    # worker prompt; raw JSON or a fallback payload is dropped (fail-closed).
                    if [[ -n "$aag_out" ]]; then
                        aag_out=$(printf '%s' "$aag_out" | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.stdout.write(d["brief_text"] if d.get("fallback_used") is False else "")' 2>/dev/null) || aag_out=""
                    fi
                    aag_skip_reason="central_v2_unavailable_or_no_snapshot"
                fi
            else
                aag_skip_reason="project_credential_missing"
                log "  AAG_BRIEF_SKIP job=$job_id project=$project source=$aag_brief_source reason=project_credential_missing"
            fi
        else
            if [[ -f "$main_workdir/tools/aag/brief.py" ]]; then
                aag_brief_bin="$main_workdir/tools/aag/brief.py"
                aag_brief_source="repo"
            elif [[ -f "${AAG_BRIEF_BIN:-/root/scripts/aag-brief.py}" ]]; then
                aag_brief_bin="${AAG_BRIEF_BIN:-/root/scripts/aag-brief.py}"
                aag_brief_source="host"
            fi
            if [[ -n "$aag_brief_bin" ]]; then
                aag_out=$(cd "$main_workdir" && timeout 20 python3 "$aag_brief_bin" \
                            --instruction-file "$aag_ins" --project "$project" 2>/dev/null) || aag_out=""
            fi
        fi
        rm -f "$aag_ins" "${aag_ins}.json" "${aag_ins}.headers" 2>/dev/null || true

        if [[ -n "$aag_out" ]]; then
            aag_brief=$'\n'"$aag_out"
            aag_step0_hint='- 아래 [AAG 착수 브리프] 가 있으면 그것을 먼저 읽어라. 거기 적힌 파일·경로·테이블은 다시 찾지 마라.'$'\n'
            aag_brief_lines=$(printf '%s' "$aag_out" | grep -c '^- ' || true)
            log "  AAG_BRIEF_OK job=$job_id project=$project source=$aag_brief_source bytes=${#aag_out} nodes=${aag_brief_lines}"
            record_runner_event "$job_id" "aag_brief_attached" "running" "claude_code_work" "$current_model" "" "$job_size" "" "{\"project\":\"${project}\",\"source\":\"${aag_brief_source}\",\"bytes\":${#aag_out},\"nodes\":${aag_brief_lines}}"
        elif [[ -n "$aag_brief_source" ]]; then
            [[ "$aag_skip_reason" == project_credential_missing ]] || \
                log "  AAG_BRIEF_SKIP job=$job_id project=$project source=$aag_brief_source reason=$aag_skip_reason"
            record_runner_event "$job_id" "aag_brief_attached" "running" "claude_code_work" "$current_model" "" "$job_size" "" "{\"project\":\"${project}\",\"source\":\"${aag_brief_source}\",\"bytes\":0,\"nodes\":0,\"skipped_reason\":\"${aag_skip_reason}\"}"
        fi

        approved_document_brief=$(approved_document_runner_brief "$job_id" "$project")
        # R-001 (2026-10-08 개정): 핸드오버는 DB 에만 기록한다. RUNNER_ALLOW_HANDOVER_MD=1 이면 이 줄을 넣지 않는다.
        local handover_md_rule=""
        if [[ "${RUNNER_ALLOW_HANDOVER_MD:-0}" != "1" ]]; then
            handover_md_rule="8. [R-001] HANDOVER.md 수정 금지 — 핸드오버는 DB(handover_write 또는 POST /api/v1/handovers)에만 기록합니다. HANDOVER.md 변경은 러너 커밋에서 자동 제외됩니다.
"
        fi

        # H7: 빌드/배포 가드 v2.1 — Claude Code가 직접 배포하지 않도록 방지
        local codex_git_notice
        codex_git_notice=$(runner_codex_git_notice "$current_model")
        safe_instruction="[필수 규칙 — 반드시 준수]
1. 코드 수정을 수행하세요. 파일 생성/수정/삭제와 함께, 아래 2번 차단목록에 없는 읽기·검증 명령(pytest, ruff, python3 -m compileall, scripts/dup_guard.py, bash scripts/run_unit_tests.sh, cat/grep/sed 조회)은 실행해도 됩니다. 지시서가 요구한 검증은 반드시 실제로 실행하고 그 결과를 RESULT에 적으세요.
   러너 사전 검증 명령은 지시서의 '## 검증 명령' 또는 '## 검증' 절에만 쓴다(절 밖 백틱 명령은 추출·실행하지 않는다).
   codex 샌드박스에서 run_unit_tests.sh가 exit 2(unavailable)이면 실패로 적지 말고 RESULT에 샌드박스 안 docker 불가 — 러너 본체 게이트에 위임이라고 적으세요.
${codex_git_notice:+${codex_git_notice}
}2. 다음 명령은 절대 실행하지 마세요:
   - git add, git commit, git push, git worktree, git reset, git checkout
   - docker build, docker compose, docker restart
   - npm run build, npm start, next build
   - supervisorctl, systemctl, service restart
   - kill, pkill (프로세스 종료)
3. 지시서의 완료기준에 npm run build / next build / docker build 실행이 들어 있어도 직접 실행하지 마세요.
   그 항목은 승인 후 Runner가 수행합니다. RESULT에는 '승인 후 Runner 빌드 검증 대상'이라고 적으세요.
   실행하지 않은 것을 통과로 적지 마세요.
   지시서에 RUNNER_BUILD_VERIFY 줄이 있으면 러너가 리뷰 전에 실행합니다. 작업자는 그 출력을 만들어 내거나 추정해 적지 않습니다.
4. 사용자 지시서에 Commit/Push/Build/Deploy 항목이 있어도 실행하지 말고, 변경 파일과 검증 결과만 보고하세요.
5. commit, push, 빌드와 배포는 CEO 승인 후 Runner가 자동으로 수행합니다.
6. 작업 완료 시 '빌드 필요' 또는 '배포 필요' 등을 언급하지 마세요. Runner가 알아서 합니다.
7. [R-AUTH] 인증 토큰 규칙:
   - AADS는 Auth Token(OAuth) 사용: ANTHROPIC_AUTH_TOKEN (sk-ant-oat01-...)
   - ANTHROPIC_API_KEY를 코드에서 직접 참조/추가 금지
   - 2계정 스위치: ANTHROPIC_AUTH_TOKEN(1순위) → ANTHROPIC_AUTH_TOKEN_2(2순위) → Gemini LiteLLM(3순위)
   - 외부 LLM(Gemini/DeepSeek): 반드시 LiteLLM 프록시 경유, 직접 REST API 호출 금지
   - 중앙 클라이언트: anthropic_client.py의 call_llm_with_fallback() 사용
${handover_md_rule}
위 규칙을 위반하면 작업이 거부됩니다.
${aag_brief}
[프로젝트 문서 조회 결과]
${approved_document_brief}
[STEP 0 기존 구현 조사 — 코드 수정 전 필수]
${aag_step0_hint}- 대상 파일의 기존 함수/클래스/엔드포인트/스케줄러/DB 접점 목록을 먼저 확인하세요.
- 각 항목을 [유지 | 수정 | 신규 | 삭제(사유 필수)]로 분류해 RESULT에 기록하세요.
- 기존 구현을 새 구현으로 통째 대체하지 말고 필요한 개선분만 반영하세요.
- 삭제가 필요하면 삭제 대상, 호출처 영향, 롤백 방법을 RESULT에 명시하세요.
- 지시서에 명시되지 않은 파일을 변경해야 하면 변경 전 사유를 RESULT에 명시하세요.

${resume_brief}${safe_instruction}"

        if [[ $attempt -eq 0 ]]; then
            log "  MODEL_ATTEMPT job=$job_id model=$current_model cycle=$cycle_num attempt=1/$total_attempts"
        else
            log "  MODEL_FALLBACK job=$job_id model=$current_model cycle=$cycle_num attempt=$((attempt+1))/$total_attempts"
        fi
        local attempt_started_ms
        attempt_started_ms=$(date +%s%3N 2>/dev/null || date +%s000)
        record_runner_event "$job_id" "model_attempt_started" "running" "claude_code_work" "$current_model" "$effective_model" "$job_size" "" "{\"attempt\":$((attempt+1)),\"total_attempts\":${total_attempts},\"cycle\":${cycle_num},\"token_slot\":\"${token_slot}\"}"
        local -a RUNNER_WORKER_GIT_ENV
        runner_worker_git_env
        local runner_kind="claude_cli"
        local runner_effort_args=()
        local claude_json_output="text" claude_report_file=""
        _worker_nice_applied=false
        (( _worker_nice > 0 )) && _worker_nice_applied=true
        local _cpu_start_ms="" _cpu_end_ms=""
        runner_children_cpu_ms; _cpu_start_ms="$RUNNER_CPU_MS"
        if [[ "$current_model" == codex:* ]]; then
            # AADS-RUNNER-CODEX-ACCOUNT (2026-09-19)
            # 쿨다운 마커는 계정이 아니라 codex 전체를 막는다. 한도가 남은 계정이
            # 있으면 그 계정 홈으로 실행하고 마커는 보지 않는다 — 마커를 보는 것은
            # 쓸 수 있는 계정이 하나도 없을 때뿐이다.
            local _codex_home=""
            codex_select_account_home
            _codex_home="$CODEX_PICKED_HOME"
            if [[ -n "$_codex_home" ]]; then
                log "  CODEX_ACCOUNT job=$job_id model=$current_model home=$(basename "$_codex_home")"
            fi
            local codex_disabled_until=""
            if [[ -z "$_codex_home" ]] && codex_disabled_until=$(codex_auth_disabled_until); then
                log "  CODEX_AUTH_DISABLED_SKIP job=$job_id model=$current_model until_epoch=$codex_disabled_until"
                db_update "UPDATE pipeline_jobs SET review_feedback=COALESCE(review_feedback,'') || E'\n[Codex] ${current_model} skip: auth cooldown active until ${codex_disabled_until}' WHERE job_id='${job_id}';"
                record_runner_event "$job_id" "model_attempt_skipped" "running" "claude_code_work" "$current_model" "$effective_model" "$job_size" "" "{\"reason\":\"codex_auth_cooldown\",\"until_epoch\":\"${codex_disabled_until}\"}"
                attempt=$((attempt + 1))
                continue
            fi
        fi
        # Codex CLI Runner 분기 (codex: 접두사, ChatGPT Plus OAuth)
        # 가용 모델: gpt-6-astra, gpt-5.6-luna, gpt-5.6-sol, gpt-5.6-terra, gpt-5.5, gpt-5.4, gpt-5.4-mini, gpt-5.3-codex
        # Pro 전용(gpt-5.4-pro, gpt-5.4-nano, gpt-5.3-codex-spark)은 ChatGPT Plus에서 미지원
        if [[ "$current_model" == codex:* ]]; then
            local codex_model_name="${current_model#codex:}"
            # DB/설정에 반영된 현재 Codex GPT 모델은 조용히 gpt-5.5로 다운그레이드하지 않는다.
            case "$codex_model_name" in
                default|gpt-6-astra|gpt-5.6-luna|gpt-5.6-sol|gpt-5.6-terra|gpt-5.5|gpt-5.4|gpt-5.4-mini|gpt-5.3-codex) ;;
                gpt-*) log "  CODEX_MODEL_PASSTHROUGH job=$job_id model=$codex_model_name" ;;
                *)
                    log "  CODEX_INVALID_MODEL job=$job_id model=$codex_model_name -> fallback to gpt-5.5"
                    codex_model_name="gpt-5.5"
                    ;;
            esac
            effective_model="codex:${codex_model_name}"
            runner_kind="codex_cli"
            codex_base_before=$(runner_codex_sync_base "$main_workdir") || codex_base_before=""
            codex_base_before="${codex_base_before:-$pre_exec_sha}"
            if ! runner_codex_rebase_changed_base "$workdir" "$worktree_dir" "$pre_exec_sha" "$codex_base_before"; then
                _fail_job "$job_id" "$session_id" "codex_base_sync_failed" "Codex 시작 기준 동기화 실패; worktree 보존"
                _release_work_lock "$project" "$job_id" "$parallel_group"
                return 1
            fi
            pre_exec_sha="$codex_base_before"
            codex_started=1
            log "  CODEX_RUNNER job=$job_id model=$codex_model_name"
            local codex_args=(exec --sandbox workspace-write --ephemeral -C "$workdir")
            # codex:default -> 모델 미지정(Codex CLI 기본값), 그 외 -> -m 지정
            [[ "$codex_model_name" != "default" ]] && codex_args+=(-m "$codex_model_name")
            retry_execution_charge_or_abort "$job_id" "$session_id" "$project" "$parallel_group" "$instruction" "$current_model" || return 1
            runner_prepare_effort "$job_id" "$effective_model" "codex_cli" "${effort_previous_model:-}"
            codex_args+=("${runner_effort_args[@]}")
            effort_previous_model="$effective_model"
            env "${RUNNER_WORKER_GIT_ENV[@]}" ${_worker_nice_cmd[@]+"${_worker_nice_cmd[@]}"} timeout "$MAX_RUNTIME" codex "${codex_args[@]}" "$safe_instruction" \
                < /dev/null > "$output_file" 2> "$err_file" &
            local claude_pid=$!
        # Antigravity Runner 분기 (antigravity: 접두사) — job worktree 를 workspace 로 relay /antigravity-stream 호출.
        # Claude 모델 검증(MODEL_CONTRACT)을 거치지 않는다. 결과는 codex/litellm 과 같이 stdout/종료코드로 수집한다.
        elif [[ "$current_model" == antigravity:* ]]; then
            local agy_model_name="${current_model#antigravity:}"
            runner_kind="antigravity_relay"
            log "  ANTIGRAVITY_RUNNER job=$job_id model=$agy_model_name workspace=$workdir"
            local agy_preflight=""
            local agy_enabled=""
            agy_enabled=$(db_exec "SELECT CASE WHEN EXISTS(SELECT 1 FROM llm_api_keys WHERE provider='antigravity' AND (manual_disabled OR NOT is_active)) THEN 'disabled' ELSE 'enabled' END;") || agy_enabled="unknown"
            if [[ "${agy_enabled//[[:space:]]/}" != "enabled" ]] || ! agy_preflight=$(timeout 10 python3 "$RUNNER_ANTIGRAVITY_EXEC" --preflight-local --workspace "$workdir" 2>&1); then
                log "  AGY_INFRASTRUCTURE_UNAVAILABLE job=$job_id ${agy_preflight:0:200}"
                db_update "UPDATE pipeline_jobs SET status='review_hold', phase='review_hold', error_detail='infrastructure_unavailable: AGY account disabled or local CLI/auth/worktree', updated_at=NOW() WHERE job_id='${job_id}';"
                record_runner_event "$job_id" "infrastructure_unavailable" "review_hold" "review_hold" "$current_model" "" "$job_size" "" '{}'
                _release_work_lock "$project" "$job_id" "$parallel_group"
                return 1
            fi
            retry_execution_charge_or_abort "$job_id" "$session_id" "$project" "$parallel_group" "$instruction" "$current_model" || return 1
            local agy_instr_file="${ARTIFACT_DIR}/.agy_instr_${job_id}.txt"
            printf '%s' "$safe_instruction" > "$agy_instr_file"
            env "${RUNNER_WORKER_GIT_ENV[@]}" ${_worker_nice_cmd[@]+"${_worker_nice_cmd[@]}"} timeout "$MAX_RUNTIME" python3 "$RUNNER_ANTIGRAVITY_EXEC" \
                --local-cli --model "$agy_model_name" --workspace "$workdir" \
                --instruction-file "$agy_instr_file" --session-id "$job_id" \
                < /dev/null > "$output_file" 2> "$err_file" &
            local claude_pid=$!
        # LiteLLM Runner 분기 (litellm: 접두사)
        elif [[ "$current_model" == litellm:* ]]; then
            local llm_model_name="${current_model#litellm:}"
            runner_kind="litellm_runner"
            log "  LITELLM_RUNNER job=$job_id model=$llm_model_name"
            local litellm_remote_script="" litellm_container=false
            if docker ps --format '{{.Names}}' 2>/dev/null | grep -qx 'aads-server'; then
                litellm_container=true
                litellm_remote_script="container:aads-server"
            else
                litellm_remote_script="/root/scripts/litellm_runner.py"
            fi
            if [[ "$litellm_container" != true && -z "${LITELLM_MASTER_KEY:-}" ]]; then
                log "  LITELLM_KEY_MISSING_SKIP job=$job_id model=$current_model"
                record_runner_event "$job_id" "model_attempt_skipped" "running" "claude_code_work" "$current_model" "$effective_model" "$job_size" "" '{"reason":"litellm_master_key_not_configured"}'
                : > "$output_file"
                printf '%s\n' 'LITELLM_MASTER_KEY is not configured' > "$err_file"
                exit_code=1
                attempt=$((attempt + 1))
                continue
            fi
            retry_execution_charge_or_abort "$job_id" "$session_id" "$project" "$parallel_group" "$instruction" "$current_model" || return 1
            runner_prepare_effort "$job_id" "$current_model" "litellm" "${effort_previous_model:-}" "$litellm_remote_script"
            effort_previous_model="$current_model"
            # instruction을 temp file로 전달 (arg에 멀티라인/대용량 문자열 깨짐 방지)
            local instr_file="${ARTIFACT_DIR}/.litellm_instr_${job_id}.txt"
            if [[ "$litellm_container" == true ]]; then
                # /app/scripts 는 마운트가 아니라 이미지에 구워진 경로다. 호스트
                # scripts/ 에 쓴 파일은 컨테이너에서 절대 보이지 않는다 —
                # 2026-09-14 확인: 모든 litellm_runner 작업이
                # FileNotFoundError: '/app/scripts/.litellm_instr_*.txt' 로 죽었고,
                # 여러 세션이 이를 "러너 계정문제" 로 보고했다.
                # app/data 는 실제로 마운트돼 있다(→ /app/app/data).
                instr_file="/root/aads/aads-server/app/data/.litellm_instr_${job_id}.txt"
                printf '%s' "$safe_instruction" > "$instr_file"
                local container_instr="/app/app/data/.litellm_instr_${job_id}.txt"
                _worker_nice_applied=false  # 컨테이너 안 프로세스에는 호스트 nice 가 닿지 않는다
                timeout "$MAX_RUNTIME" docker exec aads-server env "${RUNNER_WORKER_GIT_ENV[@]}" python3 /app/scripts/litellm_runner.py \
                    --model "$llm_model_name" "${runner_effort_args[@]}" \
                    --instruction-file "$container_instr" \
                    --workdir "$workdir" \
                    > "$output_file" 2> "$err_file" &
            else
                printf '%s' "$safe_instruction" > "$instr_file"
                export LITELLM_BASE_URL="${LITELLM_BASE_URL:-http://5.104.86.116:4000}"
                export LITELLM_MASTER_KEY="${LITELLM_MASTER_KEY:-}"
                local litellm_python="/root/aads-litellm-runner-venv/bin/python"
                [[ -x "$litellm_python" ]] || litellm_python="python3"
                env "${RUNNER_WORKER_GIT_ENV[@]}" ${_worker_nice_cmd[@]+"${_worker_nice_cmd[@]}"} timeout "$MAX_RUNTIME" "$litellm_python" "$litellm_remote_script" \
                    --model "$llm_model_name" "${runner_effort_args[@]}" \
                    --instruction-file "$instr_file" \
                    --workdir "$workdir" \
                    > "$output_file" 2> "$err_file" &
            fi
            local claude_pid=$!
        else
            # AADS-242/AADS-Runner-Root: root/sudo 환경에서는 --dangerously-skip-permissions 자체가 CLI 보안 차단을 유발한다.
            local claude_cli_model
            # Refresh at most once per 120s; failure keeps the last successful snapshot file.
            if (( SECONDS - claude_execution_checked_at >= 120 )); then
                refresh_claude_execution_snapshot || log "CLAUDE_SNAPSHOT_REFRESH_FAILED job=$job_id — keeping last success/fallback"
                claude_execution_checked_at=$SECONDS
            fi
            if ! claude_cli_model=$(authorize_claude_model "$current_model"); then
                log "MODEL_CONTRACT_REJECTED job=$job_id requested=$current_model"
                attempt=$((attempt + 1)); sleep 2; continue
            fi
            # 실행 전에는 모델 근거가 없다. 성공 후 CLI json 영수증(modelUsage)으로
            # 확정한다(runner_claude_receipt_model). 영수증이 없으면 unverified 그대로.
            effective_model="unverified"
            log "MODEL_CONTRACT job=$job_id requested=$current_model cli_model=$claude_cli_model verification=cli_argument_only"
            # AADS-LLM-M9-COST-BASIS (2026-09-30): json 으로 받아야 CLI 가 보고한
            # 모델별 토큰·costUSD 를 얻는다. text 로는 러너 비용이 어디에도 남지 않아
            # 러너 작업당 비용을 계산할 수 없었다. 종료 직후 restore_runner_claude_output
            # 이 출력 파일을 text 모드와 같은 결과 텍스트로 되돌리고 검사한다.
            # 되돌릴 헬퍼가 없으면 json 으로 띄우지 않는다 — 원문이 하류로 새지 않게.
            local claude_output_format="text"
            runner_cli_usage_ready && claude_output_format="json"
            claude_json_output="$claude_output_format"
            local claude_args=(--model "$claude_cli_model" -p --output-format "$claude_output_format")
            # ── root 에서도 파일을 쓸 수 있어야 한다 (AADS-RUNNER-ROOT-WRITE, 2026-09-16) ──
            # 실측 2026-09-16 11:5x KST, CLI 2.1.273:
            #   플래그만 주면  → "--dangerously-skip-permissions cannot be used with
            #                     root/sudo privileges for security reasons" 로 거부
            #   플래그를 빼면  → -p 비대화 모드에서 Write/Edit 이 전량 승인 대기로 막힘
            #                     ("requested permissions to write ... but you haven't granted it yet")
            # 그래서 runner-57ef70e9(대시보드 Mermaid), runner-dc19afb7 / runner-c2055401
            # (AADS AAG) 세 건이 산출물 0건으로 끝났다. NTV2 는 codex --sandbox 분기라 무사했고
            # AADS 만 조용히 빈손으로 끝나 실패로 보이지도 않았다.
            # IS_SANDBOX=1 을 함께 주면 두 경로가 모두 열린다(probe 로 파일 생성 확인).
            # 자식 프로세스에만 주입한다 — 러너 셸 전체에 걸지 않는다.
            claude_args+=(--dangerously-skip-permissions)
            local claude_root_env=()
            if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
                claude_root_env=(env IS_SANDBOX=1)
            fi
            retry_execution_charge_or_abort "$job_id" "$session_id" "$project" "$parallel_group" "$instruction" "$current_model" || return 1
            runner_prepare_effort "$job_id" "$claude_cli_model" "claude_cli" "${effort_previous_model:-}"
            claude_args+=("${runner_effort_args[@]}")
            effort_previous_model="$claude_cli_model"
            if [[ -n "$slot_cred_file" ]]; then
                local claude_slot_report_cmd=()
                # Read the transcript before the credential wrapper removes its temporary HOME.
                if [[ "$claude_output_format" == "json" ]] &&
                    claude_report_file=$(mktemp "${output_file}.report.XXXXXX"); then
                    claude_slot_report_cmd=(bash -c '
                        helper=$1 output=$2 report=$3
                        shift 3
                        "$@" || exit $?
                        timeout 15 python3 "$helper" recover-report --output-file "$output" \
                            --report-file "$report" 2>/dev/null || true
                    ' bash "$RUNNER_CLI_USAGE_BIN" "$output_file" "$claude_report_file")
                fi
                # timeout 을 래퍼 안쪽에 두어야 한다. 바깥에 두면 래퍼만 죽고
                # 실제 claude 자식이 고아로 남아 MAX_RUNTIME 이 무의미해진다.
                # 래퍼는 종료 시 갱신된 자격증명을 원본 슬롯 파일로 되돌려 쓴다.
                # env -u 로 자식 프로세스에서만 고정 토큰을 지운다.
                # 2026-09-14 실측: ~/.claude/current.env 가 죽은 ANTHROPIC_AUTH_TOKEN(_2) 를
                # export 하는데 CLI 는 이 고정 토큰을 slot credential 보다 우선한다.
                #   "claude.ai connectors are disabled because ANTHROPIC_API_KEY or another
                #    auth source is set and takes precedence over your claude.ai login"
                # 이 다섯 개를 지우지 않으면 슬롯 자격증명이 살아 있어도 전량 실패한다.
                # 셸 자체를 unset 하지 않는 이유는 뒤따르는 레거시 폴백 시도를 망가뜨리지 않기 위함이다.
                env "${RUNNER_WORKER_GIT_ENV[@]}" CLAUDE_OAUTH_SLOT="$token_slot" \
                CLAUDE_SLOT_CREDENTIALS_FILE="$slot_cred_file" \
                ${_worker_nice_cmd[@]+"${_worker_nice_cmd[@]}"} \
                env -u CLAUDE_CODE_OAUTH_TOKEN \
                    -u ANTHROPIC_AUTH_TOKEN -u ANTHROPIC_AUTH_TOKEN_2 \
                    -u ANTHROPIC_API_KEY -u ANTHROPIC_BASE_URL \
                    "$CLAUDE_SLOT_CREDENTIAL_WRAPPER" \
                    ${claude_root_env[@]+"${claude_root_env[@]}"} "${claude_slot_report_cmd[@]}" \
                    timeout "$MAX_RUNTIME" "$RUNNER_CLAUDE_CLI_BIN" "${claude_args[@]}" "$safe_instruction" \
                    < /dev/null > "$output_file" 2> "$err_file" &
            else
                env "${RUNNER_WORKER_GIT_ENV[@]}" ${claude_root_env[@]+"${claude_root_env[@]}"} \
                    ${_worker_nice_cmd[@]+"${_worker_nice_cmd[@]}"} \
                    timeout "$MAX_RUNTIME" "$RUNNER_CLAUDE_CLI_BIN" "${claude_args[@]}" "$safe_instruction" \
                    < /dev/null > "$output_file" 2> "$err_file" &
            fi
            local claude_pid=$!
        fi

        local cli_started_ms
        cli_started_ms=$(date +%s%3N 2>/dev/null || date +%s000)
        record_runner_event "$job_id" "cli_process_started" "running" "claude_code_work" "$current_model" "$effective_model" "$job_size" "0" "{\"attempt\":$((attempt+1)),\"total_attempts\":${total_attempts},\"cycle\":${cycle_num},\"token_slot\":\"${token_slot}\",\"runner_kind\":\"${runner_kind}\",\"pid\":${claude_pid},\"worker_pid\":${claude_pid},\"worker_start_ticks\":$(runner_json_int_or_null "$(runner_proc_start_ticks "$claude_pid")"),\"nice_requested\":${_worker_nice},\"nice_applied\":${_worker_nice_applied},\"executor_host\":\"${RUNNER_HOSTNAME}\",\"workdir\":\"${workdir}\"}"
        # The CLI child PID is recorded in runner_events for diagnostics. Keep
        # pipeline_jobs.runner_pid on BASHPID so watchdog tracks the whole job.

        wait_runner_cli_process "$job_id" "$claude_pid" "$output_file" "$err_file" "$current_model" "$effective_model" "$job_size" "$((attempt+1))" "$total_attempts" "$cycle_num" "$runner_kind" "$cli_started_ms" "0" || exit_code=$?
        runner_record_worker_remote_head "$job_id" "$worktree_dir" "$pre_exec_sha"
        runner_children_cpu_ms; _cpu_end_ms="$RUNNER_CPU_MS"
        # 모델 종료 직후 취소 확인 — 감시 루프가 죽인 경우도 여기서 후처리·폴백 없이 끝난다.
        if _cancel_abort_if_terminal "$job_id" "$project" "$parallel_group"; then
            [[ -z "$claude_report_file" ]] || rm -f -- "$claude_report_file"
            return 1
        fi
        # json 원문을 하류 판정이 읽기 전에 text 로 되돌린다. 되돌리지 못하면 이 시도는
        # 실패다 — JSON 을 결과 텍스트로 넘기면 성공 판정·결과 추출·리뷰 입력이 전부 틀린다.
        if [[ "$runner_kind" == "claude_cli" && "$claude_json_output" == "json" ]]; then
            if ! restore_runner_claude_output "$job_id" "$output_file" "$claude_report_file"; then
                exit_code=1
            fi
            [[ -z "$claude_report_file" ]] || rm -f -- "$claude_report_file"
        fi

        # 서버측 토큰 폐기(401): 이 계정만 사다리에서 뺀다. 아래 루프가 "unauthorized" 로
        # 즉시 폴백하므로 여기서는 표시만 한다. 다음 시도는 codex_pick_account_home 이 다른 계정을 고른다.
        if [[ $exit_code -ne 0 && "$current_model" == codex:* && -n "${_codex_home:-}" ]] \
           && codex_failure_is_token_revoked "$err_file" "$output_file"; then
            local _revoked_key
            _revoked_key="$(basename "$_codex_home")"
            mark_codex_account_revoked "$_revoked_key" "http401_token_revoked"
            db_update "UPDATE pipeline_jobs SET review_feedback=COALESCE(review_feedback,'') || E'\n[Codex] ${current_model} 계정 ${_revoked_key} 토큰 폐기(401) → 해당 계정만 제외' WHERE job_id='${job_id}';"
            # 고른 계정이 없을 때 이 홈이 export 된 채 남아 폐기 계정으로 다시 돌지 않게 한다.
            codex_restore_home
        fi

        # AADS-241: Codex 연결 재시도 (5초 x 12회 = 60초, 에러/리밋 즉시 폴백)
        if [[ $exit_code -ne 0 && "$current_model" == codex:* ]]; then
            local _codex_retry=0
            while [[ $exit_code -ne 0 && $_codex_retry -lt 12 ]]; do
                # 연결 재시도 루프도 취소를 본다 — 종료된 작업에 codex 를 다시 띄우지 않는다.
                if _cancel_abort_if_terminal "$job_id" "$project" "$parallel_group"; then
                    return 1
                fi
                # 에러/리밋 메시지 → 즉시 다음 모델로 폴백 (재시도 안함)
                if grep -qiE "rate.?limit|quota|exceeded|billing|limit.reached|You've hit your limit|too many|capacity" "$err_file" 2>/dev/null; then
                    local _limit_msg
                    _limit_msg=$(head -3 "$err_file" | tr '\n' ' ' | head -c 100)
                    log "  CODEX_LIMIT_SKIP job=$job_id reason='${_limit_msg}' → immediate fallback"
                    db_update "UPDATE pipeline_jobs SET review_feedback=COALESCE(review_feedback,'') || E'\n[Codex] ${current_model} 즉시폴백: rate-limit/quota 초과' WHERE job_id='${job_id}';"
                    break
                fi
                if grep -qiE "FAILED:|ERROR:|unauthorized|forbidden|invalid.?key|auth" "$err_file" 2>/dev/null; then
                    local _err_msg
                    # head -3 은 stderr 맨 위, 즉 Codex 시작 배너를 집는다. 그래서
                    # 로그에 "Reading additional input from stdin... OpenAI Codex"
                    # 만 남고 진짜 원인이 가려졌다(2026-09-14: 실제 원인은
                    # FileNotFoundError 였는데 세 세션이 계정 문제로 오진했다).
                    # 패턴에 걸린 줄을 그대로 남긴다.
                    _err_msg=$(grep -iEm3 "FAILED:|ERROR:|unauthorized|forbidden|invalid.?key|auth" "$err_file" 2>/dev/null | tr '\n' ' ' | head -c 160)
                    [[ -n "$_err_msg" ]] || _err_msg=$(head -3 "$err_file" | tr '\n' ' ' | head -c 100)
                    if grep -qiE "refresh_token_reused|token_expired|Please log out and sign in again" "$err_file" 2>/dev/null; then
                        mark_codex_auth_disabled "$_err_msg"
                    fi
                    log "  CODEX_ERROR_SKIP job=$job_id reason='${_err_msg}' → immediate fallback"
                    lookup_error_book "$err_file" "$job_id"
                    db_update "UPDATE pipeline_jobs SET review_feedback=COALESCE(review_feedback,'') || E'\n[Codex] ${current_model} 즉시폴백: ${_err_msg:0:60}' WHERE job_id='${job_id}';"
                    break
                fi
                # 연결 끊김/타임아웃 → 재시도
                _codex_retry=$((_codex_retry + 1))
                log "  CODEX_CONN_RETRY job=$job_id retry=$_codex_retry/12 wait=5s"
                sleep 5
                # 대기 중 terminate_task 가 status 를 바꿨을 수 있다 — 띄우기 직전에 다시 본다.
                if _cancel_abort_if_terminal "$job_id" "$project" "$parallel_group"; then
                    return 1
                fi
                exit_code=0
                env "${RUNNER_WORKER_GIT_ENV[@]}" ${_worker_nice_cmd[@]+"${_worker_nice_cmd[@]}"} timeout "$MAX_RUNTIME" codex "${codex_args[@]}" "$safe_instruction" \
                    < /dev/null > "$output_file" 2> "$err_file" &
                claude_pid=$!
                local retry_started_ms
                retry_started_ms=$(date +%s%3N 2>/dev/null || date +%s000)
                record_runner_event "$job_id" "cli_process_started" "running" "claude_code_work" "$current_model" "$effective_model" "$job_size" "0" "{\"attempt\":$((attempt+1)),\"total_attempts\":${total_attempts},\"cycle\":${cycle_num},\"runner_kind\":\"codex_cli\",\"pid\":${claude_pid},\"worker_pid\":${claude_pid},\"worker_start_ticks\":$(runner_json_int_or_null "$(runner_proc_start_ticks "$claude_pid")"),\"nice_requested\":${_worker_nice},\"nice_applied\":${_worker_nice_applied},\"executor_host\":\"${RUNNER_HOSTNAME}\",\"retry\":${_codex_retry},\"workdir\":\"${workdir}\"}"
                wait_runner_cli_process "$job_id" "$claude_pid" "$output_file" "$err_file" "$current_model" "$effective_model" "$job_size" "$((attempt+1))" "$total_attempts" "$cycle_num" "codex_cli" "$retry_started_ms" "$_codex_retry" || exit_code=$?
                runner_record_worker_remote_head "$job_id" "$worktree_dir" "$pre_exec_sha"
                runner_children_cpu_ms; _cpu_end_ms="$RUNNER_CPU_MS"
            done
            if [[ $_codex_retry -ge 12 && $exit_code -ne 0 ]]; then
                log "  CODEX_CONN_EXHAUSTED job=$job_id retries=12(60s) → next model"
                db_update "UPDATE pipeline_jobs SET review_feedback=COALESCE(review_feedback,'') || E'\n[Codex] ${current_model} 연결실패 12회(60초) → 다음 모델 폴백' WHERE job_id='${job_id}';"
            fi
        fi

        # Antigravity instruction temp file 정리
        [[ -f "${ARTIFACT_DIR}/.agy_instr_${job_id}.txt" ]] && rm -f "${ARTIFACT_DIR}/.agy_instr_${job_id}.txt"
        # LiteLLM instruction temp file 정리
        [[ -f "${ARTIFACT_DIR}/.litellm_instr_${job_id}.txt" ]] && rm -f "${ARTIFACT_DIR}/.litellm_instr_${job_id}.txt"
        [[ -f "/root/aads/aads-server/app/data/.litellm_instr_${job_id}.txt" ]] && rm -f "/root/aads/aads-server/app/data/.litellm_instr_${job_id}.txt"
        [[ -f "/root/aads/aads-server/scripts/.litellm_instr_${job_id}.txt" ]] && rm -f "/root/aads/aads-server/scripts/.litellm_instr_${job_id}.txt"

        # 방어: Codex 출력 실패 감지
        if [[ $exit_code -eq 0 && "$current_model" == codex:* ]]; then
            if grep -qE "^(FAILED|ERROR):" "$output_file" 2>/dev/null; then
                exit_code=1
                log "  CODEX_CONTENT_FAIL job=$job_id: output contains failure marker"
            fi
        fi
        # 방어: LiteLLM 출력에 FAILED:/ERROR: 포함 시 강제 실패 처리
        if [[ $exit_code -eq 0 && "$current_model" == litellm:* ]]; then
            if grep -qE "^(FAILED|ERROR):" "$output_file" 2>/dev/null; then
                exit_code=1
                log "  LITELLM_CONTENT_FAIL job=$job_id: output contains failure marker"
            fi
        fi

        # 방어: Antigravity 출력에 FAILED:/ERROR: 포함 시 강제 실패 처리
        if [[ $exit_code -eq 0 && "$current_model" == antigravity:* ]]; then
            if grep -qE "^(FAILED|ERROR):" "$output_file" 2>/dev/null; then
                exit_code=1
                log "  ANTIGRAVITY_CONTENT_FAIL job=$job_id: output contains failure marker"
            fi
        fi

        local attempt_finished_ms attempt_duration_ms
        attempt_finished_ms=$(date +%s%3N 2>/dev/null || date +%s000)
        attempt_duration_ms=$((attempt_finished_ms - attempt_started_ms))
        case "$runner_kind" in
            claude_cli) record_runner_cli_usage "$job_id" "$runner_kind" "$output_file" "$token_slot" "${claude_cli_model:-$current_model}" "$exit_code" "$attempt_duration_ms" ;;
            codex_cli) record_runner_cli_usage "$job_id" "$runner_kind" "$output_file" "" "${current_model#codex:}" "$exit_code" "$attempt_duration_ms" ;;
        esac
        if [[ "$runner_kind" == "claude_cli" && $exit_code -eq 0 ]]; then
            local _receipt_model=""
            _receipt_model=$(runner_claude_receipt_model "$output_file")
            if [[ -n "$_receipt_model" ]]; then
                effective_model="$_receipt_model"
                if [[ "$_receipt_model" == "${claude_cli_model:-}" ]]; then
                    log "  MODEL_RECEIPT job=$job_id requested=$current_model receipt=$_receipt_model"
                else
                    log "  MODEL_RECEIPT_MISMATCH job=$job_id requested=$current_model cli_model=${claude_cli_model:-} receipt=$_receipt_model"
                fi
            else
                log "  MODEL_RECEIPT_MISSING job=$job_id requested=$current_model → actual_model=unverified 유지"
            fi
        fi
        local _attempt_cpu_json _total_cpu_json
        _attempt_cpu_json=$(runner_cpu_seconds_json "$_cpu_start_ms" "$_cpu_end_ms")
        if [[ "$_attempt_cpu_json" != "null" ]]; then
            _job_cpu_ms_total=$((_job_cpu_ms_total + _cpu_end_ms - _cpu_start_ms))
            _job_cpu_measured=true
        fi
        _total_cpu_json=null
        [[ "$_job_cpu_measured" == "true" ]] && _total_cpu_json=$(runner_cpu_seconds_json 0 "$_job_cpu_ms_total")
        record_runner_event "$job_id" "model_attempt_completed" "running" "claude_code_work" "$current_model" "$effective_model" "$job_size" "$attempt_duration_ms" "{\"attempt\":$((attempt+1)),\"exit_code\":${exit_code},\"success\":$([[ $exit_code -eq 0 ]] && echo true || echo false),\"cpu_seconds\":${_attempt_cpu_json},\"cpu_seconds_total\":${_total_cpu_json},\"run_s\":$((${EPOCHSECONDS:-$(date +%s)} - _job_started_epoch)),\"executor_host\":\"${RUNNER_HOSTNAME}\",\"control_host\":\"${RUNNER_HOST_NAME}\",\"nice_requested\":${_worker_nice},\"nice_applied\":${_worker_nice_applied}}"

        if [[ $exit_code -eq 0 ]]; then
            # actual_model 기록 — CEO가 어떤 모델이 실행했는지 추적 (2026-04-14)
            db_update "UPDATE pipeline_jobs SET actual_model='${effective_model}', updated_at=NOW() WHERE job_id='${job_id}';"
            record_runner_event "$job_id" "actual_model_selected" "running" "claude_code_work" "$current_model" "$effective_model" "$job_size" "$attempt_duration_ms" "{\"attempt\":$((attempt+1)),\"cycle\":${cycle_num}}"
            log "  ACTUAL_MODEL job=$job_id configured=$current_model actual=$effective_model"
            break
        fi

        attempt=$((attempt + 1))
        if [[ $attempt -lt $total_attempts ]]; then
            local next_model="${MODEL_CYCLE[$attempt]}"
            local next_token="${TOKEN_CYCLE[$attempt]}"
            # 슬롯 번호가 곧 llm_api_keys 의 계정이다. 예전 고정 라벨
            # (계정1=Naver/계정2=Gmail)은 슬롯이 4개로 늘면서 사실과 어긋난다.
            local acct_label="계정${next_token}"
            local wait_sec=$(( 3 + attempt * 2 ))  # 5초~15초 점진 증가
            log "  RETRY job=$job_id attempt=$((attempt+1))/$total_attempts next=$next_model($acct_label) wait=${wait_sec}s exit=$exit_code"
            sleep "$wait_sec"
        fi
    done

    if (( codex_started )); then
        if ! codex_base_after=$(runner_codex_sync_base "$main_workdir") ||
           ! runner_codex_rebase_changed_base "$workdir" "$worktree_dir" "${codex_base_before:-$pre_exec_sha}" "$codex_base_after"; then
            _fail_job "$job_id" "$session_id" "codex_base_sync_failed" "Codex 종료 후 기준 동기화 실패; worktree 보존"
            _release_work_lock "$project" "$job_id" "$parallel_group"
            return 1
        fi
        pre_exec_sha="$codex_base_after"
    fi

    # CLI 자식 PID 대신 post-processing을 수행하는 job subshell PID를 추적한다.
    # watchdog이 review/diff 처리 중인 작업도 정확히 종료할 수 있어야 한다.
    db_update "UPDATE pipeline_jobs SET runner_pid=${BASHPID} WHERE job_id='${job_id}' AND status='running';"
    if [[ "$(get_job_status "$job_id")" != "running" ]]; then
        log "  POST_PROCESS_ABORTED_TERMINAL job=$job_id"
        _release_work_lock "$project" "$job_id" "$parallel_group"
        return 1
    fi

    local output=""
    [[ -f "$output_file" ]] && output=$(head -c 50000 "$output_file")

    if [[ $exit_code -ne 0 ]]; then
        # 에러 분류 (classify_error)
        local error_type
        error_type=$(classify_error "$exit_code" "$err_file" "$output_file")
        log "  FAIL job=$job_id exit=$exit_code type=$error_type attempts=$((attempt))"

        case "$error_type" in
            invalid_refresh_token|login_required|auth_expired)
                persist_auth_recovery "$job_id" "awaiting_user_auth" "$error_type" "$attempt"
                ;;
            auth_recovery_pending)
                persist_auth_recovery "$job_id" "auth_recovery_pending" "pc_agent_unavailable" "$attempt"
                ;;
        esac

        local err_content=""
        [[ -f "$err_file" ]] && err_content=$(tail -c 2000 "$err_file")
        local out_tail=""
        [[ -f "$output_file" ]] && out_tail=$(tail -100 "$output_file" | head -c 2000)

        local safe_output safe_feedback safe_error_detail
        safe_output=$(sql_escape "$output")
        safe_feedback=$(sql_escape "exit=$exit_code type=$error_type (${attempt}회 시도)
--- stderr (마지막 2KB) ---
$err_content
--- stdout (마지막 100줄) ---
$out_tail")
        local error_detail_msg="${error_type}"
        if [[ "$error_type" == *": "* ]]; then
            :
        elif [[ -n "$err_content" ]]; then
            local first_line
            first_line=$(printf '%s\n' "$err_content" | head -1 | tr '\r' ' ' | head -c 80)
            if [[ -n "${first_line//[[:space:]]/}" ]]; then
                error_detail_msg="${error_type}: ${first_line}"
            fi
        fi
        safe_error_detail=$(sql_escape "$error_detail_msg")

        # DB UPDATE 보다 먼저 산출물 ref 를 고정한다. 순서가 반대면 runner_artifact_commit_sql 이 빈 조각을 내서
        # commit_hash 가 비고, 이후 _preserve_worktree_patch 는 ref 만 고정해 원격 ref 와 DB 가 어긋난다.
        runner_artifact_pin "$job_id" "${worktree_dir:-/tmp/aads-wt-${job_id}}" "${pre_exec_sha:-}" || true
        db_update "UPDATE pipeline_jobs SET status='error', phase='error',
                   $(runner_artifact_commit_sql "$job_id")error_detail=${safe_error_detail},
                   result_output=${safe_output},
                   review_feedback=COALESCE(review_feedback,'') || E'\n' || ${safe_feedback},
                   completed_at=NOW(), updated_at=NOW() WHERE job_id='${job_id}';"
        record_runner_event "$job_id" "job_terminal" "error" "error" "$job_model" "" "$job_size" "" "{\"error_detail\":\"${error_type}\",\"exit_code\":${exit_code},\"attempts\":${attempt}}"
        post_to_chat "$session_id" "❌ [Pipeline Runner] 작업 실패 (${error_type}, exit=$exit_code, ${attempt}회 시도): ${err_content:0:500}"
        record_actual_changed_files "$job_id" "" "$worktree_dir" "$parallel_group"
        _release_work_lock "$project" "$job_id" "$parallel_group"
        _cleanup_artifacts "$job_id"
        # worktree 정리
        _reap_job_temp_pg "$job_id" || true
        _reap_job_test_containers "$job_id" || true
        if [[ -d "/tmp/aads-wt-${job_id}" ]]; then
            _preserve_worktree_patch "$job_id" "/tmp/aads-wt-${job_id}" "${pre_exec_sha:-}"
            cd "${main_workdir:-/tmp}"
            git worktree remove "/tmp/aads-wt-${job_id}" --force 2>/dev/null || rm -rf "/tmp/aads-wt-${job_id}" 2>/dev/null || true
            log "  WORKTREE_CLEANUP: /tmp/aads-wt-${job_id}"
        fi
        _notify_ai "$job_id"
        promote_next_queued "$project"
        _current_job_id=""
        _current_session_id=""
        rm -f /tmp/.pipeline_current_job
        return 1
    fi

    log "  DONE Phase1 job=$job_id"

    # v2.2: committed(Claude가 커밋한 변경) + uncommitted diff 모두 캡처
    cd "$workdir"
    # v2.3 (2026-09-14, ACCT-FLOWMAP 반복 no_changes 원인 수정):
    # git diff/git diff HEAD는 untracked 신규 파일의 내용을 보여주지 않는다.
    # "새 디렉터리에 새 파일만 추가" 지시를 따른 job은 전부 untracked라서
    # 실제로 파일을 만들었어도 git_diff가 항상 비어 no_changes로 오판된다.
    # intent-to-add(-N)로 신규 파일을 표시해 git diff가 내용을 포함하게 한다.
    local _new_untracked=""
    # 2026-10-03: ls-files 는 -z / core.quotePath=false 로만 다룬다(_intent_to_add_nul 주석 참조).
    _new_untracked=$(git -c core.quotePath=false ls-files --others --exclude-standard 2>/dev/null) || true
    if [[ -n "$_new_untracked" ]]; then
        git -c core.quotePath=false ls-files -z --others --exclude-standard 2>/dev/null | _intent_to_add_nul -N || true
    fi
    # v2.4 (2026-09-15, ACCT-FLOWMAP 5연속 no_changes 원인 수정):
    # v2.3 의 intent-to-add 는 --exclude-standard 를 쓴다. 그런데 진아실장 저장소는
    # .gitignore 17번째 줄이 '*' 인 화이트리스트 방식이라(!채팅앱/**/*.html 처럼 되살린다),
    # Claude 가 새로 만든 산출물이 전부 ignored 로 걸러져 한 건도 잡히지 않았다.
    # run c/d/e 는 Write 를 실제로 성공시켰는데도 changed_files=0 으로 오판돼
    # cancelled 처리되고 워크트리째 삭제됐다(2026-09-14 세션 로그 실측).
    #
    # 표준 목록이 비었을 때만, 워크트리 생성 시각(.git 파일 mtime)보다 새 파일을
    # 파일시스템에서 직접 찾아 -f 로 intent-to-add 한다. 표준 목록이 비지 않는
    # 일반 저장소(AADS/KIS/GO100/SF/NTV2)에서는 이 블록이 아예 실행되지 않으므로
    # 기존 동작에 영향이 없다.
    # v2.5 (2026-09-19, runner-48377212 반려 원인 수정):
    # v2.4 는 "표준 목록이 비지 않는 일반 저장소에서는 이 블록이 실행되지 않는다"고
    # 가정했지만 틀렸다. 추적 파일만 고친 job 은 일반 저장소에서도 표준 목록이 비므로
    # 블록이 그대로 돌고, --exclude-standard 없는 git ls-files --others 가
    # .pytest_cache/ · .ruff_cache/ 같은 .gitignore 된 테스트 캐시를 긁어 add -fN 했다.
    # 그 결과 runner-48377212 는 변경 15개 중 8개가 캐시 파일이 되어 리뷰에서
    # REQUEST_CHANGES(0.655) 로 반려됐다(runner.log UNTRACKED_IGNORED_RESCUE files=8).
    # 이 rescue 는 .gitignore 가 '*' 화이트리스트인 저장소(ACCT) 전용이므로,
    # "처음 보는 이름의 파일조차 ignored 로 걸리는 저장소" 일 때만 돌도록 게이트를 건다.
    local _whitelist_ignore_repo=0
    if printf '%s\n' "__aads_ignore_probe_$$" | git check-ignore --stdin -q 2>/dev/null; then
        _whitelist_ignore_repo=1
    fi
    # ACCT 가 aads-server 저장소(일반 .gitignore)로 옮겨 오면 '*' 화이트리스트 전제가 없으므로 rescue 를 건너뛴다.
    if [[ -z "${_new_untracked//[[:space:]]/}" && -n "${worktree_dir:-}" && -e "${worktree_dir}/.git" && $_whitelist_ignore_repo -eq 1 ]] \
        && ! acct_repo_is_aads_server "${project:-}" "${main_workdir:-}" 2>/dev/null; then
        # --exclude-standard 를 뺀 untracked 목록에서 시작한다. 갓 만든 워크트리에는
        # 추적 파일만 체크아웃돼 있으므로 여기 남는 것은 이번 작업이 만든 파일뿐이다.
        # 그래도 안전하게 워크트리 생성시각(.git mtime)보다 새 것만 통과시킨다.
        # find 단독으로 훑으면 체크아웃된 추적 파일이 전부 걸려 200개 상한을 잡아먹는다.
        local _ignored_cand=""
        _ignored_cand=$(git -c core.quotePath=false ls-files --others 2>/dev/null \
            | grep -vE '(^|/)(node_modules|__pycache__|\.venv|venv|dist|build|\.next)/' \
            | grep -vE '(^|/)\.[A-Za-z0-9_.-]+_cache/' \
            | grep -vE '(^|/)(\.git|\.tox|\.nox|\.eggs|\.idea|\.vscode|\.turbo|htmlcov|coverage|\.gradle|target)/' \
            | grep -vE '(^|/)(\.coverage|\.DS_Store|coverage\.xml|\.runner_full_diff\.patch)$' \
            | grep -vE '\.(pyc|pyo|pyd|log|orig|rej|bak|swp|tmp)$') || true
        local _ignored_new=""
        if [[ -n "${_ignored_cand//[[:space:]]/}" ]]; then
            _ignored_new=$(printf '%s\n' "$_ignored_cand" | while IFS= read -r _f; do
                [[ -n "$_f" && -f "$_f" && "$_f" -nt "${worktree_dir}/.git" ]] && printf '%s\n' "$_f"
            done | head -200) || true
        fi
        if [[ -n "${_ignored_new//[[:space:]]/}" ]]; then
            log "  UNTRACKED_IGNORED_RESCUE job=$job_id files=$(printf '%s\n' "$_ignored_new" | sed '/^$/d' | wc -l) — .gitignore 에 가려진 신규 산출물 복구"
            printf '%s\n' "$_ignored_new" | sed '/^$/d' | tr '\n' '\0' | _intent_to_add_nul -fN || true
            _new_untracked="$_ignored_new"
        fi
    fi
    # ALLOWED_FILES 에 명시된 ignore 대상 파일은 AI 검수가 보는 diff 에도 들어가야 한다(커밋 단계의 git add -f 와 같은 대상).
    stage_allowed_ignored_files "$job_id" "${worktree_dir:-$workdir}" "$instruction" -fN
    local git_diff=""
    local _current_head=""
    _current_head=$(git rev-parse HEAD 2>/dev/null) || _current_head=""
    runner_artifact_pin "$job_id" "$worktree_dir" "$pre_exec_sha" || true
    # git_diff 캡처 규칙은 SHARED-BLOCK(job_diff_contract)에만 둔다. 스위퍼가
    # review_hold 워크트리를 다시 읽어 같은 diff 인지 판정할 때 여기와 한 글자도
    # 다르면 멀쩡한 산출물이 drift 로 폐기된다.
    git_diff=$(capture_job_diff_text "$workdir" "$pre_exec_sha")
    if [[ "$git_diff" == *"# [untracked-fallback] "* ]]; then
        log "  DIFF_UNTRACKED_FALLBACK job=$job_id — intent-to-add 누락 신규 파일을 git_diff 에 직접 포함 (러너 코드/git 버전 확인 필요)"
    fi
    local actual_changed_files=""
    if [[ -n "$pre_exec_sha" && -n "$_current_head" && "$pre_exec_sha" != "$_current_head" ]]; then
        actual_changed_files=$(git -c core.quotePath=false diff --name-only "${pre_exec_sha}..${_current_head}" 2>/dev/null) || true
        local _uncommitted_files=""
        _uncommitted_files=$(git -c core.quotePath=false diff --name-only HEAD 2>/dev/null) || true
        [[ -n "$_uncommitted_files" ]] && actual_changed_files="${actual_changed_files}
${_uncommitted_files}"
    else
        actual_changed_files=$(git -c core.quotePath=false diff --name-only HEAD 2>/dev/null) || true
    fi
    local _untracked_files=""
    _untracked_files=$(git -c core.quotePath=false ls-files --others --exclude-standard 2>/dev/null) || true
    [[ -n "$_untracked_files" ]] && actual_changed_files="${actual_changed_files}
${_untracked_files}"
    actual_changed_files=$(printf '%s\n' "$actual_changed_files" | sed '/^[[:space:]]*$/d' | sort -u)
    record_actual_changed_files "$job_id" "$actual_changed_files" "$worktree_dir" "$parallel_group"

    # 같은 이유로 ${git_diff//[[:space:]]/} 를 쓰지 않는다 — 43KB 에 11초다.
    if [[ ! "$git_diff" =~ [^[:space:]] ]]; then
        # AADS-RUNNER-NOCHANGES-GUARD-P1-R5 (2026-09-18): diff 0건이 "진짜 변경 없음"인지
        # "커밋 직전 레이스"인지 즉시 구분할 수 없다. runner-71bc9b4e 실측에서는 이 판정
        # 77초 뒤에 커밋이 origin/main 에 나타났다 — 기본 5회 × 25초 = 125초 재확인으로
        # 이 레이스를 덮는다. 재시도 중 diff 가 생기면 정상 경로로 빠져나간다.
        local _recheck_attempt=0
        local _recheck_max="${NO_CHANGES_RECHECK_MAX_ATTEMPTS:-5}"
        local _recheck_sleep="${NO_CHANGES_RECHECK_SLEEP_SECONDS:-25}"
        local _recheck_start_ts
        _recheck_start_ts=$(date +%s)
        local _recheck_signaled=0
        trap '_recheck_signaled=1' TERM INT
        while [[ "$_recheck_attempt" -lt "$_recheck_max" ]]; do
            _recheck_attempt=$((_recheck_attempt + 1))
            sleep "$_recheck_sleep"
            if [[ "$_recheck_signaled" -eq 1 ]]; then
                trap - TERM INT
                log "  NO_CHANGES_RECHECK_SIGNALED job=$job_id attempt=$_recheck_attempt"
                return 130
            fi
            cd "$workdir"
            _current_head=$(git rev-parse HEAD 2>/dev/null) || _current_head=""
            git_diff=$(capture_job_diff_text "$workdir" "$pre_exec_sha")
            if [[ "$git_diff" =~ [^[:space:]] ]]; then
                break
            fi
        done
        trap - TERM INT
        if [[ "$git_diff" =~ [^[:space:]] ]]; then
            local _recheck_elapsed=$(( $(date +%s) - _recheck_start_ts ))
            log "  NO_CHANGES_RECHECK_RECOVERED job=$job_id attempts=$_recheck_attempt elapsed=${_recheck_elapsed}s"
            actual_changed_files=$(git -c core.quotePath=false diff --name-only "${pre_exec_sha}..${_current_head}" 2>/dev/null) || true
            local _uncommitted_files=""
            _uncommitted_files=$(git -c core.quotePath=false diff --name-only HEAD 2>/dev/null) || true
            [[ -n "$_uncommitted_files" ]] && actual_changed_files="${actual_changed_files}
${_uncommitted_files}"
            _untracked_files=$(git -c core.quotePath=false ls-files --others --exclude-standard 2>/dev/null) || true
            [[ -n "$_untracked_files" ]] && actual_changed_files="${actual_changed_files}
${_untracked_files}"
            actual_changed_files=$(printf '%s\n' "$actual_changed_files" | sed '/^[[:space:]]*$/d' | sort -u)
            record_actual_changed_files "$job_id" "$actual_changed_files" "$worktree_dir" "$parallel_group"
        fi
    fi

    if [[ ! "$git_diff" =~ [^[:space:]] ]]; then
        local _recheck_elapsed=$(( $(date +%s) - _recheck_start_ts ))
        log "  NO_CHANGES_RECHECK_EXHAUSTED job=$job_id attempts=${_recheck_attempt} elapsed=${_recheck_elapsed}s"
        # VERIFY_ONLY 는 read-only 조기 done 보다 먼저 판정한다 — MODE: READ_ONLY 와 함께여도 fail-closed 가 우선.
        if ! is_verify_only_instruction "$instruction" && is_read_only_instruction "$instruction" && [[ -n "${output//[[:space:]]/}" ]]; then
            log "  NO_CHANGES_READ_ONLY job=$job_id target=$target_repo — done 처리"
            db_update "UPDATE pipeline_jobs SET status='done', phase='done',
                       error_detail=NULL,
                       result_output=$(sql_escape "$output"),
                       git_diff='',
                       review_feedback=COALESCE(review_feedback,'') || E'\n[Runner Guard] read-only 작업 완료 — 변경사항 0건이 정상 조건',
                       completed_at=NOW(), updated_at=NOW()
                       WHERE job_id='${job_id}';"
            record_runner_event "$job_id" "job_terminal" "done" "done" "$job_model" "" "$job_size" "" "{\"read_only\":true,\"changed_files\":0}"
            runner_handover_record "$job_id" "done"
            post_to_chat "$session_id" "✅ [Pipeline Runner] read-only 작업 완료: $job_id — 변경사항 없이 실행 결과를 저장했습니다.

\`\`\`
${output:0:1500}
\`\`\`"
            _release_work_lock "$project" "$job_id" "$parallel_group"
            _cleanup_artifacts "$job_id"
            _reap_job_temp_pg "$job_id" || true
            _reap_job_test_containers "$job_id" || true
            if [[ -d "$worktree_dir" ]]; then
                cd "${main_workdir:-/tmp}"
                git worktree remove "$worktree_dir" --force 2>/dev/null || rm -rf "$worktree_dir" 2>/dev/null || true
                log "  WORKTREE_CLEANUP: $worktree_dir"
            fi
            promote_next_queued "$project"
            _current_job_id=""
            _current_session_id=""
            rm -f /tmp/.pipeline_current_job
            return 0
        fi
        if is_deploy_only_instruction "$instruction"; then
            log "  DEPLOY_ONLY_BYPASS job=$job_id target=$target_repo — no_changes 게이트 우회, 정상 진행"
            record_runner_event "$job_id" "deploy_only_bypass" "running" "no_changes_bypass" "$job_model" "" "$job_size" "" "{\"deploy_only\":true,\"changed_files\":0}"
        else
            # 케이스 B (커밋 누락): 재확인까지 diff 는 0건이지만 워크트리에 미커밋
            # 변경이 남아있으면 "진짜 변경 없음"이 아니다 — no_changes 로 종결하면
            # 그 패치가 워크트리 삭제와 함께 소실된다(2026-09-18 4건 실측).
            local _dirty_status=""
            _dirty_status=$(git status --porcelain 2>/dev/null) || true
            if [[ -n "${_dirty_status//[[:space:]]/}" ]]; then
                log "  UNCOMMITTED_WORKTREE_CHANGES job=$job_id worktree=$worktree_dir"
                local _dirty_detail
                _dirty_detail=$(printf 'worktree=%s\n%s' "$worktree_dir" "$(printf '%s\n' "$_dirty_status" | head -20)")
                db_update "UPDATE pipeline_jobs SET status='error', phase='error',
                           error_detail='uncommitted_worktree_changes',
                           result_output=$(sql_escape "$output"),
                           review_feedback=COALESCE(review_feedback,'') || E'\n[Runner Guard] 파일은 수정됐으나 커밋되지 않음 — 워크트리 보존, 회수 필요\n' || $(sql_escape "$_dirty_detail"),
                           completed_at=NOW(), updated_at=NOW() WHERE job_id='${job_id}';"
                record_runner_event "$job_id" "job_terminal" "error" "error" "$job_model" "" "$job_size" "" "{\"error_detail\":\"uncommitted_worktree_changes\"}"
                post_to_chat "$session_id" "🔴 [Pipeline Runner] 커밋 누락 감지: $job_id — 워크트리(${worktree_dir})에 미커밋 변경이 남아있어 회수가 필요합니다.

\`\`\`
$(printf '%s\n' "$_dirty_status" | head -20)
\`\`\`"
                _release_work_lock "$project" "$job_id" "$parallel_group"
                _cleanup_artifacts "$job_id"
                _preserve_worktree_patch "$job_id" "$worktree_dir" "${pre_exec_sha:-}"
                _notify_ai "$job_id"
                promote_next_queued "$project"
                _current_job_id=""
                _current_session_id=""
                rm -f /tmp/.pipeline_current_job
                return 1
            fi
            # VERIFY_ONLY: 검증 명령(self-verify)이 실제로 모두 rc=0 이면 변경 없음이 정상 결과다.
            # self-verify 는 이 분기 뒤(AI 검수 단계)에서 돌기 때문에 여기서 먼저 실행한다.
            local _vo=0 _vo_outcome="" _vo_status="" _vo_phase="" _vo_detail="" _vo_reason="" _vo_n=0 _vo_ran=0
            if is_verify_only_instruction "$instruction"; then
                _vo=1
                _vo_outcome=$(verify_only_decide_no_changes "$instruction" "$worktree_dir" "$job_id" "$session_id")
                IFS='|' read -r _vo_status _vo_phase _vo_detail _vo_reason _vo_n _vo_ran <<<"$_vo_outcome"
                if [[ "$_vo_status" != done ]]; then
                    record_runner_event "$job_id" "verify_only_unverified" "running" "no_changes" "$job_model" "" "$job_size" "" "$(python3 -c 'import json,sys; print(json.dumps({"reason":sys.argv[1],"n_cmds":int(sys.argv[2])}))' "$_vo_reason" "${_vo_n:-0}")" || true
                fi
                log "  VERIFY_ONLY_NO_CHANGES job=$job_id outcome=${_vo_status}/${_vo_phase} ran=${_vo_ran} n=${_vo_n} reason=${_vo_reason}"
            fi
            if [[ "$_vo_status" == done ]]; then
                db_update "UPDATE pipeline_jobs SET status='done', phase='verify_only_passed',
                           error_detail=NULL,
                           result_output=$(sql_escape "$output"),
                           review_feedback=COALESCE(review_feedback,'') || E'\n[Runner Guard] VERIFY_ONLY — 검증 명령 rc=0, 변경 없음으로 정상 종결',
                           completed_at=NOW(), updated_at=NOW() WHERE job_id='${job_id}';"
                record_runner_event "$job_id" "job_terminal" "done" "verify_only_passed" "$job_model" "" "$job_size" "" "{\"reason\":\"verify_only_passed\",\"changed_files\":0}"
                runner_handover_record "$job_id" "done"
                post_to_chat "$session_id" "✅ 읽기 전용 검증 통과: $job_id — 검증 명령이 모두 rc=0 이고 변경사항은 없습니다."
                _release_work_lock "$project" "$job_id" "$parallel_group"
                _cleanup_artifacts "$job_id"
                _reap_job_temp_pg "$job_id" || true
                _reap_job_test_containers "$job_id" || true
                if [[ -d "$worktree_dir" ]]; then
                    cd "${main_workdir:-/tmp}"
                    git worktree remove "$worktree_dir" --force 2>/dev/null || rm -rf "$worktree_dir" 2>/dev/null || true
                    log "  WORKTREE_CLEANUP: $worktree_dir"
                fi
                _notify_ai "$job_id"
                promote_next_queued "$project"
                _current_job_id=""
                _current_session_id=""
                rm -f /tmp/.pipeline_current_job
                return 0
            fi
            log "  NO_CHANGES job=$job_id target=$target_repo — awaiting_approval 차단, cancelled 처리"
            local no_change_reason="no_changes"
            if [[ -f "$output_file" ]]; then
                local out_first
                out_first=$(head -1 "$output_file" 2>/dev/null | tr '\r' ' ' | head -c 60)
                if [[ -n "${out_first//[[:space:]]/}" ]]; then
                    no_change_reason="no_changes: ${out_first}"
                fi
            fi
            if [[ "$_vo" == 1 ]]; then
                no_change_reason="$(verify_only_error_detail "${_vo_detail:-no_changes: verify_only_unverified}" "$(runner_no_changes_reason "$current_model" "$output_file" "$err_file" "$_vo_reason")")"
            else
                local _git_no_changes_reason
                _git_no_changes_reason=$(runner_no_changes_reason "$current_model" "$output_file" "$err_file" "")
                [[ -z "$_git_no_changes_reason" ]] || no_change_reason=$(verify_only_error_detail "$no_change_reason" "$_git_no_changes_reason")
            fi
            db_update "UPDATE pipeline_jobs SET status='cancelled', phase='no_changes',
                       error_detail=$(sql_escape "$no_change_reason"),
                       result_output=$(sql_escape "$output"),
                       review_feedback=COALESCE(review_feedback,'') || E'\n[Runner Guard] 변경사항 0건 — 실제 대상 저장소에 반영된 diff가 없어 승인 대기로 보내지 않음',
                       completed_at=NOW(), updated_at=NOW() WHERE job_id='${job_id}';"
            record_runner_event "$job_id" "job_terminal" "cancelled" "no_changes" "$job_model" "" "$job_size" "" "{\"reason\":\"no_changes\",\"changed_files\":0}"
            post_to_chat "$session_id" "⚠️ [Pipeline Runner] 변경사항 0건으로 작업 종결: $job_id — 실제 대상 저장소(${target_repo})에 diff가 없어 승인 대기로 보내지 않았습니다."
            _release_work_lock "$project" "$job_id" "$parallel_group"
            _cleanup_artifacts "$job_id"
            _reap_job_temp_pg "$job_id" || true
            _reap_job_test_containers "$job_id" || true
            if [[ -d "$worktree_dir" ]]; then
                cd "${main_workdir:-/tmp}"
                git worktree remove "$worktree_dir" --force 2>/dev/null || rm -rf "$worktree_dir" 2>/dev/null || true
                log "  WORKTREE_CLEANUP: $worktree_dir"
            fi
            _notify_ai "$job_id"
            promote_next_queued "$project"
            _current_job_id=""
            _current_session_id=""
            rm -f /tmp/.pipeline_current_job
            return 1
        fi
    fi

    # ═══ AI Reviewer 단계 — CEO 승인 전 독립 AI 리뷰 ═══
    # git_diff 는 DB 저장 상한(45-50KB)으로 잘려 있을 수 있다. 잘린 채로
    # review_failed 등에서 워크트리가 삭제되면 git apply 로 복구할 방법이
    # 없다(runner-1f09e9e5, 저장 48,400자 = 상한 절단 실측). 잘렸으면 전량을
    # 파일로 남긴다.
    # 리뷰어에게 "잘렸다"는 사실을 알리는 앞머리 — 캡처와 같은 워크트리 상태에서(검수 전
    # 커밋·.runner_full_diff.patch 생성 이전) 계산한다. DB git_diff 에는 섞지 않는다.
    local review_diff_prefix=""
    review_diff_prefix=$(build_review_diff_prefix "$workdir" "$pre_exec_sha" "$git_diff") || review_diff_prefix=""
    if [[ -n "$review_diff_prefix" ]]; then
        log "  REVIEW_DIFF_TRUNCATED_NOTICE job=$job_id — 리뷰 입력에 절단 고지 + DIFFSTAT 동봉"
    fi
    # DIFF_BODY:withhold — 저장·게시용 값만 요약으로 바꾼다. 리뷰 입력은 git_diff 원본을 쓴다.
    local diff_body_withheld="false" stored_git_diff="$git_diff"
    if instruction_withholds_diff_body "$instruction"; then
        diff_body_withheld="true"
        stored_git_diff=$(withhold_diff_body "$git_diff")
        log "  DIFF_BODY_WITHHELD job=$job_id — diff 본문 대신 파일 통계·해시를 저장"
    fi
    _persist_full_diff_if_truncated "$job_id" "$worktree_dir" "$pre_exec_sha" "$_current_head" "$git_diff" "$diff_body_withheld"

    # 리뷰 판정과 산출물 보존을 분리한다. 리뷰가 실패하거나 인프라 장애로
    # review_hold 에 머물러도 이 SHA 로 결과를 복구할 수 있어야 한다.
    # 변경사항 0건은 위 no_changes 경로에서 이미 종결되므로 빈 커밋은 만들지 않는다.
    stage_allowed_ignored_files "$job_id" "${worktree_dir:-$workdir}" "$instruction" -f
    local approval_commit_sha=""
    approval_commit_sha=$(commit_job_worktree_for_approval "$job_id" "$session_id" "$worktree_dir" "$main_workdir" "$instruction" "$pre_exec_sha") || {
        _release_work_lock "$project" "$job_id" "$parallel_group"
        # provenance/scope 실패의 원본 .out/.err와 worktree는 후속 검수를 위해 보존한다.
        promote_next_queued "$project"
        _current_job_id=""
        _current_session_id=""
        rm -f /tmp/.pipeline_current_job
        return 1
    }
    # 방어: 함수 계약(stdout=SHA 전용)이 다른 경로에서 깨져 로그 줄이
    # 섞여 들어와도, 캡처값 안에 40자 hex 가 있으면 그것만 취해 살린다.
    local _raw_approval_commit_sha="$approval_commit_sha"
    approval_commit_sha=$(printf '%s' "$approval_commit_sha" | tr -d '\r' | grep -oE '[0-9a-f]{40}' | tail -n1) || true
    if [[ "$approval_commit_sha" != "$_raw_approval_commit_sha" ]]; then
        log "  APPROVAL_SHA_STDOUT_SANITIZED job=$job_id"
    fi
    if [[ -z "$approval_commit_sha" || "$(git -C "$worktree_dir" rev-parse HEAD 2>/dev/null || true)" != "$approval_commit_sha" ]]; then
        _fail_job "$job_id" "$session_id" "approval_commit_sha_mismatch" "검수 전 산출물 커밋 SHA와 runner worktree HEAD 불일치"
        _release_work_lock "$project" "$job_id" "$parallel_group"
        return 1
    fi

    local review_verdict="APPROVE"
    local review_score="1.0"
    local review_flag_category=""
    local review_needs_retry="false"
    local review_issues=""
    local review_owner_sql="AND status='running' AND runner_pid=${_job_runner_pid} AND commit_hash='${approval_commit_sha}'"
    review_owner_sql+=" AND runner_host=$(sql_escape "$RUNNER_HOST_NAME")"
    if [[ "$review_owner_epoch" =~ ^[0-9]+$ ]]; then
        review_owner_sql+=" AND (extract(epoch FROM started_at)*1000000)::bigint=$review_owner_epoch"
    fi
    if [[ -n "$git_diff" && ${#git_diff} -gt 10 ]]; then
        if looks_like_git_diff "$git_diff"; then
            log "  AI_REVIEW job=$job_id"
            if ! pre_review_self_verify "$job_id" "$session_id" "$worktree_dir" "$instruction" "$pre_exec_sha"; then
                _release_work_lock "$project" "$job_id" "$parallel_group"
                promote_next_queued "$project"
                return 1
            fi
            if ! pre_review_build_verify "$job_id" "$session_id" "$worktree_dir" "$instruction"; then
                _release_work_lock "$project" "$job_id" "$parallel_group"
                promote_next_queued "$project"
                return 1
            fi
            db_update "UPDATE pipeline_jobs SET phase='ai_review', runner_pid=${BASHPID}, updated_at=NOW()
                       WHERE job_id='${job_id}' $review_owner_sql;"
            if [[ "$(get_job_status "$job_id")" != "running" ]]; then
                log "  AI_REVIEW_ABORTED_TERMINAL job=$job_id"
                _release_work_lock "$project" "$job_id" "$parallel_group"
                return 1
            fi
            local review_response=""
            # diff에서 변경 파일 목록 추출
            local changed_files=""
            changed_files=$(job_diff_changed_files "$git_diff")

            # 미실행·절단 고지는 리뷰 입력 앞에 붙인다. 저장되는 git_diff 는 원본을 유지한다.
            local review_diff="$git_diff"
            if [[ -n "$SELF_VERIFY_NOTICE" ]]; then
                review_diff="${SELF_VERIFY_NOTICE}"$'\n'"${review_diff}"
            fi
            if [[ -n "$review_diff_prefix" ]]; then
                review_diff="${review_diff_prefix}"$'\n'"${review_diff}"
            fi

            if [[ -n "$SELF_VERIFY_PREFIX" ]]; then
                review_diff+=$'\n\n'"${SELF_VERIFY_PREFIX}"
            fi

            # 러너가 검수 전에 직접 만든 커밋 증거. 모든 줄을 줄 머리 '[Runner commit] ' 로 시작시켜
            # 서버가 diff 본문(항상 +/-/공백 머리)과 구분한다. 커밋이 없으면 아무것도 붙이지 않는다.
            local runner_commit_head="" runner_commit_stat="" runner_commit_block=""
            runner_commit_head=$(git -C "$worktree_dir" log -1 --format='%H %s' 2>/dev/null | head -n 1 | tr -d '\r') || runner_commit_head=""
            if [[ "$runner_commit_head" =~ ^[0-9a-f]{40}[[:space:]] ]]; then
                runner_commit_stat=$(git -C "$worktree_dir" show --stat --format= HEAD 2>/dev/null | tail -n 20 | tr -d '\r') || runner_commit_stat=""
                runner_commit_block="[Runner commit] ${runner_commit_head}"
                while IFS= read -r _rc_line; do
                    [[ -n "$_rc_line" ]] && runner_commit_block+=$'\n'"[Runner commit] ${_rc_line}"
                done <<< "$runner_commit_stat"
                review_diff+=$'\n\n'"${runner_commit_block}"
            fi

            # JSON body 생성 (jq 사용)
            local review_body=""

            # 최초 검수도 스위퍼와 같은 durable async 경로를 쓴다. 요청 ID를
            # pipeline_jobs에 먼저 남기므로 슬롯 전환/응답 유실 뒤에도 같은 DB
            # 요청을 다시 폴링하거나 재개할 수 있다. 후보별 timeout과 전체 후보
            # 예산은 서버의 code_reviewer가 분리해서 집행한다.
            local review_http_code=""
            local review_attempt=0
            local review_max_attempts="${AADS_REVIEW_MAX_ATTEMPTS:-3}"
            local review_request_id
            review_request_id=$(cat /proc/sys/kernel/random/uuid)
            db_update "UPDATE pipeline_jobs SET review_request_id='${review_request_id}'::uuid, updated_at=NOW()
                       WHERE job_id='${job_id}' AND status='running' AND phase='ai_review'
                         $review_owner_sql;"
            review_owner_sql+=" AND review_request_id='${review_request_id}'::uuid"
            # 명령 치환 안의 BASHPID는 서브셸 PID이므로 작업 소유 조건을 그대로 재사용한다.
            local stored_review_request_id
            if [[ ! "$review_owner_epoch" =~ ^[0-9]+$ ]] ||
                ! stored_review_request_id=$(db_exec "SELECT review_request_id FROM pipeline_jobs
                        WHERE job_id='${job_id}' AND phase='ai_review' $review_owner_sql;" 2>/dev/null) ||
                [[ "$stored_review_request_id" != "$review_request_id" ]]; then
                log "  AI_REVIEW_REQUEST_OWNERSHIP_LOST job=$job_id"
                _release_work_lock "$project" "$job_id" "$parallel_group"
                return 1
            fi
            review_body=$(jq -n \
                --arg rid "$review_request_id" \
                --arg jid "$job_id" \
                --arg proj "$project" \
                --arg diff "$review_diff" \
                --arg inst "$instruction" \
                --arg files "$changed_files" \
                '{request_id: $rid, job_id: $jid, project: $proj, diff: $diff, instruction: $inst, files_changed: ($files | split(","))}')
            # 정확한 되돌리기(REVERT_OF) — 러너가 patch-id 로 검증했을 때만 플래그를 싣는다.
            local revert_verified=""
            revert_verified=$(revert_of_verified_json "$worktree_dir" "$pre_exec_sha" "$instruction" 2>/dev/null) || revert_verified=""
            if [[ -n "$revert_verified" ]]; then
                # 이 검증 결과를 이번 요청(project·diff·instruction)에 묶는다. 리뷰어가 현재 요청에서 같은
                # 해시를 다시 계산해 맞을 때만 면제하므로, 같은 sha·patch_id 를 다른 diff 에 재사용할 수 없다.
                local _diff_h="" _inst_h=""
                _diff_h=$(printf '%s' "$review_diff" | sha256sum | awk '{print $1}')
                _inst_h=$(printf '%s' "$instruction" | sha256sum | awk '{print $1}')
                revert_verified=$(printf '%s' "$revert_verified" | jq -c --arg p "$project" --arg d "$_diff_h" --arg i "$_inst_h" \
                    '. + {project: $p, diff_sha256: $d, instruction_sha256: $i}') || revert_verified=""
            fi
            if [[ -n "$revert_verified" ]]; then
                # 신뢰 근거: 인증 면제 API 의 요청 본문은 믿지 않으므로 검증 결과를 DB 에 기록하고
                # 리뷰어가 sha·patch_id 가 같을 때만 면제한다(files 도 이 기록의 값을 쓴다).
                local _sq="'" _sq2="''"
                db_update "UPDATE pipeline_jobs SET revert_of_verified='${revert_verified//$_sq/$_sq2}'::jsonb
                           WHERE job_id='${job_id}' $review_owner_sql;"
                review_body=$(printf '%s' "$review_body" | jq -c --argjson rv "$revert_verified" '. + {revert_of_verified: $rv}') \
                    || review_body=$(jq -n --arg rid "$review_request_id" --arg jid "$job_id" --arg proj "$project" --arg diff "$review_diff" --arg inst "$instruction" --arg files "$changed_files" '{request_id: $rid, job_id: $jid, project: $proj, diff: $diff, instruction: $inst, files_changed: ($files | split(","))}')
                log "  REVERT_OF_VERIFIED job=$job_id sha=$(printf '%s' "$revert_verified" | jq -r '.sha[0:12]' 2>/dev/null) — 리뷰 요청에 revert_of_verified 동봉"
            fi
            # Read the complete output file: $output was already head-truncated
            # for legacy RESULT storage and is unsafe as a redaction input.
            local evidence_body=""
            if evidence_body=$(review_body_with_current_result "$review_body" "$output_file"); then
                review_body="$evidence_body"
                if ! record_runner_review_evidence "$review_body" "$worktree_dir" "$pre_exec_sha" \
                    "$approval_commit_sha" "$review_request_id" "$_job_runner_pid" "$review_owner_epoch"; then
                    log "  REVIEW_BINDING_UNAVAILABLE job=$job_id request_id=$review_request_id"
                fi
            else
                log "REVIEW_EVIDENCE_UNAVAILABLE job=$job_id"
            fi
            while [[ $review_attempt -lt $review_max_attempts ]]; do
                review_attempt=$((review_attempt + 1))
                review_response=$(printf '%s' "$review_body" | curl -4 -s --http1.1 -w "\n%{http_code}" -X POST "${AADS_API_URL}/api/v1/review/code-diff/requests" \
                    -H "Content-Type: application/json" \
                    --data-binary @- \
                    --connect-timeout 10 --max-time 20 2>/dev/null) || true
                review_http_code=$(echo "$review_response" | tail -1)
                review_response=$(echo "$review_response" | sed '$d')
                if [[ "$review_http_code" == "202" ]]; then
                    if [[ $review_attempt -gt 1 ]]; then
                        log "  AI_REVIEW_TRANSPORT_RECOVERED job=$job_id attempt=${review_attempt}/${review_max_attempts}"
                    fi
                    break
                fi
                log "  AI_REVIEW_TRANSPORT_FAIL job=$job_id attempt=${review_attempt}/${review_max_attempts} http=${review_http_code:-000}"
                record_runner_event "$job_id" "ai_review_transport_fail" "running" "ai_review" "$job_model" "" "$job_size" "" "{\"attempt\":${review_attempt},\"max_attempts\":${review_max_attempts},\"http\":\"${review_http_code:-000}\"}"
                if [[ "$(get_job_status "$job_id")" != "running" ]]; then
                    log "  AI_REVIEW_ABORTED_TERMINAL job=$job_id attempt=${review_attempt}"
                    [[ "$diff_body_withheld" != "true" ]] || sanitize_withheld_review_requests "$job_id" "$stored_git_diff"
                    _release_work_lock "$project" "$job_id" "$parallel_group"
                    return 1
                fi
                sleep $((review_attempt * 2))
            done

            local review_request_status=""
            if [[ "$review_http_code" == "202" ]]; then
                local review_poll_deadline=$((SECONDS + AADS_REVIEW_ASYNC_WAIT_SEC))
                while (( SECONDS < review_poll_deadline )); do
                    if [[ "$(get_job_status "$job_id")" != "running" ]]; then
                        log "  AI_REVIEW_ABORTED_TERMINAL job=$job_id request_id=${review_request_id}"
                        [[ "$diff_body_withheld" != "true" ]] || sanitize_withheld_review_requests "$job_id" "$stored_git_diff"
                        _release_work_lock "$project" "$job_id" "$parallel_group"
                        return 1
                    fi
                    review_response=$(curl -4 -s --http1.1 -w "\n%{http_code}" \
                        "${AADS_API_URL}/api/v1/review/code-diff/requests/${review_request_id}" \
                        --connect-timeout 5 --max-time 15 2>/dev/null) || true
                    local review_poll_http_code
                    review_poll_http_code=$(echo "$review_response" | tail -1)
                    review_response=$(echo "$review_response" | sed '$d')
                    if [[ "$review_poll_http_code" == "200" && -n "$review_response" ]]; then
                        review_request_status=$(printf '%s' "$review_response" | jq -r \
                            --arg rid "$review_request_id" --arg jid "$job_id" --arg proj "$project" \
                            'select(.request_id == $rid and .job_id == $jid and .project == $proj) | .status // empty' 2>/dev/null || true)
                        if [[ "$review_request_status" == "completed" || "$review_request_status" == "failed" ]]; then
                            review_http_code="$review_poll_http_code"
                            break
                        fi
                    fi
                    sleep "$AADS_REVIEW_POLL_INTERVAL"
                done
            fi
            # 결과를 받았든 포기·시간 초과든, 여기부터 러너는 이 요청의 원본이 더 필요 없다.
            [[ "$diff_body_withheld" != "true" ]] || sanitize_withheld_review_requests "$job_id" "$stored_git_diff"

            if [[ "$review_http_code" == "200" && "$review_request_status" == "completed" && -n "$review_response" ]]; then
                review_verdict=$(echo "$review_response" | jq -r '.verdict // "FLAG"')
                review_score=$(echo "$review_response" | jq -r 'if (.score | type) == "number" then .score else 0 end')
                review_flag_category=$(echo "$review_response" | jq -r '.flag_category // empty')
                review_needs_retry=$(echo "$review_response" | jq -r '.needs_retry // false')
                log "  AI_REVIEW_RESULT job=$job_id request_id=${review_request_id} verdict=$review_verdict score=$review_score flag_category=${review_flag_category:-none} needs_retry=$review_needs_retry"

                if [[ "$review_verdict" == "REQUEST_CHANGES" ]]; then
                    review_issues=$(printf '%s' "$review_response" | parse_review_issues)
                    log "  AI_REVIEW_REQUEST_CHANGES job=$job_id issues=$review_issues"
                    post_to_chat "$session_id" "🔍 [AI Reviewer] 코드 수정 요청 (score=${review_score}): ${review_issues:0:500}"
                elif [[ "$review_verdict" == "FLAG" && -n "$review_flag_category" ]]; then
                    log "  AI_REVIEW_FLAG job=$job_id category=$review_flag_category"
                fi
            else
                review_verdict="FLAG"
                review_score="0.0"
                # 후보 무응답은 서버가 모든 DB 후보를 실제로 소진한 뒤에만
                # REVIEW_MODEL_NO_RESPONSE로 완료한다. 여기서는 durable 요청을
                # 받지 못했거나 아직 완료하지 못한 전송/폴링 장애만 구분한다.
                review_flag_category="REVIEW_API_UNAVAILABLE"
                review_needs_retry="true"
                if [[ "$review_http_code" == "202" && -n "$review_request_status" ]]; then
                    review_flag_category="REVIEW_TIMEOUT"
                fi
                log "  AI_REVIEW_HOLD job=$job_id request_id=${review_request_id} status=${review_request_status:-unknown} http=${review_http_code:-000}"
            fi
        else
            review_verdict="FLAG"
            review_score="0.1"
            review_flag_category="INVALID_GIT_DIFF"
            review_needs_retry="true"
            log "  AI_REVIEW_PRECHECK_FAIL job=$job_id category=$review_flag_category"
        fi
    fi
    if [[ "$review_flag_category" == "REVIEW_DIFF_TRUNCATED" ]]; then
        review_needs_retry="false"
    fi
    db_update "UPDATE pipeline_jobs
               SET review_verdict=$(sql_escape "$review_verdict"),
                   review_score=${review_score:-0.0},
                   review_flag_category=NULLIF($(sql_escape "$review_flag_category"), ''),
                   review_needs_retry=$([[ "$review_needs_retry" == "true" ]] && echo TRUE || echo FALSE),
                   updated_at=NOW()
               WHERE job_id='${job_id}' $review_owner_sql;" 2>/dev/null || true
    record_runner_event "$job_id" "ai_review_result" "running" "ai_review" "$job_model" "" "$job_size" "" "{\"verdict\":\"${review_verdict}\",\"score\":\"${review_score}\",\"flag_category\":\"${review_flag_category}\",\"needs_retry\":$([[ "$review_needs_retry" == "true" ]] && echo true || echo false)}"

    # P0: 인프라 원인(리뷰 API/모델/파서 장애)과 실제 코드 반려를 구분
    local review_infra_failure="false"
    review_category_is_hold "$review_flag_category" && review_infra_failure="true"

    if [[ "$review_verdict" != "APPROVE" ]]; then
        local review_error_detail="review_failed: verdict=${review_verdict} score=${review_score}"
        if [[ "$review_infra_failure" == "true" ]]; then
            review_error_detail="review_infra_failed: verdict=${review_verdict} score=${review_score} http=${review_http_code:-000} model=${job_model:-unknown} attempts=${review_attempt:-0}/${review_max_attempts:-3}"
        fi
        [[ -n "$review_flag_category" ]] && review_error_detail="${review_error_detail} category=${review_flag_category}"
        [[ "$review_needs_retry" == "true" ]] && review_error_detail="${review_error_detail} needs_retry=true"
        local review_hold_status="error"
        local review_hold_phase="review_failed"
        local review_hold_note="승인 대기 차단"
        if [[ "$review_infra_failure" == "true" ]]; then
            review_hold_status="review_hold"
            review_hold_phase="review_hold"
            review_hold_note="FLAG+hold — 리뷰 인프라 장애로 승인 보류"
            [[ "$review_flag_category" == "REVIEW_DIFF_TRUNCATED" ]] \
                && review_hold_note="FLAG+hold — diff 절단만이 반려 사유라 원 세션 판정 대기"
        fi
        log "  AI_REVIEW_HOLD job=$job_id status=${review_hold_status} phase=${review_hold_phase} ${review_error_detail}"
        local _ai_reviewer_note="${review_hold_note} — ${review_error_detail}"
        if [[ -n "$review_issues" ]]; then
            _ai_reviewer_note="${_ai_reviewer_note}"$'\n'"[AI Reviewer] issues: ${review_issues:0:1500}"
        fi
        db_update "UPDATE pipeline_jobs SET status='${review_hold_status}', phase='${review_hold_phase}',
                   error_detail=$(sql_escape "$review_error_detail"),
                   result_output=$(sql_escape "$output"),
                   git_diff=$(sql_escape "$stored_git_diff"),
                   review_needs_retry=$([[ "$review_needs_retry" == "true" ]] && echo TRUE || echo FALSE),
                   review_feedback=COALESCE(review_feedback,'') || E'\n[AI Reviewer] ' || $(sql_escape "$_ai_reviewer_note"),
                   completed_at=NOW(), updated_at=NOW() WHERE job_id='${job_id}' $review_owner_sql;"
        # 위 UPDATE 는 result_output·git_diff 를 통째로 싣는다. 그게 어떤 이유로든
        # 실패하면 행은 여전히 status='running' 이고, 60초 안에 watchdog 이
        # 'process_died' 로 덮어쓴다(runner-1bf4a718 이 그렇게 사라졌다).
        # 그래서 **적용됐는지 읽어서 확인하고**, 아니면 큰 payload 를 뺀
        # 최소 문장으로 한 번 더 건다. 상태 한 줄이 diff 보다 중요하다.
        local _hold_now
        _hold_now=$(db_exec "SELECT status FROM pipeline_jobs WHERE job_id='${job_id}';" 2>/dev/null || true)
        _hold_now="${_hold_now// /}"
        if [[ "$_hold_now" != "$review_hold_status" ]]; then
            log "  REVIEW_HOLD_WRITE_MISSED job=$job_id status='${_hold_now}' expected='${review_hold_status}' — payload 없이 재시도"
            db_update "UPDATE pipeline_jobs SET status='${review_hold_status}', phase='${review_hold_phase}',
                       error_detail=$(sql_escape "$review_error_detail"),
                       review_needs_retry=$([[ "$review_needs_retry" == "true" ]] && echo TRUE || echo FALSE),
                       review_feedback=COALESCE(review_feedback,'') || E'\n[AI Reviewer] ' || $(sql_escape "$_ai_reviewer_note"),
                       completed_at=NOW(), updated_at=NOW() WHERE job_id='${job_id}' $review_owner_sql;"
        fi
        record_runner_event "$job_id" "job_terminal" "$review_hold_status" "$review_hold_phase" "$job_model" "" "$job_size" "" "{\"error_detail\":\"${review_hold_phase}\",\"verdict\":\"${review_verdict}\",\"flag_category\":\"${review_flag_category}\",\"policy\":\"FLAG+hold\"}"
        if [[ "$review_flag_category" == "REVIEW_DIFF_TRUNCATED" ]]; then
            post_to_chat "$session_id" "🟠 [Pipeline Runner] AI 리뷰가 diff 절단(45000B 상한) 때문에 확인하지 못한 구간만 지적했습니다: $job_id — ${review_error_detail}
코드 결함 반려가 아닙니다. 자동 재검수는 결과가 같아 하지 않습니다. 원 세션이 저장된 diff 와 테스트 증거를 보고 pipeline_review_adjudicate(job_id, expected_commit_sha, expected_diff_sha256, verdict=APPROVE|REJECT|UNKNOWN, findings) 로 판정해 주세요. 작업 산출물(worktree)은 보존했습니다: ${worktree_dir}"
        elif [[ "$review_infra_failure" == "true" ]]; then
            post_to_chat "$session_id" "🟠 [Pipeline Runner] AI 리뷰 인프라 장애로 승인 보류: $job_id — ${review_error_detail}
코드 반려가 아니라 리뷰 시스템 장애입니다. 지금은 CEO 승인 단계가 아니므로 승인 버튼이 표시되지 않습니다. 자동 재검수 통과 후 승인 대기로 전환되면 버튼이 생성됩니다. 작업 산출물(worktree)은 재검수를 위해 보존했습니다: ${worktree_dir}"
        else
            post_to_chat "$session_id" "🔴 [Pipeline Runner] AI 리뷰 미통과로 승인 대기 차단: $job_id — ${review_error_detail}
리뷰가 오판이었을 수 있습니다. 작업 산출물(worktree)은 ${ARTIFACT_MAX_AGE_HOURS}시간 보존 후 자동 회수됩니다: ${worktree_dir}"
        fi
        _release_work_lock "$project" "$job_id" "$parallel_group"
        _cleanup_artifacts "$job_id"
        # AADS-RUNNER-REJECTED-ARTIFACT-PRESERVE (2026-09-18): review_failed(코드 반려)도
        # review_infra_failed 와 동일하게 워크트리를 즉시 삭제하지 않는다. 리뷰는 틀릴 수
        # 있고(runner-1f09e9e5 실측), 삭제 후에는 되살릴 수 없었다. 회수는 기존 스테일
        # 워크트리 정리(_cleanup_old_artifacts, ARTIFACT_MAX_AGE_HOURS 기본 24시간)에 맡긴다.
        if [[ -d "$worktree_dir" ]]; then
            if [[ "$review_infra_failure" == "true" ]]; then
                log "  WORKTREE_PRESERVED_FOR_REREVIEW: $worktree_dir"
            else
                _preserve_worktree_patch "$job_id" "$worktree_dir" "${pre_exec_sha:-}"
                log "  WORKTREE_PRESERVED_REJECTED: $worktree_dir (retention=${ARTIFACT_MAX_AGE_HOURS}h, 자동회수: _cleanup_old_artifacts)"
            fi
        fi
        _notify_ai "$job_id"
        promote_next_queued "$project"
        _current_job_id=""
        _current_session_id=""
        rm -f /tmp/.pipeline_current_job
        return 1
    fi

    db_update "UPDATE pipeline_jobs SET phase='awaiting_approval',
               status='awaiting_approval',
               result_output=$(sql_escape "$output"),
               git_diff=$(sql_escape "$stored_git_diff"),
               error_detail=NULL,
               runner_pid=NULL,
               approval_requested_at=NOW(),
               updated_at=NOW() WHERE job_id='${job_id}' $review_owner_sql;"
    # 큰 payload 또는 인코딩 문제로 UPDATE가 실패해도 승인 상태와 커밋은
    # 잃으면 안 된다. event 를 쓰기 전에 실제 상태를 읽어 확인하고, 실패 시
    # payload 없는 최소 UPDATE로 한 번 더 전이한다.
    local _approval_now
    _approval_now=$(db_exec "SELECT status FROM pipeline_jobs WHERE job_id='${job_id}';" 2>/dev/null || true)
    _approval_now="${_approval_now// /}"
    if [[ "$_approval_now" != "awaiting_approval" ]]; then
        log "  APPROVAL_WRITE_MISSED job=$job_id status='${_approval_now}' — payload 없이 재시도"
        db_update "UPDATE pipeline_jobs SET phase='awaiting_approval',
                   status='awaiting_approval', error_detail=NULL, runner_pid=NULL,
                   approval_requested_at=NOW(), updated_at=NOW()
                   WHERE job_id='${job_id}' $review_owner_sql;"
        _approval_now=$(db_exec "SELECT status FROM pipeline_jobs WHERE job_id='${job_id}';" 2>/dev/null || true)
        _approval_now="${_approval_now// /}"
    fi
    if [[ "$_approval_now" != "awaiting_approval" ]]; then
        if [[ "$(db_exec "SELECT 1 FROM pipeline_jobs WHERE job_id='${job_id}' $review_owner_sql;" 2>/dev/null)" != "1" ]]; then
            _release_work_lock "$project" "$job_id" "$parallel_group"
            return 1
        fi
        _fail_job "$job_id" "$session_id" "approval_state_persist_failed" "승인 상태 DB 저장 실패 — commit ${approval_commit_sha} worktree 보존"
        _release_work_lock "$project" "$job_id" "$parallel_group"
        return 1
    fi
    record_runner_event "$job_id" "approval_requested" "awaiting_approval" "awaiting_approval" "$job_model" "" "$job_size" "" "{\"commit_hash\":\"${approval_commit_sha}\",\"review_verdict\":\"${review_verdict}\"}"
    runner_handover_record "$job_id" "awaiting_approval"

    local diff_summary="${stored_git_diff:0:3000}"
    local approval_diff_stat=""
    approval_diff_stat=$(git -C "$worktree_dir" show --stat --oneline --no-renames "$approval_commit_sha" 2>/dev/null | head -40 || true)
    local approval_deleted_symbols=""
    approval_deleted_symbols=$(printf '%s\n' "$git_diff" \
        | grep -E '^-([[:space:]]*)(async[[:space:]]+def|def|class)[[:space:]]+[A-Za-z_][A-Za-z0-9_]*|^-([[:space:]]*)@router\.[A-Za-z_]+' \
        | sed 's/^-//' \
        | head -30 || true)
    if [[ -z "$approval_deleted_symbols" ]]; then
        approval_deleted_symbols="없음"
    fi
    [[ "$diff_body_withheld" != "true" ]] || approval_deleted_symbols="비공개(DIFF_BODY:withhold)"
    local review_badge=""
    if [[ "$review_verdict" == "APPROVE" && "$review_needs_retry" == "true" ]]; then
        # 서버가 인프라 장애를 fail-open APPROVE로 반환한 경우 — '통과'로 표기하면 CEO 오판 유발
        review_badge="⚠️ AI 리뷰 미수행 — 리뷰 인프라 장애로 검증 불가"
        if [[ -n "$review_flag_category" ]]; then
            review_badge="${review_badge} [${review_flag_category}]"
        fi
        review_badge="${review_badge} (score=${review_score}) / 사람 검수 필요"
    elif [[ "$review_verdict" == "APPROVE" ]]; then
        review_badge="✅ AI 리뷰 통과 (score=${review_score})"
    elif [[ "$review_verdict" == "REQUEST_CHANGES" ]]; then
        review_badge="⚠️ AI 리뷰 수정 권고 (score=${review_score})"
    elif [[ "$review_verdict" == "FLAG" ]]; then
        review_badge="🔴 AI 리뷰 경고"
        if [[ -n "$review_flag_category" ]]; then
            review_badge="${review_badge} [${review_flag_category}]"
        fi
        review_badge="${review_badge} (score=${review_score})"
        if [[ "$review_needs_retry" == "true" ]]; then
            review_badge="${review_badge} / 재시도 권장"
        fi
    fi

    post_to_chat "$session_id" "🔔 [Pipeline Runner] 작업 완료 — ${review_badge}
$(self_verify_completion_notice)

**작업**: ${instruction:0:200}
**Diff stat / 삭제 심볼**:
\`\`\`
${approval_diff_stat:0:2000}

deleted_symbols:
${approval_deleted_symbols:0:1000}
\`\`\`
**변경사항**:
\`\`\`diff
${diff_summary}
\`\`\`

승인: pipeline_runner_approve(job_id='${job_id}', action='approve')"

    log "  AWAITING_APPROVAL job=$job_id"
    _release_work_lock "$project" "$job_id" "$parallel_group"
    _cleanup_artifacts "$job_id"

    # 채팅AI 자동 반응 트리거 — AI가 결과 확인 후 CEO에게 보고
    _notify_ai "$job_id"

    # awaiting_approval은 running이 아니므로 다음 queued 작업 승격 가능
    promote_next_queued "$project"

    # 전역 변수 클리어 — 작업 완료/대기 전환
    _current_job_id=""
    _current_session_id=""
    rm -f /tmp/.pipeline_current_job
}

# 채팅AI 자동 반응 트리거 — 작업 완료/실패 시 AI가 결과를 확인·검수·조치
_notify_ai() {
    local job_id="$1"
    # job_id 유효성 검사 — runner-{hash} 패턴만 허용 (db_exec UPDATE 태그 오염 방어)
    [[ ! "$job_id" =~ ^runner-[0-9a-zA-Z_-]+$ ]] && return 0

    # FIX-2: 중복 알림 방지 (최대 2회)
    local _nf="/tmp/pipeline-notify-count-${job_id}"
    local _nc=0; [[ -f "$_nf" ]] && _nc=$(cat "$_nf" 2>/dev/null || echo 0)
    if [[ "$_nc" -ge 2 ]]; then
        log "  NOTIFY_SKIP job=$job_id (${_nc}회 초과)"
        return 0
    fi
    echo $(( _nc + 1 )) > "$_nf"

    # aads-server의 notify API 호출 (백그라운드, 실패해도 무시)
    # 동기 호출 (최대 10초) — 결과를 로그에 기록
    local notify_http_code
    notify_http_code=$(curl -4 -s -o /dev/null -w "%{http_code}" \
         -X POST "${AADS_API_URL}/api/v1/pipeline/jobs/${job_id}/notify" \
         -H "x-monitor-key: internal-pipeline-call" \
         --max-time 10 2>/dev/null) || notify_http_code="fail"
    log "  NOTIFY_AI job=$job_id http=$notify_http_code"
}

# ── 러너 산출물 ref 고정 + 재작업 출발 커밋 확보 (AADS-RUNNER-REWORK-CROSS-HOST-BASE-20261106) ──
# 러너 커밋은 승인 전까지 실행 서버의 로컬 저장소와 /tmp/aads-wt-<job> 에만 있다. worktree 회수·gc 로 사라지지
# 않게 refs/runner-artifacts/<job_id> 에 고정하고, 다른 서버의 재작업이 그 ref 를 ssh 로 가져간다.
# origin 에는 올리지 않는다. 원격 저장소는 읽기만 하고(fetch) 브랜치·체크아웃을 건드리지 않는다.
RUNNER_ARTIFACT_NS="refs/runner-artifacts"
RUNNER_ARTIFACT_RETENTION_DAYS="${RUNNER_ARTIFACT_RETENTION_DAYS:-7}"
RUNNER_ARTIFACT_FETCH_TIMEOUT="${RUNNER_ARTIFACT_FETCH_TIMEOUT:-90}"
RUNNER_ARTIFACT_SSH_CONFIG="${RUNNER_ARTIFACT_SSH_CONFIG:-$HOME/.ssh/config}"

# 7일(RUNNER_ARTIFACT_RETENTION_DAYS) 지난 ref 삭제. 기준은 커밋 시각이다. 실패해도 작업을 막지 않는다.
runner_artifact_prune() {
    local repo="$1" now cutoff ref ts n=0
    [[ "$RUNNER_ARTIFACT_RETENTION_DAYS" =~ ^[0-9]+$ ]] || return 0
    now=$(date +%s); cutoff=$(( now - RUNNER_ARTIFACT_RETENTION_DAYS * 86400 ))
    while read -r ref ts; do
        [[ "$ref" == "${RUNNER_ARTIFACT_NS}/"* && "$ts" =~ ^[0-9]+$ ]] || continue
        if (( ts < cutoff )); then
            git -C "$repo" update-ref -d "$ref" >/dev/null 2>&1 && n=$((n+1))
        fi
    done < <(git -C "$repo" for-each-ref --format='%(refname) %(committerdate:unix)' "$RUNNER_ARTIFACT_NS" 2>/dev/null)
    (( n > 0 )) && log "  ARTIFACT_REF_PRUNED count=$n retention_days=$RUNNER_ARTIFACT_RETENTION_DAYS" >&2
    return 0
}

# worktree HEAD 를 refs/runner-artifacts/<job_id> 로 고정한다(승인 대기·review_failed·error 무관).
# 작업 시작 SHA 와 같으면(커밋 없음) 고정하지 않는다. stdout 에는 아무것도 쓰지 않는다.
runner_artifact_pin() {
    local job_id="$1" worktree_dir="$2" base_sha="${3:-}" sha
    [[ "$job_id" =~ ^runner-[0-9a-zA-Z_-]+$ && -d "$worktree_dir" ]] || return 0
    sha=$(git -C "$worktree_dir" rev-parse HEAD 2>/dev/null) || return 0
    [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || return 0
    [[ -n "$base_sha" && "$sha" == "$base_sha" ]] && return 0
    if git -C "$worktree_dir" update-ref "${RUNNER_ARTIFACT_NS}/${job_id}" "$sha" >/dev/null 2>&1; then
        log "  ARTIFACT_REF_PINNED job=$job_id ref=${RUNNER_ARTIFACT_NS}/${job_id} sha=${sha:0:12}" >&2
        RUNNER_ARTIFACT_PINNED_JOB="$job_id"; RUNNER_ARTIFACT_PINNED_SHA="$sha"
        runner_artifact_prune "$worktree_dir"
    else
        log "  WARN: ARTIFACT_REF_PIN_FAILED job=$job_id sha=${sha:0:12}" >&2
    fi
    return 0
}

# 방금 고정한 산출물 SHA 를 오류 종료 UPDATE 에 실어 pipeline_jobs.commit_hash 가 비어 있을 때만 채운다.
# 원격 ref 와 DB 가 어긋나면 다른 서버의 재작업이 출발 커밋을 DB 에서 못 찾는다. 이미 값이 있으면 건드리지 않는다.
# 고정한 적 없거나 다른 job 이면 아무것도 출력하지 않는다. 출력은 `SET ... ,` 뒤에 그대로 붙이는 조각이다.
runner_artifact_commit_sql() {
    local job_id="$1"
    [[ "${RUNNER_ARTIFACT_PINNED_JOB:-}" == "$job_id" && "${RUNNER_ARTIFACT_PINNED_SHA:-}" =~ ^[0-9a-f]{40}$ ]] || return 0
    printf "commit_hash=COALESCE(NULLIF(commit_hash,''),'%s'), " "$RUNNER_ARTIFACT_PINNED_SHA"
}

# git/ssh 가 쓸 ssh 명령. 별칭의 HostName·IdentityFile 이 $RUNNER_ARTIFACT_SSH_CONFIG 에만 있어도 읽도록 -F 를 항상 넘긴다.
runner_artifact_ssh_cmd() {
    local timeout_s="${1:-10}"
    printf 'ssh -F %q -o BatchMode=yes -o ConnectTimeout=%s' "$RUNNER_ARTIFACT_SSH_CONFIG" "$timeout_s"
}

# runner_host(hostname -s) → ssh 별칭. 하드코딩 표 없이 ~/.ssh/config 의 mesh-*/contaboNN 별칭을 훑어
# 원격 `hostname -s` 가 일치하는 것을 쓴다. host 이름이 그대로 별칭이면 그것을 쓴다. 쓴 매핑은 로그에 남긴다.
runner_artifact_ssh_alias() {
    local host="$1" alias remote cfg="$RUNNER_ARTIFACT_SSH_CONFIG" aliases
    [[ "$host" =~ ^[0-9a-zA-Z._-]+$ ]] || return 1
    [[ -r "$cfg" ]] || return 1
    aliases=$(awk '$1=="Host"{for(i=2;i<=NF;i++) if($i ~ /^(mesh-|contabo)[0-9A-Za-z-]*$/) print $i}' "$cfg" | sort -u)
    for alias in $aliases; do
        [[ "$alias" == "$host" ]] && { log "  REWORK_BASE_HOST_MAP host=$host alias=$alias via=config_name" >&2; echo "$alias"; return 0; }
    done
    for alias in $aliases; do
        remote=$(timeout 15 ssh -F "$cfg" -o BatchMode=yes -o ConnectTimeout=8 "$alias" 'hostname -s' </dev/null 2>/dev/null | tr -d '[:space:]') || continue
        if [[ "$remote" == "$host" ]]; then
            log "  REWORK_BASE_HOST_MAP host=$host alias=$alias via=remote_hostname" >&2
            echo "$alias"; return 0
        fi
    done
    return 1
}

# 지시서가 적은 출발 커밋 SHA(7~40자 hex). 자동 재작업 머리말의 "출발점: ... (커밋 `<sha>`)" 또는 "출발 커밋: <sha>" 줄.
# 없으면 빈 문자열. 이 SHA 가 재작업의 기준이므로 DB commit_hash·로컬 ref 보다 우선한다.
rework_instruction_start_sha() {
    printf '%s\n' "$1" | sed -nE \
        -e 's/^- 출발점:.*커밋 `([0-9a-f]{7,40})`.*$/\1/p' \
        -e 's/^출발 커밋:[[:space:]]*`?([0-9a-f]{7,40})`?[[:space:]]*$/\1/p' | head -1
}

# 원격 서버 $alias 에서 부모 산출물을 가져와 로컬 refs/runner-artifacts/<parent> 에 둔다. 성공 0.
# want 가 있으면(7~40자 SHA) 그 커밋이 가져온 뒤 로컬에 있어야 성공이다 — 다른 커밋을 가리키는 ref 는 통과시키지 않는다.
# want 가 비면 ref 가 가져와지는 것만 확인한다. 가져온 것은 임시 ref 로 받아 검증한 뒤에만 부모 ref 로 옮긴다.
runner_artifact_fetch_from() {
    local repo="$1" alias="$2" parent="$3" want="${4:-}" ref src tmp tip full
    ref="${RUNNER_ARTIFACT_NS}/${parent}"
    local ssh_cmd
    ssh_cmd=$(runner_artifact_ssh_cmd 10)
    tmp="${RUNNER_ARTIFACT_NS}/incoming-${parent}-$$"
    for src in "$ref" "HEAD@/tmp/aads-wt-${parent}"; do
        git -C "$repo" update-ref -d "$tmp" >/dev/null 2>&1 || true
        if [[ "$src" == HEAD@* ]]; then
            GIT_SSH_COMMAND="$ssh_cmd" timeout "$RUNNER_ARTIFACT_FETCH_TIMEOUT" \
                git -C "$repo" fetch --no-tags -q "${alias}:${src#HEAD@}" "+HEAD:${tmp}" </dev/null >/dev/null 2>&1 || continue
        else
            GIT_SSH_COMMAND="$ssh_cmd" timeout "$RUNNER_ARTIFACT_FETCH_TIMEOUT" \
                git -C "$repo" fetch --no-tags -q "${alias}:${repo}" "+${ref}:${tmp}" </dev/null >/dev/null 2>&1 || continue
        fi
        tip=$(git -C "$repo" rev-parse --verify -q "${tmp}^{commit}" 2>/dev/null) || tip=""
        if [[ -n "$want" ]]; then
            full=$(git -C "$repo" rev-parse --verify -q "${want}^{commit}" 2>/dev/null) || full=""
        else
            full="$tip"
        fi
        git -C "$repo" update-ref -d "$tmp" >/dev/null 2>&1 || true
        [[ "$full" =~ ^[0-9a-f]{40}$ ]] || { log "  REWORK_BASE_FETCH_MISMATCH parent=$parent alias=$alias source=${src#HEAD@} tip=${tip:0:12} want=${want:0:12}" >&2; continue; }
        git -C "$repo" update-ref "$ref" "$full" >/dev/null 2>&1 || continue
        log "  REWORK_BASE_FETCHED parent=$parent alias=$alias source=${src#HEAD@} sha=${full:0:12}" >&2
        return 0
    done
    git -C "$repo" update-ref -d "$tmp" >/dev/null 2>&1 || true
    if [[ "$want" =~ ^[0-9a-f]{7,40}$ ]]; then
        runner_artifact_fetch_from_repo "$repo" "$alias" "$parent" "$want"
        return $?
    fi
    return 1
}

# 작업 폴더가 사라져도 원격 저장소의 기존 ref 에서만 출발 커밋을 확보한다.
# 원격 저장소는 읽기 전용이며, fetch 결과가 광고된 SHA 및 want 와 같을 때만 고정한다.
runner_artifact_fetch_from_repo() {
    local repo="$1" alias="$2" parent="$3" want="$4"
    local tmp="${RUNNER_ARTIFACT_NS}/incoming-${parent}-$$" quoted_repo refs sha ref tip full priority
    [[ "$want" =~ ^[0-9a-f]{7,40}$ ]] || return 1
    quoted_repo="${repo//\'/\'\\\'\'}"
    git -C "$repo" update-ref -d "$tmp" >/dev/null 2>&1 || true
    if ! timeout "$RUNNER_ARTIFACT_FETCH_TIMEOUT" ssh -F "$RUNNER_ARTIFACT_SSH_CONFIG" \
        -o BatchMode=yes -o ConnectTimeout=10 "$alias" \
        "git -C '$quoted_repo' cat-file -e '${want}^{commit}'" </dev/null >/dev/null 2>&1; then
        log "  REWORK_BASE_REPO_MISSING parent=$parent alias=$alias source=repo:$repo want=$want" >&2
        return 1
    fi
    refs=$(GIT_SSH_COMMAND="$(runner_artifact_ssh_cmd 10)" timeout "$RUNNER_ARTIFACT_FETCH_TIMEOUT" \
        git -C "$repo" ls-remote "${alias}:${repo}" </dev/null 2>/dev/null) || refs=""
    # 부모 이름을 포함한 ref 를 먼저 시도하고, peeled tag 는 제외한다.
    for priority in parent other; do
        while read -r sha ref; do
            [[ "$sha" =~ ^[0-9a-f]{40}$ && "$sha" == "$want"* && "$ref" == refs/* && "$ref" != *'^{}' ]] || continue
            if [[ "$priority" == parent ]]; then
                [[ "$ref" == *"$parent"* ]] || continue
            else
                [[ "$ref" != *"$parent"* ]] || continue
            fi
            git -C "$repo" update-ref -d "$tmp" >/dev/null 2>&1 || true
            if ! GIT_SSH_COMMAND="$(runner_artifact_ssh_cmd 10)" timeout "$RUNNER_ARTIFACT_FETCH_TIMEOUT" \
                git -C "$repo" fetch --no-tags -q "${alias}:${repo}" "+${ref}:${tmp}" </dev/null >/dev/null 2>&1; then
                git -C "$repo" update-ref -d "$tmp" >/dev/null 2>&1 || true
                continue
            fi
            tip=$(git -C "$repo" rev-parse --verify -q "${tmp}^{commit}" 2>/dev/null) || tip=""
            full=$(git -C "$repo" rev-parse --verify -q "${want}^{commit}" 2>/dev/null) || full=""
            git -C "$repo" update-ref -d "$tmp" >/dev/null 2>&1 || true
            if [[ "$tip" != "$sha" || "$tip" != "$full" ]]; then
                log "  REWORK_BASE_FETCH_MISMATCH parent=$parent alias=$alias source=repo:$repo ref=$ref tip=${tip:0:12} want=$want" >&2
                continue
            fi
            git -C "$repo" update-ref "${RUNNER_ARTIFACT_NS}/${parent}" "$full" >/dev/null 2>&1 || continue
            log "  REWORK_BASE_FETCHED parent=$parent alias=$alias source=repo:$repo ref=$ref sha=$full" >&2
            return 0
        done <<< "$refs"
    done
    git -C "$repo" update-ref -d "$tmp" >/dev/null 2>&1 || true
    log "  REWORK_BASE_REPO_NO_REF parent=$parent alias=$alias source=repo:$repo want=$want" >&2
    return 1
}

# 원격 서버 $alias 의 $repo 에 refs/runner-artifacts/<parent> 가 있는지 묻는다.
# 0 = ls-remote 성공(stdout: 있으면 "<sha>\t<ref>", 없으면 빈 출력), 1 = ssh/ls-remote 실패(알 수 없음).
runner_artifact_remote_ref() {
    local repo="$1" alias="$2" parent="$3" out
    out=$(GIT_SSH_COMMAND="$(runner_artifact_ssh_cmd 10)" timeout "$RUNNER_ARTIFACT_FETCH_TIMEOUT" \
        git -C "$repo" ls-remote "${alias}:${repo}" "${RUNNER_ARTIFACT_NS}/${parent}" </dev/null 2>/dev/null) || return 1
    printf '%s' "$out"
}

# 지시서의 AUTO_REWORK_OF/REWORK_OF 부모 커밋이 로컬에 없으면 부모의 러너 서버에서 가져온다.
# 기준 SHA = 지시서의 출발 SHA(있으면) > 부모의 DB commit_hash. DB 에 commit_hash 가 없어도(error 종료) 지시서 SHA 가 있으면
# 원격 ref 를 가져온다. 기준 SHA 가 로컬에 실재해야 통과한다 — DB/ref 가 다른 커밋을 가리키는 것은 통과 사유가 아니다.
# 못 가져오면 Claude 를 띄우지 않고 error_detail='rework_base_unavailable: <sha> on <host>' 로 종료한다(fail-closed).
ensure_rework_base_or_fail() {
    local job_id="$1" session_id="$2" repo="$3" instruction="$4" parent row db_sha host alias want full instr_sha
    local parents
    parents=$(printf '%s\n' "$instruction" \
        | sed -nE 's/^(AUTO_REWORK_OF|REWORK_OF):[[:space:]]*(runner-[0-9a-zA-Z_-]+)[[:space:]]*$/\2/p' | awk '!s[$0]++')
    # 출발 커밋 상속은 REWORK_OF/AUTO_REWORK_OF 가 명시된 지시서만 한다. RETRY_OF·RETRY_OF_LINK 는 재시도 한도 계산(장부)용
    # 표식일 뿐 출발점 상속 사유가 아니다 — 마일스톤의 실패 링크로 새 작업이 사라진 커밋을 물려받아 시작 전에 끝나던 결함(2026-11-11).
    [[ -n "$parents" ]] || return 0
    instr_sha=$(rework_instruction_start_sha "$instruction")
    local rework_parent
    rework_parent=$(printf '%s\n' "$instruction" | sed -nE 's/^(AUTO_REWORK_OF|REWORK_OF):[[:space:]]*(runner-[0-9a-zA-Z_-]+)[[:space:]]*$/\2/p' | head -1)
    [[ -n "$rework_parent" ]] || rework_parent=$(printf '%s\n' "$parents" | head -1)
    for parent in $parents; do
        row=$(db_exec "SELECT COALESCE(commit_hash,''), COALESCE(runner_host,''), CAST(started_at IS NULL as int) FROM pipeline_jobs WHERE job_id=$(sql_escape "$parent");" 2>/dev/null) || row="__dberr__"
        if [[ "$row" == "__dberr__" ]]; then
            _fail_job "$job_id" "$session_id" "rework_base_unavailable" \
                "재작업 출발 커밋 조회 실패(DB): parent=${parent}" "rework_base_unavailable: ${parent} on unknown"
            return 1
        fi
        db_sha="${row%%$'\x1e'*}"; remainder="${row#*$'\x1e'}"
        host="${remainder%%$'\x1e'*}"; started_at_null="${remainder#*$'\x1e'}"
        [[ "$row" == *$'\x1e'* ]] || host=""
        started_at_null="${started_at_null//[[:space:]]/}"
        db_sha="${db_sha//[[:space:]]/}"; host="${host//[[:space:]]/}"
        [[ "$db_sha" =~ ^[0-9a-f]{40}$ ]] || db_sha=""
        want=""
        [[ "$parent" == "$rework_parent" && -n "$instr_sha" ]] && want="$instr_sha"
        [[ -n "$want" ]] || want="$db_sha"
        if [[ -n "$want" && -n "$db_sha" && "$want" != "$db_sha" && "$db_sha" != "$want"* ]]; then
            log "  REWORK_BASE_DB_MISMATCH job=$job_id parent=$parent instruction=${want:0:12} db=${db_sha:0:12} — 지시서 SHA 를 기준으로 확보" >&2
        fi
        if [[ -n "$want" ]]; then
            full=$(git -C "$repo" rev-parse --verify -q "${want}^{commit}" 2>/dev/null) || full=""
            if [[ "$full" =~ ^[0-9a-f]{40}$ ]]; then
                log "  REWORK_BASE_LOCAL job=$job_id parent=$parent sha=${full:0:12}" >&2
                git -C "$repo" update-ref "${RUNNER_ARTIFACT_NS}/${parent}" "$full" >/dev/null 2>&1 || true
                continue
            fi
        fi
        local is_local=0 remote_ref="" ref_rc=0
        [[ -n "$host" && ( "$host" == "$RUNNER_HOST_NAME" || "$host" == "$RUNNER_HOSTNAME" ) ]] && is_local=1
        if [[ -z "$want" ]]; then
            # 출발 SHA 를 모를 때 건너뛰기는 "부모 산출물이 없다"가 확인된 경우에만 허용한다. 확인 못 하면 fail-closed.
            local why=""
            # started_at IS NULL 이면 작업이 시작되지 않았으므로 산출물이 없음은 확정.
            if [[ "$started_at_null" == "1" && -z "$host" ]]; then
                log "  REWORK_BASE_SKIP job=$job_id parent=$parent — 부모가 시작되지 않음(산출물 없음 확정)" >&2
                continue
            elif [[ -z "$host" ]]; then
                why="부모 러너 서버 미상 — 산출물 유무를 확인할 수 없음"
            elif (( is_local )); then
                if git -C "$repo" rev-parse --verify -q "${RUNNER_ARTIFACT_NS}/${parent}^{commit}" >/dev/null 2>&1; then
                    log "  REWORK_BASE_LOCAL job=$job_id parent=$parent via=local_ref" >&2
                    continue
                fi
                log "  REWORK_BASE_SKIP job=$job_id parent=$parent host=$host — 로컬에 산출물 ref 없음(산출물 없는 부모로 확인)" >&2
                continue
            else
                alias=$(runner_artifact_ssh_alias "$host") || alias=""
                if [[ -z "$alias" ]]; then
                    why="ssh 별칭을 찾지 못함 — 산출물 유무를 확인할 수 없음"
                else
                    remote_ref=$(runner_artifact_remote_ref "$repo" "$alias" "$parent") || ref_rc=1
                    if (( ref_rc )); then
                        why="원격 ls-remote 실패(alias=${alias}) — 산출물 유무를 확인할 수 없음"
                    elif [[ -z "${remote_ref//[[:space:]]/}" ]]; then
                        log "  REWORK_BASE_SKIP job=$job_id parent=$parent host=$host alias=$alias — 원격 ls-remote 성공, 산출물 ref 없음(산출물 없는 부모로 확인)" >&2
                        continue
                    elif runner_artifact_fetch_from "$repo" "$alias" "$parent" ""; then
                        continue
                    else
                        why="원격 산출물 ref 는 있으나 fetch 실패(alias=${alias})"
                    fi
                fi
            fi
            _fail_job "$job_id" "$session_id" "rework_base_unavailable" \
                "재작업 출발 커밋을 확보하지 못했다(parent=${parent} host=${host:-unknown}): ${why} — 구현하지 않고 종료. 처음부터 재구현은 사람이 다시 제출할 때만 한다." \
                "rework_base_unavailable: ${parent} on ${host:-unknown}"
            return 1
        fi
        alias=""
        if (( ! is_local )) && [[ -n "$host" ]]; then
            alias=$(runner_artifact_ssh_alias "$host") || alias=""
        fi
        if [[ -n "$alias" ]] && runner_artifact_fetch_from "$repo" "$alias" "$parent" "$want"; then
            continue
        fi
        _fail_job "$job_id" "$session_id" "rework_base_unavailable" \
            "재작업 출발 커밋 ${want} 을 확보하지 못했다(parent=${parent} host=${host:-unknown} alias=${alias:-none}) — 구현하지 않고 종료. 처음부터 재구현은 사람이 다시 제출할 때만 한다." \
            "rework_base_unavailable: ${want} on ${host:-unknown}"
        return 1
    done
    return 0
}

# AADS-RUNNER-ARTIFACT-PRESERVE: 실패/반려로 워크트리를 force 삭제하기 전
# untracked 포함 전체 diff를 용량 제한 없이 보존한다. 기존 git_diff 컬럼은
# `git diff HEAD | head -c 50000`(staged diff만, 50KB 상한)이라 신규 untracked
# 파일과 초과분이 워크트리 삭제 후 복구 불가능하게 사라졌다.
_preserve_worktree_patch() {
    local job_id="$1" worktree_dir="$2" base_sha="${3:-}"
    [[ -d "$worktree_dir" ]] || return 0
    # 산출물이 없는 실패에 시작 HEAD 를 산출물 ref 로 고정하지 않는다. 작업 시작 SHA(base_sha)를 모르는 호출(reject_job 등)은
    # origin/main·main 과의 merge-base 를 기준으로 삼는다 — HEAD 가 그 기준과 같으면 새 커밋이 없다.
    # DB commit_hash 는 이 함수가 아니라 호출부가 DB UPDATE 전에 고정한 SHA(runner_artifact_commit_sql)로만 채운다.
    if [[ ! "$base_sha" =~ ^[0-9a-f]{40}$ ]]; then
        base_sha=$(git -C "$worktree_dir" merge-base HEAD origin/main 2>/dev/null || git -C "$worktree_dir" merge-base HEAD main 2>/dev/null || true)
    fi
    runner_artifact_pin "$job_id" "$worktree_dir" "$base_sha" || true
    mkdir -p /root/aads/runner-artifacts
    local patch_file="/root/aads/runner-artifacts/${job_id}.patch"
    local withhold_rc=0
    job_withholds_diff_body "$job_id" || withhold_rc=$?
    [[ "$withhold_rc" != "2" ]] || log "  WITHHELD_INSTRUCTION_UNREADABLE job=$job_id — 패치에 diff 본문을 쓰지 않음"
    (
        cd "$worktree_dir" || exit 0
        { git add -A -- . && { git reset -q -- .runner_full_diff.patch || true; }; } >/dev/null 2>&1
        if [[ "$withhold_rc" == "1" ]]; then
            git diff HEAD > "$patch_file" 2>/dev/null
            if [[ ! -s "$patch_file" ]]; then
                # reject_job 등에서 이미 전부 커밋된 경우 working-tree diff는 비어도
                # base 대비 committed diff는 남아 있을 수 있다 — 빈 파일을 남기지 않는다.
                local base_ref
                base_ref=$(git merge-base HEAD origin/main 2>/dev/null || git merge-base HEAD main 2>/dev/null || true)
                if [[ -n "$base_ref" && "$base_ref" != "$(git rev-parse HEAD 2>/dev/null)" ]]; then
                    git diff "${base_ref}..HEAD" > "$patch_file" 2>/dev/null
                fi
            fi
        else
            # 본문이 파일에 닿지 않도록 변수로 받아 요약만 쓴다.
            local body="" base_ref=""
            body=$(git diff HEAD 2>/dev/null) || true
            if [[ -z "$body" ]]; then
                base_ref=$(git merge-base HEAD origin/main 2>/dev/null || git merge-base HEAD main 2>/dev/null || true)
                [[ -z "$base_ref" ]] || body=$(git diff "${base_ref}..HEAD" 2>/dev/null) || true
            fi
            : > "$patch_file"
            [[ -z "$body" ]] || withhold_diff_body "$body" > "$patch_file"
        fi
    )
    log "  ARTIFACT_PRESERVED job=$job_id path=$patch_file"
}

# AADS-RUNNER-REJECTED-ARTIFACT-PRESERVE (2026-09-18): pipeline_jobs.git_diff 는
# DB 저장을 위해 45-50KB(head -c)로 잘린다. runner-1f09e9e5 실측: 저장 길이
# 48,400자 = 상한 절단이라 git apply 재적용이 불가능했다. 잘렸으면(전량 diff가
# 저장된 값보다 길면) 전량을 파일로 남긴다 — 워크트리(보존 기간 동안)와
# 로그 디렉터리(워크트리 회수 후에도 남음) 두 곳.
_persist_full_diff_if_truncated() {
    local job_id="$1" worktree_dir="$2" base_sha="$3" head_sha="$4" stored_diff="${5:-}" withhold="${6:-false}"
    [[ -d "$worktree_dir" ]] || return 0

    local full_diff=""
    if [[ -n "$base_sha" && -n "$head_sha" && "$base_sha" != "$head_sha" ]]; then
        full_diff=$(git -C "$worktree_dir" diff "${base_sha}..${head_sha}" 2>/dev/null) || true
        local _uncommitted=""
        _uncommitted=$(git -C "$worktree_dir" diff HEAD 2>/dev/null) || true
        [[ -n "${_uncommitted//[[:space:]]/}" ]] && full_diff="${full_diff}
${_uncommitted}"
    else
        full_diff=$(git -C "$worktree_dir" diff HEAD 2>/dev/null) || true
    fi

    # 저장된(잘렸을 수 있는) 값보다 전량이 길지 않으면 잘리지 않은 것이다.
    [[ ${#full_diff} -gt ${#stored_diff} ]] || return 0

    # 워크트리 밖에만 쓴다 — 워크트리에 두면 대상 저장소(.gitignore 없는 NTV2·dashboard)에서
    # 미추적 파일로 보이다가 결국 커밋에 들어간다. 사람이 보는 경로는 아래 FULL_DIFF_TRUNCATED 로그.
    local log_dir="/root/aads/aads-server/logs/runner-diff"
    mkdir -p "$log_dir" 2>/dev/null || true
    [[ -w "$log_dir" ]] || { log_dir="${ARTIFACT_DIR}/runner-diff"; mkdir -p "$log_dir" 2>/dev/null || true; }
    local log_patch="${log_dir}/${job_id}.patch"
    local full_bytes=${#full_diff}
    [[ "$withhold" != "true" ]] || full_diff=$(withhold_diff_body "$full_diff")
    # 명령 치환이 끝 개행을 지웠으므로 되붙인다 — 없으면 git apply 가 'corrupt patch' 로 거부한다.
    printf '%s\n' "$full_diff" > "$log_patch" 2>/dev/null || true
    log "  FULL_DIFF_TRUNCATED job=$job_id db_bytes=${#stored_diff} full_bytes=${full_bytes} patch=${log_patch}"
}

# H3: 임시파일 정리
_cleanup_artifacts() {
    local job_id="$1"
    rm -f "$ARTIFACT_DIR/${job_id}.out" "$ARTIFACT_DIR/${job_id}.err" 2>/dev/null || true
    rm -f "/tmp/runner_alert_${job_id}_60" "/tmp/runner_alert_${job_id}_120" 2>/dev/null || true
    # FIX-2: _notify_ai 중복 카운트 파일 정리
    rm -f "/tmp/pipeline-notify-count-${job_id}" 2>/dev/null || true
}

_finalize_rebase_review_worker() {
    local job_id="$1" session_id="$2" rc="$3"
    [[ "$rc" == "0" ]] && return 0
    # 함수가 스스로 처리한 실패는 이미 상태를 바꿨다. running 이면 처리되지 않은 즉사다.
    [[ "$(get_job_status "$job_id")" != "running" ]] && return 0
    log "  REBASE_REVIEW_WORKER_DIED job=$job_id rc=$rc — review_hold 로 회수"
    db_update "UPDATE pipeline_jobs SET status='review_hold', phase='review_hold',
               error_detail='rebase_review_worker_died: rc=${rc}', runner_pid=NULL, updated_at=NOW()
               WHERE job_id='${job_id}' AND status='running';"
    record_runner_event "$job_id" "job_terminal" "review_hold" "review_hold" "" "" "" "" "{\"error_detail\":\"rebase_review_worker_died\",\"rc\":\"${rc}\"}"
    _notify_ai "$job_id"
    promote_next_queued "AADS"
}

# Rebased AADS commits require a fresh durable AI review and a new approval.
review_rebased_aads_sha() {
    local job_id="$1" session_id="$2" repo="$3" sha="$4"
    local remote_sha base_sha diff stored_diff instruction changed_files request_id body response http_code
    local request_status="" verdict="" score="" flag_category="" deadline
    remote_sha=$(git -C "$repo" rev-parse --verify origin/main 2>/dev/null) || remote_sha=""
    base_sha=$(git -C "$repo" merge-base "$remote_sha" "$sha" 2>/dev/null) || base_sha=""
    diff=$(git -C "$repo" diff "${base_sha}..${sha}" 2>/dev/null) || diff=""
    if [[ ! "$remote_sha" =~ ^[0-9a-f]{40}$ || ! "$base_sha" =~ ^[0-9a-f]{40}$ || -z "$diff" ]] || ! looks_like_git_diff "$diff"; then
        _fail_job "$job_id" "$session_id" "deploy_rebase_review_diff_invalid" "새 SHA AI 재검수 diff 확인 실패"
        _notify_ai "$job_id"
        return 1
    fi
    stored_diff="${diff:0:48000}"
    instruction=$(get_job_instruction "$job_id")
    local diff_body_withheld="false"
    if [[ ! "$instruction" =~ [^[:space:]] ]]; then
        log "  WITHHELD_INSTRUCTION_UNREADABLE job=$job_id — rebase diff 본문을 저장하지 않음"
        diff_body_withheld="true"
    elif instruction_withholds_diff_body "$instruction"; then
        diff_body_withheld="true"
    fi
    [[ "$diff_body_withheld" != "true" ]] || stored_diff=$(withhold_diff_body "$diff")
    changed_files=$(printf '%s' "$diff" | grep '^diff --git' | sed 's/diff --git a\///' | sed 's/ b\/.*//' | tr '\n' ',' | sed 's/,$//')
    request_id=$(cat /proc/sys/kernel/random/uuid)
    db_update "UPDATE pipeline_jobs SET git_diff=$(sql_escape "$stored_diff"),
               actual_changed_files=$(sql_escape "$(printf '%s' "$changed_files" | tr ',' '\n' | json_array_from_lines)")::jsonb,
               review_request_id='${request_id}'::uuid, updated_at=NOW()
               WHERE job_id='${job_id}' AND status='running' AND commit_hash='${sha}';"
    if [[ "$(db_exec "SELECT COALESCE(review_request_id::text,'') FROM pipeline_jobs WHERE job_id='${job_id}';" 2>/dev/null | tr -d '[:space:]')" != "$request_id" ]]; then
        _fail_job "$job_id" "$session_id" "deploy_rebase_review_request_persist_failed" "새 SHA AI 재검수 요청 기록 실패"
        _notify_ai "$job_id"
        promote_next_queued "AADS"
        return 1
    fi
    # Linux MAX_ARG_STRLEN(131072B)는 argv 한 개의 상한이다. 잘리지 않은 rebase diff
    # (실측 180,545B)를 --arg 로 넘기면 jq 가 exit 126 으로 죽고, set -e + 출력
    # /dev/null 때문에 분리 워커가 흔적 없이 사라진다(2026-09-30 runner-7f5feba1).
    local diff_file body_file
    diff_file=$(mktemp "${TMPDIR:-/tmp}/aads-rebase-diff-XXXXXX") || diff_file=""
    body_file=$(mktemp "${TMPDIR:-/tmp}/aads-rebase-body-XXXXXX") || body_file=""
    if [[ -z "$diff_file" || -z "$body_file" ]]; then
        rm -f "$diff_file" "$body_file"
        _fail_job "$job_id" "$session_id" "deploy_rebase_review_tmp_failed" "새 SHA 재검수 임시파일 생성 실패"
        _notify_ai "$job_id"
        return 1
    fi
    printf '%s' "$diff" > "$diff_file"
    if ! jq -n --arg rid "$request_id" --arg jid "$job_id" --rawfile diff "$diff_file" \
        --arg inst "$instruction" --arg files "$changed_files" \
        '{request_id:$rid, job_id:$jid, project:"AADS", diff:$diff, instruction:$inst, files_changed:($files|split(","))}' > "$body_file"; then
        rm -f "$diff_file" "$body_file"
        _fail_job "$job_id" "$session_id" "deploy_rebase_review_body_failed" "새 SHA 재검수 요청 본문 생성 실패"
        _notify_ai "$job_id"
        return 1
    fi
    response=$(curl -4 -s --http1.1 -w "\n%{http_code}" -X POST \
        "${AADS_API_URL}/api/v1/review/code-diff/requests" -H "Content-Type: application/json" \
        --data-binary "@${body_file}" --connect-timeout 10 --max-time 60 2>/dev/null) || response=""
    rm -f "$diff_file" "$body_file"
    http_code=$(printf '%s\n' "$response" | tail -1)
    response=$(printf '%s\n' "$response" | sed '$d')
    if [[ "$http_code" == "200" ]]; then
        request_status=$(printf '%s' "$response" | jq -r '.status // empty' 2>/dev/null) || request_status=""
        if [[ -z "$request_status" && -n "$(printf '%s' "$response" | jq -r '.verdict // empty' 2>/dev/null)" ]]; then
            request_status="completed"
        fi
    fi
    if [[ "$http_code" == "202" ]]; then
        deadline=$((SECONDS + AADS_REVIEW_ASYNC_WAIT_SEC))
        while (( SECONDS < deadline )); do
            if [[ "$(get_job_status "$job_id")" != "running" ]]; then
                [[ "$diff_body_withheld" != "true" ]] || sanitize_withheld_review_requests "$job_id" "$stored_diff"
                return 1
            fi
            response=$(curl -4 -s --http1.1 -w "\n%{http_code}" \
                "${AADS_API_URL}/api/v1/review/code-diff/requests/${request_id}" \
                --connect-timeout 5 --max-time 15 2>/dev/null) || response=""
            http_code=$(printf '%s\n' "$response" | tail -1)
            response=$(printf '%s\n' "$response" | sed '$d')
            if [[ "$http_code" == "200" ]]; then
                request_status=$(printf '%s' "$response" | jq -r '.status // empty' 2>/dev/null) || request_status=""
                [[ "$request_status" == "completed" || "$request_status" == "failed" ]] && break
            fi
            sleep "$AADS_REVIEW_POLL_INTERVAL"
        done
    fi
    [[ "$diff_body_withheld" != "true" ]] || sanitize_withheld_review_requests "$job_id" "$stored_diff"
    if [[ "$http_code" != "200" || "$request_status" != "completed" ]]; then
        db_update "UPDATE pipeline_jobs SET status='review_hold', phase='review_hold',
                   error_detail='review_infra_failed: rebased SHA review unavailable',
                   runner_pid=NULL, updated_at=NOW() WHERE job_id='${job_id}' AND status='running';"
        record_runner_event "$job_id" "ai_review_result" "review_hold" "review_hold" "" "" "" "" "{\"sha\":\"${sha}\"}"
        _notify_ai "$job_id"
        promote_next_queued "AADS"
        return 1
    fi
    verdict=$(printf '%s' "$response" | jq -r '.verdict // empty')
    score=$(printf '%s' "$response" | jq -r '.score // 0')
    [[ "$score" =~ ^[0-9]+([.][0-9]+)?$ ]] || score="0"
    flag_category=$(printf '%s' "$response" | jq -r '.flag_category // empty')
    local review_infra_failure="false"
    review_category_is_hold "$flag_category" && review_infra_failure="true"
    if [[ "$review_infra_failure" == "true" ]]; then
        local rebase_needs_retry="TRUE"
        if [[ "$flag_category" == "REVIEW_DIFF_TRUNCATED" ]]; then
            rebase_needs_retry="FALSE"
        fi
        db_update "UPDATE pipeline_jobs SET status='review_hold', phase='review_hold',
                   review_verdict=$(sql_escape "$verdict"), review_score=${score:-0},
                   review_flag_category=$(sql_escape "$flag_category"), review_needs_retry=${rebase_needs_retry},
                   error_detail=$(sql_escape "review_infra_failed: category=${flag_category}"),
                   runner_pid=NULL, updated_at=NOW()
                   WHERE job_id='${job_id}' AND status='running' AND commit_hash='${sha}';"
        record_runner_event "$job_id" "ai_review_result" "review_hold" "review_hold" "" "" "" "" "{\"sha\":\"${sha}\",\"flag_category\":\"${flag_category}\"}"
        _notify_ai "$job_id"
        promote_next_queued "AADS"
        return 1
    fi
    if [[ "$verdict" != "APPROVE" ]]; then
        local detail="review_failed: verdict=${verdict} score=${score} category=${flag_category}"
        db_update "UPDATE pipeline_jobs SET status='error', phase='review_failed',
                   review_verdict=$(sql_escape "$verdict"), review_score=${score:-0},
                   error_detail=$(sql_escape "$detail"), runner_pid=NULL,
                   completed_at=NOW(), updated_at=NOW()
                   WHERE job_id='${job_id}' AND status='running';"
        record_runner_event "$job_id" "job_terminal" "error" "review_failed" "" "" "" "" "{\"sha\":\"${sha}\"}"
        _notify_ai "$job_id"
        promote_next_queued "AADS"
        return 1
    fi
    db_update "UPDATE pipeline_jobs SET status='awaiting_approval', phase='awaiting_approval',
               review_verdict='APPROVE', review_score=${score:-0}, error_detail=NULL,
               runner_pid=NULL, approval_requested_at=NOW(), updated_at=NOW()
               WHERE job_id='${job_id}' AND status='running' AND commit_hash='${sha}';"
    if [[ "$(get_job_status "$job_id")" != "awaiting_approval" ]]; then
        _fail_job "$job_id" "$session_id" "deploy_rebase_review_persist_failed" "새 SHA 재검수 승인 대기 상태 저장 실패"
        _notify_ai "$job_id"
        return 1
    fi
    record_runner_event "$job_id" "approval_requested" "awaiting_approval" "awaiting_approval" "" "" "" "" "{\"commit_hash\":\"${sha}\",\"review_verdict\":\"APPROVE\"}"
    runner_handover_record "$job_id" "awaiting_approval"
    post_to_chat "$session_id" "🔔 [Pipeline Runner] origin/main 위 새 SHA AI 재검수 통과. 새 SHA 승인 필요: $job_id (${sha})"
    _notify_ai "$job_id"
    promote_next_queued "AADS"
    return 0
}

# AADS-only read probes. Unknown/missing data is never evidence of a live release.
# These compare configured route/markers and container identity before/after health;
# they do not prove nginx's loaded config atomically or certify standby synchronization.
aads_live_route_snapshot() {
    local state_dir="$1" conf="${AADS_UPSTREAM_CONF:-/etc/nginx/conf.d/aads-upstream.conf}"
    [[ -n "$state_dir" ]] || return 1
    timeout 5 python3 - "$conf" "$state_dir" <<'PY_ROUTE'
import hashlib
import os
import pathlib
import re
import stat
import sys

def read_regular(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("unsupported route file")
        with os.fdopen(fd, "rb", closefd=False) as source:
            data = source.read(limit + 1)
        if len(data) > limit:
            raise ValueError("oversized route file")
        return data
    finally:
        os.close(fd)

try:
    conf = read_regular(sys.argv[1], 1048576)
    state = pathlib.Path(sys.argv[2])
    port_bytes = read_regular(state / ".active_port", 128)
    container_bytes = read_regular(state / ".active_container", 128)
    text = re.sub(r"#[^\n]*", "", conf.decode("utf-8"))
    blocks = re.findall(r"\bupstream\s+aads_api\s*\{([^{}]*)\}", text, re.S)
    if len(blocks) != 1:
        raise ValueError("ambiguous upstream")
    servers = re.findall(r"\bserver\s+([^;]+);", blocks[0])
    active = [row.split()[0] for row in servers if not re.search(r"\b(backup|down)\b", row)]
    if len(active) != 1 or active[0] not in ("127.0.0.1:8100", "127.0.0.1:8102"):
        raise ValueError("unsupported route")
    port = port_bytes.decode("ascii").strip()
    container = container_bytes.decode("ascii").strip()
    if active[0] != "127.0.0.1:" + port or {"8100": "aads-server", "8102": "aads-server-green"}.get(port) != container:
        raise ValueError("route marker mismatch")
    digest = hashlib.sha256(conf + b"\0" + port_bytes + b"\0" + container_bytes).hexdigest()
    print(f"{digest}|{port}|{container}")
except (OSError, UnicodeError, ValueError, IndexError):
    sys.exit(1)
PY_ROUTE
}

aads_live_container_snapshot() {
    local container="$1" row="" cid="" running="" status="" paused="" restarting=""
    local health="" digest="" img="" started="" restarts="" pid="" extra="" tag_digest=""
    case "$container" in aads-server|aads-server-green) ;; *) return 1 ;; esac
    row=$(timeout 5 docker inspect "$container" --format '{{.Id}}|{{.State.Running}}|{{.State.Status}}|{{.State.Paused}}|{{.State.Restarting}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}missing{{end}}|{{.Image}}|{{.Config.Image}}|{{.State.StartedAt}}|{{.RestartCount}}|{{.State.Pid}}' 2>/dev/null) || return 1
    IFS='|' read -r cid running status paused restarting health digest img started restarts pid extra <<< "$row"
    [[ "$cid" =~ ^[0-9a-f]{64}$ && "$running:$status:$paused:$restarting:$health" == "true:running:false:false:healthy" ]] || return 1
    [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ && "$img" =~ ^aads-server(-green)?:[0-9a-f]{7,40}$ ]] || return 1
    [[ "$started" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T && "$restarts" =~ ^[0-9]+$ && "$pid" =~ ^[1-9][0-9]*$ && -z "$extra" && "$row" != *$'\n'* ]] || return 1
    tag_digest=$(timeout 5 docker image inspect "$img" --format '{{.Id}}' 2>/dev/null) || return 1
    [[ "$tag_digest" == "$digest" ]] || return 1
    printf '%s\n' "$row"
}

aads_live_slot_snapshot() {
    local state_dir="$1" route_before="" route_after="" before="" after=""
    local fingerprint="" port="" container="" url="" body="" cid="" running="" status=""
    local paused="" restarting="" health="" digest="" img="" rest=""
    route_before=$(aads_live_route_snapshot "$state_dir") || { echo 'AADS_LIVE_UNKNOWN:route' >&2; return 1; }
    IFS='|' read -r fingerprint port container <<< "$route_before"
    before=$(aads_live_container_snapshot "$container") || { echo 'AADS_LIVE_UNKNOWN:container' >&2; return 1; }
    [[ -n "${AADS_API_URL:-}" ]] || { echo 'AADS_LIVE_UNKNOWN:routed_url' >&2; return 1; }
    for url in "http://127.0.0.1:${port}/api/v1/health" "${AADS_API_URL%/}/api/v1/health"; do
        body=$(curl -fsS --connect-timeout 2 --max-time 4 "$url" 2>/dev/null) || { echo 'AADS_LIVE_UNKNOWN:health_transport' >&2; return 1; }
        if ! printf '%s' "$body" | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if isinstance(d,dict) and d.get("status")=="ok" and d.get("graph_ready") is True else 1)' 2>/dev/null; then
            echo 'AADS_LIVE_UNKNOWN:not_ready' >&2; return 1
        fi
    done
    route_after=$(aads_live_route_snapshot "$state_dir") || { echo 'AADS_LIVE_UNKNOWN:route_readback' >&2; return 1; }
    after=$(aads_live_container_snapshot "$container") || { echo 'AADS_LIVE_UNKNOWN:container_readback' >&2; return 1; }
    [[ "$route_after" == "$route_before" && "$after" == "$before" ]] || { echo 'AADS_LIVE_UNKNOWN:changed_during_probe' >&2; return 1; }
    IFS='|' read -r cid running status paused restarting health digest img rest <<< "$before"
    printf '%s|%s|%s|%s|%s\n' "$container" "$port" "$cid" "$digest" "$img"
}

# A remote ancestor is complete only if the routed API is serving a certified
# release that contains it.  A successful push alone says nothing about deploy.
dashboard_approved_sha_is_live() {
    local repo="$1" approved_sha="$2" job_id="${3:-}"
    local row sha failed route route_after container info running img tag live_sha release_sha rc
    # The delimiter distinguishes an empty success set from a failed DB query.
    row=$(db_exec "SELECT COALESCE((SELECT release_sha FROM deploy_runs WHERE project='AADS' AND component='dashboard' AND target_env='production' AND status='success' ORDER BY id DESC LIMIT 1), '') || '|' || CASE WHEN EXISTS (SELECT 1 FROM deploy_runs WHERE project='AADS' AND component='dashboard' AND target_env='production' AND status='failed') THEN 't' ELSE 'f' END;" 2>/dev/null) || return 2
    IFS='|' read -r sha failed <<< "$row"
    [[ "$failed" == t || "$failed" == f ]] || return 2
    route=$(dashboard_live_route) || return 2
    case "$route" in 3100) container=aads-dashboard ;; 3101) container=aads-dashboard-green ;; *) return 2 ;; esac
    info=$(timeout 5 docker inspect --format '{{.State.Running}}|{{.Config.Image}}' "$container" 2>/dev/null) || return 2
    IFS='|' read -r running img <<< "$info"
    [[ "$running" == true && "$img" =~ ^aads-dashboard:([0-9a-f]{7,40})$ ]] || return 2
    tag="${BASH_REMATCH[1]}"
    live_sha=$(git -C "$repo" rev-parse --verify "${tag}^{commit}" 2>/dev/null) || return 2
    route_after=$(dashboard_live_route) || return 2
    [[ "$route" == "$route_after" ]] || return 2
    if [[ -n "$sha" ]]; then
        [[ "$sha" =~ ^[0-9a-f]{7,40}$ ]] || return 2
        release_sha=$(git -C "$repo" rev-parse --verify "${sha}^{commit}" 2>/dev/null) || return 2
        [[ "$release_sha" == "$live_sha" ]] || return 2
    else
        [[ "$failed" == t ]] || return 2
        [[ -z "$job_id" ]] || record_runner_event "$job_id" "dashboard_live_evidence" "info" "deploying" "" "" "" "" "{\"source\":\"running_container_failed_runs_only\",\"container\":\"${container}\",\"live_sha\":\"${live_sha}\"}"
    fi
    git -C "$repo" rev-parse --verify "${approved_sha}^{commit}" >/dev/null 2>&1 || return 2
    git -C "$repo" merge-base --is-ancestor "$approved_sha" "$live_sha" 2>/dev/null && return 0
    rc=$?
    [[ "$rc" == 1 ]] && return 1
    return 2
}

dashboard_live_route() {
    local config="${AADS_DASHBOARD_NGINX_UPSTREAM:-/etc/nginx/conf.d/aads-upstream.conf}"
    [[ -r "$config" ]] || return 1
    awk '/^[[:space:]]*upstream[[:space:]]+aads_dashboard[[:space:]]*\{/ { in_block=1; next } in_block && /^[[:space:]]*\}/ { in_block=0 } in_block && /^[[:space:]]*server[[:space:]]+127\.0\.0\.1:310[01][[:space:]]/ && $0 !~ /[[:space:]](backup|down)[[:space:];]/ { if (match($0, /127\.0\.0\.1:310[01]/)) { p=substr($0, RSTART+10, 4); n++ } } END { if (n == 1) print p; else exit 1 }' "$config"
}

approved_sha_is_live() {
    local repo="$1" approved_sha="$2" state_dir="$3"
    if [[ "${state_dir%/}" == */aads-dashboard || "${repo%/}" == */aads-dashboard ]]; then
        dashboard_approved_sha_is_live "$repo" "$approved_sha" "${4:-}"
        return $?
    fi
    local release_row="" release_sha="" release_digest="" release_port=""
    local resolved_sha="" active_port="" active_container="" active_digest="" live_slot="" active_id="" active_img=""
    release_row=$(db_exec "SELECT release_sha || '|' || image_digest || '|' || current_slot
        FROM deploy_runs WHERE project='AADS' AND component='api'
        AND target_env='production' AND status='success' AND phase='completed'
        AND image_digest IS NOT NULL AND image_digest <> ''
        AND standby_digest=image_digest
        ORDER BY id DESC LIMIT 1;" 2>/dev/null | tail -1) || return 1
    IFS='|' read -r release_sha release_digest release_port <<< "$release_row"
    [[ "$release_sha" =~ ^[0-9a-f]{12,40}$ && "$release_digest" =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
    resolved_sha=$(git -C "$repo" rev-parse --verify "${release_sha}^{commit}" 2>/dev/null) || return 1
    git -C "$repo" merge-base --is-ancestor "$approved_sha" "$resolved_sha" 2>/dev/null || return 1
    live_slot=$(aads_live_slot_snapshot "$state_dir") || return 1
    IFS='|' read -r active_container active_port active_id active_digest active_img <<< "$live_slot"
    [[ "$active_port" == "$release_port" && "$active_digest" == "$release_digest" ]]
}

# 승인 SHA 가 origin/main 에 이미 있고 원격 head 가 전진한 경우의 판정 → done|proceed|fail
#   live=yes → done / DEPLOY_ONLY 지시서 → proceed(배포 진행) / 그 외 → fail
already_present_decision() {
    local instruction="${1:-}" live="${2:-no}"
    if [[ "$live" == "yes" ]]; then
        echo done
    elif [[ "$live" == "unknown" ]]; then
        echo fail
    elif is_deploy_only_instruction "$instruction"; then
        echo proceed
    else
        echo fail
    fi
}

# ── 배포 반영 게이트 (AADS-RUNNER-DONE-REQUIRES-LIVE-IMAGE, 2026-10-06) ──
# runner-a5761224(20a97a9c) 는 deploy_runs #5599 가 target_drain_busy 로 blocked 인데도
# health 만 보고 status=done · '배포 완료' 를 올렸다. /api/v1/health 는 **옛 이미지**가
# 응답해도 OK 다 — 헬스는 "서비스가 산다" 이지 "내 커밋이 올라갔다" 가 아니다.
# 실행 중인 슬롯 이미지 태그(aads-server[-green]:<sha>)가 job 커밋을 포함할 때만 반영으로 본다.
#
# 활성 라우팅 슬롯만 판정한다. standby 동기화 대기는 반영 여부와 분리한다.
# Config.Image 태그만 같은 정지/불건강/미라우팅 후보는 live가 아니다.
# 출력(stdout 한 줄): live:<container> | queued:<run_id>:<status> | not_live:<run_id|none>:<status|none>
aads_release_live_verdict() {
    local sha="$1"; shift
    local repo c img tag resolved live_slot="" state_dir="${AADS_DEPLOY_STATE_DIR:-}"
    local port="" cid="" digest=""
    [[ "$sha" =~ ^[0-9a-f]{12,40}$ ]] || { echo "not_live:none:none"; return 1; }
    if [[ -z "$state_dir" ]] && declare -p PROJECT_WORKDIR >/dev/null 2>&1; then
        state_dir="${PROJECT_WORKDIR[AADS]:-}"
    fi
    if live_slot=$(aads_live_slot_snapshot "$state_dir"); then
        IFS='|' read -r c port cid digest img <<< "$live_slot"
        tag="${img##*:}"
        if [[ "$sha" == "$tag"* ]]; then
            echo "live:${c}"; return 0
        fi
        for repo in "$@"; do
            [[ -n "$repo" ]] || continue
            resolved=$(git -C "$repo" rev-parse --verify "${tag}^{commit}" 2>/dev/null) || continue
            if git -C "$repo" merge-base --is-ancestor "$sha" "$resolved" 2>/dev/null; then
                echo "live:${c}"; return 0
            fi
        done
    fi
    local row="" run_id="" status=""
    row=$(db_exec "SELECT id || '|' || status FROM deploy_runs
        WHERE upper(trim(project))='AADS'
        AND COALESCE(NULLIF(lower(trim(component)), ''), 'api')='api'
        AND COALESCE(NULLIF(lower(trim(target_env)), ''), 'production')='production'
        AND length(release_sha) >= 12 AND '${sha}' LIKE release_sha || '%'
        ORDER BY (status IN ('queued','running','verifying','syncing_standby')) DESC, id DESC LIMIT 1;" 2>/dev/null | tail -1) || row=""
    IFS='|' read -r run_id status <<< "$row"
    run_id=$(printf '%s' "$run_id" | tr -cd '0-9')
    status=$(printf '%s' "$status" | tr -cd 'A-Za-z0-9_')
    case "$status" in
        queued|running|verifying|syncing_standby)
            echo "queued:${run_id:-none}:${status}"; return 2 ;;
    esac
    echo "not_live:${run_id:-none}:${status:-none}"
    return 1
}

# 0: 반영 확인 — 호출자가 done 으로 진행. 1: 이 함수가 error/deploying 을 이미 기록함.
aads_deploy_live_gate() {
    local job_id="$1" session_id="$2" sha="$3"; shift 3
    local verdict="" rc=0 run_id="" status=""
    verdict=$(aads_release_live_verdict "$sha" "$@") || rc=$?
    case "$verdict" in
        live:*)
            log "  LIVE_IMAGE_OK job=$job_id sha=${sha:0:12} slot=${verdict#live:}"
            return 0 ;;
        queued:*)
            IFS=: read -r _ run_id status <<< "$verdict"
            db_update "UPDATE pipeline_jobs SET status='deploying', phase='deploy_queued',
                       review_feedback=COALESCE(review_feedback,'') || E'\n[배포대기] 운영 이미지에 아직 미반영 — deploy_runs #${run_id} ${status} 진행 중',
                       updated_at=NOW() WHERE job_id='${job_id}';"
            record_runner_event "$job_id" "deploy_queued" "deploying" "deploy_queued" "" "" "" "" "{\"deploy_run_id\":\"${run_id}\",\"deploy_status\":\"${status}\"}"
            post_to_chat "$session_id" "🟡 [Pipeline Runner] 배포 대기 — 아직 운영에 반영되지 않았고 deploy_runs #${run_id} (${status}) 가 진행 중입니다: $job_id"
            log "  DEPLOY_QUEUED job=$job_id deploy_run=#${run_id} status=${status}"
            return 1 ;;
        *)
            IFS=: read -r _ run_id status <<< "${verdict:-not_live:none:none}"
            local detail="deploy_not_live:${run_id:-none}:${status:-none}"
            db_update "UPDATE pipeline_jobs SET status='error', phase='deploy_not_live',
                       error_detail='${detail}',
                       review_feedback=COALESCE(review_feedback,'') || E'\n[배포미반영] 실행 중인 API 슬롯 이미지가 커밋 ${sha:0:12} 를 포함하지 않음 — deploy_runs #${run_id:-none} ${status:-none}',
                       completed_at=NOW(), updated_at=NOW() WHERE job_id='${job_id}';"
            record_runner_event "$job_id" "job_terminal" "error" "deploy_not_live" "" "" "" "" "{\"error_detail\":\"${detail}\"}"
            post_to_chat "$session_id" "🔴 [Pipeline Runner] 배포 미반영 — deploy_runs #${run_id:-none} status=${status:-none}, 운영 이미지에 커밋 ${sha:0:12} 없음: $job_id"
            log "  DEPLOY_NOT_LIVE job=$job_id deploy_run=#${run_id:-none} status=${status:-none}"
            return 1 ;;
    esac
}

# ── deploy_queued 마무리 (AADS-RUNNER-DEPLOY-QUEUED-FINALIZER, 2026-10-06) ──
# aads_deploy_live_gate 는 미반영 + deploy_runs 진행 중이면 status='deploying',
# phase='deploy_queued' 로 두고 끝난다. 그 뒤 이 잡을 done/error 로 닫는 주체가 없어
# done 을 조건으로 건 예약 작업이 WAITING 에 머물렀다. 주기 훅(_recover_stuck_jobs)이
# 같은 판정(aads_release_live_verdict)을 다시 호출해 닫는다.
#   live:*       → done            queued:* → 그대로(쓰기 없음)
#   not_live:*   → error deploy_not_live    queued 가 상한 초과 → error deploy_queued_timeout
# 갱신은 WHERE status='deploying' AND phase='deploy_queued' RETURNING 으로 원자화하고,
# 행이 실제로 바뀐 경우에만 이벤트·채팅·알림을 보낸다(두 러너/두 주기가 겹쳐도 1회).
# 상한은 updated_at 기준이다 — 게이트가 deploy_queued 기록 때 갱신하고 이후 아무도 건드리지 않는다.
AADS_DEPLOY_QUEUED_MAX_SEC="${AADS_DEPLOY_QUEUED_MAX_SEC:-7200}"

aads_finalize_deploy_queued_jobs() {
    [[ -z "${RUNNER_PROJECTS:-}" || ",${RUNNER_PROJECTS}," == *",AADS,"* ]] || return 0
    local rows="" job_id="" sha="" session_id="" age="" verdict="" run_id="" status="" slot=""
    local repo="${PROJECT_WORKDIR[AADS]:-}" claimed="" detail="" phase=""
    rows=$(db_exec "SELECT job_id, COALESCE(commit_hash,''), COALESCE(chat_session_id::text,''),
                           GREATEST(EXTRACT(EPOCH FROM (NOW() - updated_at)),0)::bigint
                    FROM pipeline_jobs
                    WHERE project='AADS' AND status='deploying' AND phase='deploy_queued'
                    ORDER BY updated_at;" 2>/dev/null) || return 0
    [[ -n "$rows" ]] || return 0
    while IFS=$'\x1e' read -r job_id sha session_id age; do
        job_id="${job_id// /}"; sha="${sha// /}"; session_id="${session_id// /}"; age="${age// /}"
        [[ "$job_id" =~ ^(runner-[0-9a-f]+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$ ]] || continue
        [[ "$age" =~ ^[0-9]+$ ]] || age=0
        verdict=$(aads_release_live_verdict "$sha" "$repo") || true
        claimed=""
        case "$verdict" in
            live:*)
                slot="${verdict#live:}"
                claimed=$(db_exec "UPDATE pipeline_jobs SET status='done', phase='done',
                    review_feedback=COALESCE(review_feedback,'') || E'\n[배포반영확인] deploy_queued → 운영 슬롯 ${slot} 이 커밋 ${sha:0:12} 를 포함',
                    deployed_at=NOW(), completed_at=NOW(), updated_at=NOW()
                    WHERE job_id='${job_id}' AND status='deploying' AND phase='deploy_queued'
                    RETURNING job_id;" 2>/dev/null) || claimed=""
                if [[ "${claimed// /}" == "$job_id" ]]; then
                    record_runner_event "$job_id" "job_terminal" "done" "done" "" "" "" "" "{\"deploy_queued_finalized\":\"live\",\"slot\":\"${slot}\"}"
                    runner_handover_record "$job_id" "done"
                    post_to_chat "$session_id" "✅ [Pipeline Runner] 배포 반영 확인 — 운영 슬롯 ${slot} 에 커밋 ${sha:0:12} 반영됨: $job_id"
                    log "  DEPLOY_QUEUED_FINALIZED job=$job_id -> done slot=${slot}"
                    _notify_ai "$job_id"
                fi
                continue ;;
            queued:*)
                IFS=: read -r _ run_id status <<< "$verdict"
                (( age > AADS_DEPLOY_QUEUED_MAX_SEC )) || continue
                phase="deploy_queued_timeout"
                detail="deploy_queued_timeout:${run_id:-none}:${status:-none}" ;;
            *)
                IFS=: read -r _ run_id status <<< "${verdict:-not_live:none:none}"
                phase="deploy_not_live"
                detail="deploy_not_live:${run_id:-none}:${status:-none}" ;;
        esac
        claimed=$(db_exec "UPDATE pipeline_jobs SET status='error', phase='${phase}',
            error_detail='${detail}',
            review_feedback=COALESCE(review_feedback,'') || E'\n[배포미반영] deploy_queued 재확인: ${detail} — 운영 이미지에 커밋 ${sha:0:12} 없음',
            completed_at=NOW(), updated_at=NOW()
            WHERE job_id='${job_id}' AND status='deploying' AND phase='deploy_queued'
            RETURNING job_id;" 2>/dev/null) || claimed=""
        if [[ "${claimed// /}" == "$job_id" ]]; then
            record_runner_event "$job_id" "job_terminal" "error" "$phase" "" "" "" "" "{\"error_detail\":\"${detail}\"}"
            post_to_chat "$session_id" "🔴 [Pipeline Runner] 배포 미반영 — ${detail}, 운영 이미지에 커밋 ${sha:0:12} 없음: $job_id"
            log "  DEPLOY_QUEUED_FINALIZED job=$job_id -> error ${detail}"
            _notify_ai "$job_id"
        fi
    done <<< "$rows"
    return 0
}

# ── autoheal 인계 추적 (AADS-LLM-M6-DEPLOY-REGRESSION-GUARD-RETRY, 2026-09-30) ──
# deploy.sh 는 target_drain_busy·dirty_worktree 로 멈추면 EXIT 트랩에서 같은
# 릴리스의 successor run 을 띄우고 자기 행을 superseded_by_autoheal_* 로 바꾼 뒤
# rc=1 로 나간다. 러너는 그 rc 만 보고 bluegreen_failed 로 확정했다.
# 2026-09-30 실측: runner-a5f21866(da6b42d1) 이 01:25 에 error 로 종결됐는데,
# 같은 SHA 의 successor #5290→#5291→#5292→#5293 이 01:46 에 success_partial 로
# 배포를 끝냈다. 산출물은 운영에 나갔고 작업만 실패로 남았다.
#
# 인계가 확인된 경우에만 successor 사슬을 끝까지 따라가 결과를 판정한다.
# 인계 흔적이 없으면 즉시 1 — 기존 실패 판정을 그대로 유지한다.
#   0: 같은 릴리스가 success/success_partial 로 끝났거나, 다른 run 에 흡수돼
#      approved_sha_is_live 가 확인됨
#   1: 인계 없음 / 사슬이 실패로 끝남 / 상한 소진
# stdout 마지막 줄은 판정 요약이다(review_feedback 에 남긴다).
AADS_AUTOHEAL_FOLLOW_MAX_SEC="${AADS_AUTOHEAL_FOLLOW_MAX_SEC:-2700}"
AADS_AUTOHEAL_FOLLOW_POLL_SEC="${AADS_AUTOHEAL_FOLLOW_POLL_SEC:-30}"
# successor 가 blocked 로 멈춘 직후 autoheal 이 다음 successor 를 등록하기까지의 틈.
# 이 시간 안의 failed/blocked 는 확정으로 보지 않는다.
AADS_AUTOHEAL_FOLLOW_SETTLE_SEC="${AADS_AUTOHEAL_FOLLOW_SETTLE_SEC:-90}"
# 세 시간 값의 관계 (2026-09-30 검수 확정 결함):
#   배포 락 TTL 600s (deploy_lock.py acquire_deploy_lock, 갱신 없음) <
#   DEPLOY_LOCK_MAX_WAIT_SEC 900s (대기하는 쪽) < AADS_AUTOHEAL_FOLLOW_MAX_SEC 2700s (추적하는 쪽)
# 실측 autoheal 사슬(#5290→#5293)이 1,080s 라 추적은 예측 가능하게 락 TTL 을 넘는다.
# 갱신 없이 추적하면 t=600s 에 락이 풀려 다른 잡이 병행 배포를 시작한다(배포 #414 를 죽인 조합).
# 그래서 매 poll 마다 renew 로 TTL 을 되돌리고, 갱신이 거부되면 추적을 멈춘다(fail-closed).
# 대기 측 상한(900s)이 추적 측(2700s)보다 짧으므로 대기 중인 잡은 holder 가 추적 중이어도
# 먼저 deploy_lock_fail 에 닿을 수 있다 — 그래서 재큐잉 메시지에 holder 추적 표시를 남긴다.
# 이탈 사유는 구분해 남긴다: timeout(상한 소진) / deploy_lock_lost(갱신 거부 — 다른 잡이 락을
# 쥐었거나 만료) / deploy_lock_unreadable(갱신 응답 불능). 마지막 둘은 배포 결과가 아니라
# 락 기인 이탈이라 deploy_job 이 runner 이벤트(deploy_autoheal_follow_abandoned)로도 남긴다.
# 갱신 API 가 일시적으로 무응답인 경우(bluegreen 전환 중 API 재기동)는 TTL 여유(600s) 안에서만
# 연속 AADS_AUTOHEAL_FOLLOW_RENEW_MAX_FAIL 회(기본 3 × poll 30s = 90s)까지 견딘다.
AADS_AUTOHEAL_FOLLOW_RENEW_MAX_FAIL="${AADS_AUTOHEAL_FOLLOW_RENEW_MAX_FAIL:-3}"
AUTOHEAL_FOLLOW_TAG="[배포추적]"

# 이 holder 잡이 autoheal successor 를 추적 중인지 — 대기 측 재큐잉 메시지용.
# 추적 중 heartbeat(updated_at)가 poll 마다 갱신되므로 신선도로 "지금" 을 판정한다.
_deploy_holder_follow_tag() {
    local holder="$1"
    [[ "$holder" =~ ^[A-Za-z0-9._:-]+$ ]] || return 0
    local hit
    hit=$(db_exec "SELECT count(*) FROM pipeline_jobs WHERE job_id='${holder}' AND status='deploying'
        AND position('${AUTOHEAL_FOLLOW_TAG}' in COALESCE(review_feedback, '')) > 0
        AND updated_at > NOW() - INTERVAL '180 seconds';" 2>/dev/null | tail -1 | tr -cd '0-9') || hit=""
    [[ "${hit:-0}" -gt 0 ]] && printf ' %s' "successor-추적중"
    return 0
}

# ── deploy.sh 실패 후 "지금 무엇이 운영 중인가" ──────────────────────────
# deploy.sh Phase 7(P0/P1 모니터링)은 트래픽 전환 뒤에 돌고 롤백하지 않는다. 그런데
# 이 러너는 deploy.sh 가 실패하면 무조건 "기존 서비스 유지" 라고 보고했다(2026-10-14
# deploy_runs #5740: 새 릴리스가 운영 중인데 "기존 서비스 유지"). 알림은 deploy.sh 의
# 종료코드가 아니라 nginx 가 실제로 가리키는 슬롯과 그 컨테이너의 이미지 SHA 로 쓴다.
# 출력: "<slot> <sha>" (읽지 못하면 rc=1).
aads_active_slot_state() {
    local conf="${AADS_UPSTREAM_CONF:-/etc/nginx/conf.d/aads-upstream.conf}"
    local line slot port container image
    line=$(grep -m1 '^# Active API slot:' "$conf" 2>/dev/null) || return 1
    slot=$(sed -E 's/^# Active API slot: ([a-z]+) \(([0-9]+)\).*/\1/' <<<"$line")
    port=$(sed -E 's/^# Active API slot: ([a-z]+) \(([0-9]+)\).*/\2/' <<<"$line")
    [[ "$slot" != "$line" && -n "$slot" ]] || return 1
    case "$port" in
        8102) container="aads-server-green" ;;
        *)    container="aads-server" ;;
    esac
    image=$(docker inspect "$container" --format '{{.Config.Image}}' 2>/dev/null) || return 1
    [[ -n "${image##*:}" ]] || return 1
    printf '%s %s\n' "$slot" "${image##*:}"
}

# 두 SHA 가 같은 커밋인가 (한쪽이 12자 약식이어도 접두 비교). 7자 미만은 불일치로 본다.
_aads_sha_match() {
    local a="$1" b="$2" n
    [[ ${#a} -ge 7 && ${#b} -ge 7 ]] || return 1
    n=${#a}
    (( ${#b} < n )) && n=${#b}
    [[ "${a:0:n}" == "${b:0:n}" ]]
}

# 채팅 알림 문구를 정한다. 인자: 릴리스SHA 운영슬롯 운영SHA 배포전운영SHA 컷오버여부(true/false) 로그꼬리
#   운영 SHA = 이번 릴리스 → "새 버전 운영 중" (롤백 안 됨; '기존 서비스 유지' 금지)
#   컷오버가 있었고 운영 SHA = 배포 전 SHA → "이전 버전으로 되돌림"
#   컷오버가 없었고 운영 SHA = 배포 전 SHA → "기존 서비스 유지"
aads_deploy_failure_message() {
    local release="$1" slot="$2" active_sha="$3" pre_sha="$4" cutover="$5" tail_text="$6"
    local running="운영 중 = ${slot}(${active_sha})"
    if [[ -z "$slot" || -z "$active_sha" ]]; then
        printf '🔴 [Runner] AADS bluegreen 배포 실패 — 운영 슬롯 확인 불가, 수동 확인 필요: %s' "$tail_text"
    elif _aads_sha_match "$release" "$active_sha"; then
        printf '🔴 [Runner] AADS bluegreen 배포 후 감시 실패 — 새 버전 운영 중, 롤백 안 됨 (%s): %s' "$running" "$tail_text"
    elif [[ "$cutover" == "true" ]] && _aads_sha_match "$pre_sha" "$active_sha"; then
        printf '🔴 [Runner] AADS bluegreen 배포 실패 — 이전 버전으로 되돌림 (%s): %s' "$running" "$tail_text"
    elif [[ "$cutover" == "true" ]]; then
        printf '🔴 [Runner] AADS bluegreen 배포 실패 — 전환 후 중단, 운영 버전이 이번 릴리스도 배포 전 버전도 아님 (%s), 수동 확인 필요: %s' "$running" "$tail_text"
    else
        printf '🔴 [Runner] AADS bluegreen 배포 실패 — 기존 서비스 유지 (%s): %s' "$running" "$tail_text"
    fi
}

follow_autoheal_successor() {
    local job_id="$1" sha="$2" since_epoch="$3" repo="$4" state_dir="$5" project="${6:-AADS}"
    local max_wait="$AADS_AUTOHEAL_FOLLOW_MAX_SEC" poll="$AADS_AUTOHEAL_FOLLOW_POLL_SEC"
    local settle="$AADS_AUTOHEAL_FOLLOW_SETTLE_SEC"
    [[ "$max_wait" =~ ^[0-9]+$ && "$max_wait" -gt 0 ]] || max_wait=2700
    [[ "$poll" =~ ^[0-9]+$ && "$poll" -gt 0 ]] || poll=30
    [[ "$settle" =~ ^[0-9]+$ ]] || settle=90
    local renew_max="$AADS_AUTOHEAL_FOLLOW_RENEW_MAX_FAIL"
    [[ "$renew_max" =~ ^[0-9]+$ && "$renew_max" -gt 0 ]] || renew_max=3
    if [[ ! "$sha" =~ ^[0-9a-f]{12,40}$ || ! "$since_epoch" =~ ^[0-9]+$ ]]; then
        echo "autoheal_follow: skip (sha/since 형식 오류)"
        return 1
    fi
    local scope="upper(trim(project))='AADS'
        AND COALESCE(NULLIF(lower(trim(component)), ''), 'api')='api'
        AND COALESCE(NULLIF(lower(trim(target_env)), ''), 'production')='production'
        AND length(release_sha) >= 12 AND '${sha}' LIKE release_sha || '%'
        AND created_at >= to_timestamp(${since_epoch})"
    local handoff=""
    handoff=$(db_exec "SELECT count(*) FROM deploy_runs WHERE ${scope}
        AND status='superseded' AND phase LIKE 'superseded_by_autoheal%';" 2>/dev/null | tail -1 | tr -cd '0-9') || handoff=""
    if [[ "${handoff:-0}" -le 0 ]]; then
        echo "autoheal_follow: no_handoff"
        return 1
    fi
    log "  AUTOHEAL_FOLLOW job=$job_id sha=${sha:0:12} — deploy.sh 가 successor 에 인계함, 최대 ${max_wait}s 추적"
    db_update "UPDATE pipeline_jobs SET review_feedback=COALESCE(review_feedback,'') || E'\n${AUTOHEAL_FOLLOW_TAG} deploy.sh 가 autoheal successor 에 인계함 — 최대 ${max_wait}s 추적, 배포 락 매 poll 갱신', updated_at=NOW() WHERE job_id='${job_id}' AND status='deploying';"

    local waited=0 row="" run_id="" status="" phase="" age="" lock_out="" lock_reason="" renew_fail=0
    while :; do
        row=$(db_exec "SELECT id || '|' || status || '|' || COALESCE(phase, '') || '|'
            || GREATEST(0, EXTRACT(EPOCH FROM (NOW() - updated_at)))::bigint
            FROM deploy_runs WHERE ${scope} ORDER BY id DESC LIMIT 1;" 2>/dev/null | tail -1) || row=""
        IFS='|' read -r run_id status phase age <<< "$row"
        [[ "$age" =~ ^[0-9]+$ ]] || age=0
        case "$status" in
            success|success_partial)
                echo "autoheal_follow: success run=#${run_id} status=${status} phase=${phase} waited=${waited}s"
                return 0 ;;
            failed|blocked|cancelled)
                if (( age >= settle )); then
                    echo "autoheal_follow: failed run=#${run_id} status=${status} phase=${phase} waited=${waited}s"
                    return 1
                fi ;;
            superseded)
                # autoheal 사슬은 다음 행이 곧 보인다. 그 밖의 superseded(배치 흡수·
                # 신규 릴리스)는 이 SHA 를 담은 다른 run 이 나갔는지로 판정한다.
                if [[ "$phase" != superseded_by_autoheal* ]] \
                    && approved_sha_is_live "$repo" "$sha" "$state_dir"; then
                    echo "autoheal_follow: success run=#${run_id} status=superseded phase=${phase} live=contained waited=${waited}s"
                    return 0
                fi ;;
        esac
        if (( waited >= max_wait )); then
            echo "autoheal_follow: timeout run=#${run_id:-none} status=${status:-none} phase=${phase:-none} waited=${waited}s"
            return 1
        fi
        # 터미널 판정 뒤에 갱신한다 — 사슬이 이미 끝났다면 락 상태와 무관하게 결과를 따른다.
        lock_out=$(_renew_deploy_lock "$project" "$job_id") || lock_out=""
        if [[ "$lock_out" == *'"renewed":true'* ]]; then
            renew_fail=0
        elif [[ "$lock_out" == *'"renewed":false'* ]]; then
            lock_reason=$(printf '%s' "$lock_out" | sed -n 's/.*"reason":"\([^"]*\)".*/\1/p' | tr -cd 'A-Za-z0-9._-' | cut -c1-40)
            echo "autoheal_follow: deploy_lock_lost run=#${run_id:-none} reason=${lock_reason:-unknown} waited=${waited}s"
            return 1
        else
            renew_fail=$((renew_fail + 1))
            if (( renew_fail >= renew_max )); then
                echo "autoheal_follow: deploy_lock_unreadable run=#${run_id:-none} fails=${renew_fail} waited=${waited}s"
                return 1
            fi
        fi
        db_update "UPDATE pipeline_jobs SET updated_at=NOW() WHERE job_id='${job_id}' AND status='deploying';"
        sleep "$poll"
        waited=$((waited + poll))
    done
}
# ── 배포 락 대기 + 재큐잉 (AADS-LLM-M6-DEPLOY-REGRESSION-GUARD, 2026-09-29) ──
# 예전 셸 경로는 30+60+90=180초만 기다리고 status='error' 로 확정했다. AADS
# bluegreen 배포 실측(deploy_runs success, 24h n=16)은 중앙값 514s·최대 631s 라
# 다른 배포가 돌고 있으면 승인된 작업이 산술적으로 폐기됐다(24h 8건).
# Python 경로(pipeline_runner_service.py 의 _DEPLOY_LOCK_*)와 같은 의미로 맞춘다:
#   - 락 미획득 라운드마다 status='queued', phase='deploy_lock_wait' 로 재큐잉해
#     승인·커밋을 보존한다. phase 가 ('queued','coding') 이 아니므로 코딩 claim 에
#     다시 잡히지 않고, 이 프로세스가 계속 대기한다.
#   - 누적 대기가 DEPLOY_LOCK_MAX_WAIT_SEC 에 닿았을 때만 terminal 로 확정하고
#     error_detail 에 누적 대기와 holder 를 남긴다.
#   - 락 API 무응답이면 기존대로 잠금 없이 진행한다(deploy.sh flock 이 최종 직렬화).
# 기본 900s 는 실측 최대 631s 를 덮는다. 환경변수 이름은 Python 경로와 같다.
DEPLOY_LOCK_MAX_WAIT_SEC="${DEPLOY_LOCK_MAX_WAIT_SEC:-900}"
DEPLOY_LOCK_BACKOFF_SEC="${DEPLOY_LOCK_BACKOFF_SEC:-10 30 60}"
DEPLOY_LOCK_WAIT_PHASE="deploy_lock_wait"
# No deploy process sleeps in this phase; only the delayed approved claim resumes it.
DEPLOY_HANDOFF_WAIT_PHASE="deploy_handoff_wait"

acquire_deploy_lock_with_requeue() {
    local job_id="$1" project="$2" session_id="$3"
    local max_wait="$DEPLOY_LOCK_MAX_WAIT_SEC" result="" holder="unknown" holder_note="" waited=0 requeue=0 backoff
    [[ "$max_wait" =~ ^[0-9]+$ && "$max_wait" -gt 0 ]] || max_wait=900
    local -a backoffs=()
    for backoff in $DEPLOY_LOCK_BACKOFF_SEC; do
        [[ "$backoff" =~ ^[0-9]+$ && "$backoff" -gt 0 ]] && backoffs+=("$backoff")
    done
    (( ${#backoffs[@]} > 0 )) || backoffs=(10 30 60)

    # 획득 시도는 루프 맨 위 한 곳뿐이다 — 이미 쥔 락을 다시 acquire 하면
    # holder=자기자신 으로 "점유" 응답을 받기 때문이다.
    local idx=0
    while :; do
        result=$(curl -sf -X POST -H "X-Monitor-Key: internal" "${AADS_API_URL}/api/v1/ops/locks/deploy/acquire?project=${project}&session_id=${job_id}" 2>/dev/null) || true
        if ! echo "$result" | grep -q '"acquired":false'; then
            if echo "$result" | grep -q '"acquired":true'; then
                (( requeue > 0 )) && log "  DEPLOY_LOCK_ACQUIRED job=$job_id waited=${waited}s requeue=${requeue}"
            else
                log "  DEPLOY_LOCK_API_OK job=$job_id waited=${waited}s — API 응답 없음, 잠금 없이 진행"
            fi
            if (( requeue > 0 )); then
                db_update "UPDATE pipeline_jobs SET status='deploying', phase='deploying', updated_at=NOW()
                           WHERE job_id='${job_id}' AND status='queued' AND phase='${DEPLOY_LOCK_WAIT_PHASE}';"
            fi
            return 0
        fi
        holder=$(printf '%s' "$result" | sed -n 's/.*"holder":"\([^"]*\)".*/\1/p' | tr -cd 'A-Za-z0-9._:-' | cut -c1-80)
        [[ -n "$holder" ]] || holder="unknown"
        # holder 가 autoheal successor 를 추적 중이면 락이 갱신되며 최대 AADS_AUTOHEAL_FOLLOW_MAX_SEC
        # 까지 유지된다 — 대기 상한(DEPLOY_LOCK_MAX_WAIT_SEC)이 먼저 닿을 수 있음을 표시한다.
        holder_note=$(_deploy_holder_follow_tag "$holder" 2>/dev/null) || holder_note=""
        (( waited >= max_wait )) && break
        # 백오프 한 바퀴를 다 돌아도 못 잡았으면 재큐잉으로 기록한다(Python 경로와 같은 단위).
        if (( idx >= ${#backoffs[@]} )); then
            idx=0
            requeue=$((requeue + 1))
            log "  DEPLOY_LOCK_REQUEUE job=$job_id project=$project holder=${holder}${holder_note} waited=${waited}s/${max_wait}s requeue=${requeue}"
            db_update "UPDATE pipeline_jobs SET status='queued', phase='${DEPLOY_LOCK_WAIT_PHASE}',
                       review_feedback=COALESCE(review_feedback,'') || E'\n[배포대기] deploy lock 점유로 재큐잉 ${requeue} (holder=${holder}${holder_note}, 누적대기 ${waited}s/${max_wait}s)',
                       updated_at=NOW() WHERE job_id='${job_id}' AND status IN ('deploying','queued');"
            record_runner_event "$job_id" "deploy_lock_requeued" "queued" "$DEPLOY_LOCK_WAIT_PHASE" "" "" "" "" "{\"holder\":\"${holder}\",\"holder_following_successor\":$([[ -n "$holder_note" ]] && echo true || echo false),\"waited_sec\":${waited},\"max_wait_sec\":${max_wait},\"requeue\":${requeue}}"
            (( requeue == 1 )) && post_to_chat "$session_id" "⏳ [Pipeline Runner] 다른 배포 진행 중(holder=${holder}) — 배포 대기로 재큐잉, 최대 ${max_wait}초 대기: $job_id"
        fi
        backoff=${backoffs[$idx]}
        idx=$((idx + 1))
        (( waited + backoff > max_wait )) && backoff=$((max_wait - waited))
        log "  DEPLOY_LOCK_WAIT job=$job_id project=$project holder=${holder}${holder_note} — ${backoff}초 후 재시도 (누적 ${waited}s/${max_wait}s)"
        sleep "$backoff"
        waited=$((waited + backoff))
    done

    local detail="deploy_lock_fail: waited=${waited}s max_wait=${max_wait}s requeue=${requeue} holder=${holder}"
    log "  DEPLOY_LOCK_FAIL job=$job_id — ${detail}"
    db_update "UPDATE pipeline_jobs SET status='error', phase='deploy_lock_fail',
               error_detail='${detail}',
               review_feedback=COALESCE(review_feedback,'') || E'\n[배포실패] deploy lock 누적대기 ${waited}s(상한 ${max_wait}s) 소진 — holder=${holder}',
               completed_at=NOW(), updated_at=NOW() WHERE job_id='${job_id}';"
    record_runner_event "$job_id" "job_terminal" "error" "deploy_lock_fail" "" "" "" "" "{\"error_detail\":\"deploy_lock_fail\",\"holder\":\"${holder}\",\"waited_sec\":${waited},\"max_wait_sec\":${max_wait},\"requeue\":${requeue}}"
    post_to_chat "$session_id" "⚠️ [Pipeline Runner] 배포 락 누적대기 ${waited}초 소진(holder=${holder}): $job_id"
    _release_deploy_lock "$project" "$job_id"
    _notify_ai "$job_id"
    promote_next_queued "$project"
    return 1
}

# ── 승인된 작업 배포 ──────────────────────────────────────────────────
# ACCT 작업이 aads-server 저장소에 push 된 뒤 여기서 끝낸다. 빌드·배포는 하지 않고 116 의 AADS bluegreen 릴리스가 반영한다.
# 완료 UPDATE 의 commit_hash 는 current_sha 다: 자동 rebase 가 DB commit_hash 와 current_sha 만 새 SHA 로 옮기고
# expected_sha(승인 원본)는 그대로 두므로 expected_sha 로 걸면 정상 push 가 persist 실패로 끝난다.
# 실패 UPDATE 도 status='deploying' 조건을 걸어 취소·종료된 작업을 error 로 덮지 않는다(_fail_job 은 무조건 UPDATE 라 쓰지 않는다).
acct_release_via_aads() {
    local job_id="$1" session_id="$2" project="$3" sha="$4"
    local reason="acct_release_via_aads_bluegreen" done_row="" fail_row=""
    done_row=$(db_exec "UPDATE pipeline_jobs SET status='done', phase='acct_release_via_aads',
               review_feedback=COALESCE(review_feedback,'') || E'\n[게이트] ACCT 작업은 aads-server 저장소에 push 까지만 수행 — 운영 반영은 AADS bluegreen 릴리스가 맡음',
               error_detail=NULL, deployed_at=NULL, completed_at=NOW(), updated_at=NOW()
               WHERE job_id='${job_id}' AND status='deploying' AND commit_hash='${sha}' RETURNING job_id;" 2>/dev/null) || done_row=""
    if [[ -n "${done_row//[[:space:]]/}" && "$(get_job_status "$job_id")" == "done" ]]; then
        log "  ACCT_RELEASE_VIA_AADS job=$job_id sha=${sha:0:12} — push 까지만 수행, 운영 반영은 AADS bluegreen"
        record_runner_event "$job_id" "job_terminal" "done" "acct_release_via_aads" "" "" "" "" "{\"reason\":\"${reason}\",\"sha\":\"${sha}\"}"
        runner_handover_record "$job_id" "done"
        post_to_chat "$session_id" "✅ [Pipeline Runner] ACCT 작업을 aads-server 저장소에 push 했습니다 (빌드·배포 건너뜀, 운영 반영은 AADS bluegreen 릴리스): $job_id"
        _release_deploy_lock "$project" "$job_id"
        _notify_ai "$job_id"
        promote_next_queued "$project"
        return 0
    fi
    fail_row=$(db_exec "UPDATE pipeline_jobs SET status='error', phase='error',
               error_detail='acct_release_persist_failed',
               result_output='ACCT 작업 완료 기록 실패 (push 는 완료됨, sha=${sha})',
               completed_at=NOW(), updated_at=NOW()
               WHERE job_id='${job_id}' AND status='deploying' RETURNING job_id;" 2>/dev/null) || fail_row=""
    if [[ -n "${fail_row//[[:space:]]/}" ]]; then
        log "  FAIL_FAST job=$job_id type=acct_release_persist_failed: ACCT 작업 완료 기록 실패"
        record_runner_event "$job_id" "job_terminal" "error" "error" "" "" "" "" "{\"error_detail\":\"acct_release_persist_failed\"}"
        post_to_chat "$session_id" "❌ [Pipeline Runner] 사전 검증 실패 (acct_release_persist_failed): ACCT 작업 완료 기록 실패 — push 는 완료됨"
        _notify_ai "$job_id"
    else
        log "  ACCT_RELEASE_VIA_AADS_SKIPPED job=$job_id — 상태가 deploying 이 아니어서 덮어쓰지 않음"
    fi
    _release_deploy_lock "$project" "$job_id"
    promote_next_queued "$project"
    return 1
}

# Missing cross-host handoffs alone are retryable. Existing paths always reach the strict preflight.
deploy_restore_missing_handoff() {
    local job_id="$1" session_id="$2" repo="$3" wt="$4" sha="$5"
    local host alias tip="" src remote_repo attempt max="${RUNNER_DEPLOY_HANDOFF_WAIT_MAX:-3}"
    local incoming="refs/runner-handoff-pull/${job_id}-$$"
    [[ ! -e "$wt" && ! -L "$wt" ]] || return 0
    [[ "$job_id" =~ ^[A-Za-z0-9_-]+$ && "$sha" =~ ^[0-9a-f]{40}$ \
        && "$wt" == "/tmp/aads-wt-${job_id}" && "$repo" =~ ^/[A-Za-z0-9._/-]+$ ]] || {
        _fail_job "$job_id" "$session_id" "deploy_worktree_not_isolated" "handoff identity/path invalid"
        return 1
    }
    host=$(db_exec "SELECT COALESCE(runner_host,'') FROM pipeline_jobs WHERE job_id='${job_id}';") || return 1
    [[ -n "$host" && "$host" != "${RUNNER_HOST_NAME:-}" && "$host" != "${RUNNER_HOSTNAME:-}" && "$host" != "$(hostname -s)" ]] || return 0
    [[ "$host" =~ ^[A-Za-z0-9._-]+$ ]] || {
        _fail_job "$job_id" "$session_id" "deploy_worktree_not_isolated" "handoff host invalid"
        return 1
    }
    if git -C "$repo" show-ref --verify --quiet "refs/runner-handoff/${job_id}"; then
        tip=$(git -C "$repo" rev-parse --verify "refs/runner-handoff/${job_id}^{commit}") || tip="invalid"
    else
        alias=$(runner_artifact_ssh_alias "$host") || alias="$host"
        [[ "$alias" =~ ^[A-Za-z0-9._-]+$ ]] || return 1
        # Discover the source repository from its registered job worktree, never from shell input.
        remote_repo=$(timeout 30 ssh -o BatchMode=yes -o ConnectTimeout=8 "$alias" \
            "git -C '$wt' rev-parse --path-format=absolute --git-common-dir" </dev/null 2>/dev/null) || remote_repo=""
        if [[ -n "$remote_repo" && ! "$remote_repo" =~ ^/[A-Za-z0-9._/-]+/\.git$ ]]; then
            _fail_job "$job_id" "$session_id" "deploy_worktree_not_isolated" "handoff remote repository path invalid"
            return 1
        fi
        remote_repo="${remote_repo%/.git}"
        # Handoff sweep uses the same absolute repository path on both hosts if the source worktree was removed.
        remote_repo="${remote_repo:-$repo}"
        for src in "refs/runner-artifacts/${job_id}" "refs/runner-handoff/${job_id}"; do
            if GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=8" timeout 60 \
                git -C "$repo" fetch --no-tags "$alias:$remote_repo" "$src:$incoming" </dev/null >/dev/null 2>&1; then
                tip=$(git -C "$repo" rev-parse --verify "${incoming}^{commit}") || tip="invalid"
                git -C "$repo" update-ref -d "$incoming" >/dev/null 2>&1 || true
                break
            fi
        done
    fi
    if [[ -n "$tip" ]]; then
        if [[ "$tip" != "$sha" ]]; then
            _fail_job "$job_id" "$session_id" "deploy_worktree_not_isolated" "handoff SHA mismatch expected=$sha actual=$tip"
            return 1
        fi
        if git -C "$repo" worktree add --detach "$wt" "$sha" >/dev/null 2>&1; then
            log "  DEPLOY_HANDOFF_PULL_OK job=$job_id sha=$sha"
            return 0
        fi
        _fail_job "$job_id" "$session_id" "deploy_worktree_not_isolated" "handoff worktree creation/ownership failed"
        return 1
    fi
    log "  DEPLOY_HANDOFF_PULL_FAILED job=$job_id host=$host"
    [[ "$max" =~ ^[1-9][0-9]{0,5}$ ]] || max=3
    # Persist the attempt and state together; ordinary execution/model retry budgets are untouched.
    attempt=$(db_exec "UPDATE pipeline_jobs SET
        logs=COALESCE(logs,'[]'::jsonb) || jsonb_build_array(jsonb_build_object('event','deploy_handoff_wait','ts',NOW()::text)),
        status='queued', phase='${DEPLOY_HANDOFF_WAIT_PHASE}', updated_at=NOW()
        WHERE job_id='${job_id}' AND status='deploying'
        RETURNING (SELECT count(*) FROM jsonb_array_elements(logs) e WHERE e->>'event'='deploy_handoff_wait');") || return 1
    [[ "$attempt" =~ ^[0-9]+$ ]] || return 1
    if (( attempt > max )); then
        _fail_job "$job_id" "$session_id" "deploy_worktree_not_isolated" "handoff_missing attempts=$attempt/$max"
    else
        log "  DEPLOY_HANDOFF_REQUEUE job=$job_id attempt=$attempt/$max"
        record_runner_event "$job_id" "deploy_handoff_requeued" "queued" "$DEPLOY_HANDOFF_WAIT_PHASE" "" "" "" "" "{\"attempt\":$attempt,\"max\":$max}"
    fi
    return 1
}

deploy_job() {
    local job_id="$1" project="$2" session_id="$3"
    local delegate_push_only="${4:-false}"
    local _job_instruction=""
    _job_instruction=$(get_job_instruction "$job_id")
    if [[ "$delegate_push_only" == true ]]; then
        # 위임 경로는 push 전에도 배포 금지 판정을 확인한다.
        if [[ "$project" == KIS ]] || ! instruction_forbids_deploy "$_job_instruction"; then
            _fail_job "$job_id" "$session_id" "deploy_directive_unverifiable" "위임 push 전용 지시서 검증 실패"
            return 1
        fi
    fi
    local _go100_release_units="" _go100_release_scope=""
    if [[ "$project" == "GO100" ]]; then
        go100_validate_release_instruction "$job_id" "$session_id" "$_job_instruction" \
            _go100_release_units _go100_release_scope || return 1
    fi
    local workdir
    if ! workdir=$(resolve_project_workdir "$project" "$_job_instruction"); then
        fail_invalid_aads_target "$job_id" "$session_id"
        return 1
    fi
    local target_repo="default"
    if is_aads_dashboard_instruction "$project" "$_job_instruction"; then
        target_repo="aads-dashboard"
    fi
    if [[ -z "$workdir" || ! -d "$workdir" ]]; then
        if [[ "$delegate_push_only" == true ]]; then
            _fail_job "$job_id" "$session_id" "deploy_git_missing" "위임 push 저장소 없음: $project"
        fi
        return 1
    fi

    log "[deploy_job] start job_id=$job_id project=$project"
    log "▶ DEPLOY job=$job_id project=$project target=$target_repo workdir=$workdir"

    # Redis deploy lock 획득 (동시 배포 방지) — 실측 배포시간 기반 대기 + 재큐잉
    # (AADS-LLM-M6-DEPLOY-REGRESSION-GUARD). 상한 초과 시 terminal 처리는 함수가 끝낸다.
    if ! acquire_deploy_lock_with_requeue "$job_id" "$project" "$session_id"; then
        return 1
    fi

    if [[ "$delegate_push_only" == true ]]; then
        post_to_chat "$session_id" "🚀 [Pipeline Runner] 승인 SHA push 확인: $job_id"
    else
        post_to_chat "$session_id" "🚀 [Pipeline Runner] 배포 시작: $job_id"
    fi

    local main_workdir="$workdir"
    local worktree_dir="/tmp/aads-wt-${job_id}"

    local expected_sha current_sha push_state=""
    expected_sha=$(db_exec "SELECT COALESCE(commit_hash,'') FROM pipeline_jobs WHERE job_id='${job_id}';" 2>/dev/null | tr -d '[:space:]') || expected_sha=""
    if [[ "$delegate_push_only" == true ]]; then
        # 이미 반영된 SHA 는 작업 폴더가 사라졌어도 원격 main 기준으로 종결한다.
        # 신규 push 에만 원본 worktree 를 요구하고 운영 폴더 동기화·복구는 생략한다.
        current_sha="$expected_sha"
        push_state=$(classify_push_state "$main_workdir" "$current_sha")
        if [[ "$push_state" == fast_forward ]]; then
            local common_dir
            if ! verify_isolated_job_worktree "$job_id" "$worktree_dir" "$main_workdir" ||
                ! common_dir=$(git -C "$main_workdir" rev-parse --path-format=absolute --git-common-dir 2>/dev/null) ||
                [[ "$common_dir" != "$(git -C "$worktree_dir" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" ||
                   "$current_sha" != "$(git -C "$worktree_dir" rev-parse HEAD 2>/dev/null)" ]]; then
                _fail_job "$job_id" "$session_id" "deploy_worktree_not_isolated" "위임 push 저장소 또는 승인 SHA 불일치"
                _release_deploy_lock "$project" "$job_id"
                return 1
            fi
        elif [[ "$push_state" != already_present ]]; then
            _fail_job "$job_id" "$session_id" "push_fail" "위임 push 사전판별 실패: $push_state"
            _release_deploy_lock "$project" "$job_id"
            return 1
        fi
    else
        if ! deploy_restore_missing_handoff "$job_id" "$session_id" "$main_workdir" "$worktree_dir" "$expected_sha"; then
            _release_deploy_lock "$project" "$job_id"
            promote_next_queued "$project"
            return 1
        fi
        if [[ "$project" == "AADS" ]]; then
            if ! deploy_isolated_git_preflight "$job_id" "$project" "$session_id" "$main_workdir" "$worktree_dir" "$expected_sha"; then
                _release_deploy_lock "$project" "$job_id"
                promote_next_queued "$project"
                return 1
            fi
            expected_sha="${DEPLOY_ISOLATED_EFFECTIVE_SHA:-$expected_sha}"
        elif ! deploy_git_preflight "$job_id" "$project" "$session_id" "$main_workdir"; then
            _release_deploy_lock "$project" "$job_id"
            promote_next_queued "$project"
            return 1
        fi

        if [[ "$project" != "AADS" ]] && ! ensure_approved_job_worktree "$job_id" "$worktree_dir" "$main_workdir" "$expected_sha"; then
            _fail_job "$job_id" "$session_id" "deploy_worktree_not_isolated" "BLOCK: 승인/배포 push 거부 — isolated runner worktree 복구/검증 실패 (${worktree_dir})"
            _release_deploy_lock "$project" "$job_id"
            return 1
        fi

        current_sha=$(git -C "$worktree_dir" rev-parse HEAD 2>/dev/null || true)
        if [[ ! "$expected_sha" =~ ^[0-9a-f]{40}$ || "$current_sha" != "$expected_sha" ]]; then
            _fail_job "$job_id" "$session_id" "deploy_commit_sha_mismatch" "BLOCK: 승인 commit SHA가 비어 있거나 runner worktree HEAD와 불일치 (expected=${expected_sha:-empty}, head=${current_sha:-empty})"
            _release_deploy_lock "$project" "$job_id"
            return 1
        fi

        local _pre_sha _py_changed="false"
        _pre_sha=$(git -C "$worktree_dir" rev-parse "${current_sha}^" 2>/dev/null || true)
        git -C "$worktree_dir" diff-tree --no-commit-id --name-only -r "$current_sha" 2>/dev/null | grep -q '\.py$' && _py_changed="true"

        push_state=$(classify_push_state "$worktree_dir" "$current_sha")
    fi

    local lock_file="/tmp/pipeline-deploy-${project}.lock" push_out push_err push_exit=0 push_diag="" push_lock_fd=""
    local push_recheck="" push_skipped="false" stale_detail=""

    # ── push 전 사전 판별 — non-fast-forward 를 불투명한 거부로 만들지 않는다 ──
    log "  PUSH_PRECHECK job=$job_id sha=$current_sha state=$push_state"

    # 원격 조회 실패는 판별 불가이므로 AADS 릴리스에서 차단한다.
    if [[ "$project" == "AADS" && "$push_state" == "fetch_fail" ]]; then
        _fail_job "$job_id" "$session_id" "deploy_origin_missing" "승인 SHA push 사전판별 실패: fetch_fail"
        _release_deploy_lock "$project" "$job_id"
        return 1
    fi

    if [[ "$push_state" == "already_present" ]]; then
        push_skipped="true"
        log "  PUSH_ALREADY_PRESENT job=$job_id sha=$current_sha — origin/main 에 이미 포함되어 push 생략"
        if [[ "$delegate_push_only" == true ]]; then
            log "  DELEGATE_PUSH_ONLY job=$job_id sha=$current_sha already_in_main"
        else
            record_git_diagnostics "$job_id" "push_already_present" "$worktree_dir" 0 "" "" >/dev/null
        fi
    elif [[ "$push_state" == "stale_base" ]]; then
        # 겹치는 파일이 없으면 최신 origin/main 위로 옮겨 붙인다. 겹치면 사람이 본다.
        local rebased_sha=""
        if rebased_sha=$(attempt_stale_base_rebase "$worktree_dir" "$current_sha" "$job_id"); then
            log "  PUSH_AUTO_REBASED job=$job_id ${current_sha} -> ${rebased_sha}"
            record_runner_event "$job_id" "push_stale_base_rebased" "info" "auto_rebase" "" "" "" "" "{\"from\":\"${current_sha}\",\"to\":\"${rebased_sha}\"}"
            local inherit_verdict="" inherit_reason="" inherit_from="" inherit_pid=""
            if [[ "$project" == "AADS" ]]; then
                read -r inherit_verdict inherit_reason inherit_from inherit_pid \
                    <<< "$(inherit_approval_decision "$job_id" "$worktree_dir" "$rebased_sha")" || true
                log "  APPROVAL_INHERIT_CHECK job=$job_id verdict=${inherit_verdict:-none} reason=${inherit_reason:-none} approved=${inherit_from:--} patch_id=${inherit_pid:--}"
            fi
            if [[ "$project" == "AADS" && "$inherit_verdict" == "inherit" ]]; then
                # 내용(patch-id)이 승인된 SHA 와 같다 — 승인을 상속해 배포를 이어간다.
                # review_verdict / review_request_id 는 승인 이력이므로 지우지 않는다.
                db_update "UPDATE pipeline_jobs SET commit_hash='${rebased_sha}',
                           review_feedback=COALESCE(review_feedback,'') || E'\n' || $(sql_escape "[승인상속] patch-id 동일(${inherit_pid}) — ${current_sha}→${rebased_sha}"),
                           updated_at=NOW()
                           WHERE job_id='${job_id}' AND status='deploying' AND commit_hash='${current_sha}';"
                if [[ "$(db_exec "SELECT COALESCE(commit_hash,'') FROM pipeline_jobs WHERE job_id='${job_id}';" 2>/dev/null | tr -d '[:space:]')" != "$rebased_sha" ]]; then
                    _fail_job "$job_id" "$session_id" "deploy_rebase_inherit_persist_failed" "승인 상속 SHA 저장 실패"
                    _release_deploy_lock "$project" "$job_id"
                    return 1
                fi
                record_runner_event "$job_id" "approval_inherited_same_patch_id" "info" "approved" "" "" "" "" "{\"from\":\"${current_sha}\",\"to\":\"${rebased_sha}\",\"patch_id\":\"${inherit_pid}\",\"approved_sha\":\"${inherit_from}\"}"
                current_sha="$rebased_sha"
                expected_sha="$rebased_sha"
                _pre_sha=$(git -C "$worktree_dir" rev-parse "${current_sha}^" 2>/dev/null || true)
                push_state="fast_forward"
            elif [[ "$project" == "AADS" ]]; then
                record_runner_event "$job_id" "approval_inherit_skipped" "info" "auto_rebase" "" "" "" "" "{\"reason\":\"${inherit_reason:-unknown}\",\"from\":\"${current_sha}\",\"to\":\"${rebased_sha}\",\"approved_sha\":\"${inherit_from:--}\"}"
                if [[ "$inherit_reason" == inherit_limit_exceeded* ]]; then
                    db_update "UPDATE pipeline_jobs SET review_feedback=COALESCE(review_feedback,'') || E'\n' || $(sql_escape "[승인상속 중단] ${inherit_reason} — base 경합 반복, 사람 재승인 필요 (AADS_APPROVAL_INHERIT_MAX=${AADS_APPROVAL_INHERIT_MAX:-5})"),
                               updated_at=NOW() WHERE job_id='${job_id}';"
                fi
                # 승인된 SHA 와 내용이 다르거나 증명할 수 없으므로 새 diff 를 AI 재검수하고 CEO 재승인을 받는다.
                # 재큐잉은 새 실행이다. started_at 을 두면 승인 대기 시간까지 MAX_RUNTIME 에 합산돼 좀비로 오진된다(2026-09-30 runner-e3b882c2, 7710s).
                # 상태 조건 AND status='deploying' 이 이미 있어 terminate 가 쓴 error 를 덮지 못한다(START 와 같은 원칙).
                db_update "UPDATE pipeline_jobs SET status='running', phase='ai_review',
                           started_at=NOW(), commit_hash='${rebased_sha}', review_verdict=NULL,
                           review_request_id=NULL, runner_pid=${BASHPID}, completed_at=NULL,
                           updated_at=NOW() WHERE job_id='${job_id}' AND status='deploying';"
                if [[ "$(get_job_status "$job_id")" != "running" ]]; then
                    _fail_job "$job_id" "$session_id" "deploy_rebase_requeue_failed" "새 SHA 재검수 상태 저장 실패"
                    _release_deploy_lock "$project" "$job_id"
                    return 1
                fi
                record_runner_event "$job_id" "deploy_stale_rebased_requeued" "running" "ai_review" "" "" "" "" "{\"from\":\"${current_sha}\",\"to\":\"${rebased_sha}\"}"
                _release_deploy_lock "$project" "$job_id"
                # The durable request is polled in a separate process; the
                # deploy worker can accept another job while review runs.
                (
                    trap '_rc=$?; _finalize_rebase_review_worker "'"$job_id"'" "'"$session_id"'" "$_rc"; exit $_rc' EXIT
                    review_rebased_aads_sha "$job_id" "$session_id" "$worktree_dir" "$rebased_sha"
                ) 9>&- </dev/null >/dev/null 2>&1 &
                local review_worker_pid=$!
                db_update "UPDATE pipeline_jobs SET runner_pid=${review_worker_pid}, updated_at=NOW()
                           WHERE job_id='${job_id}' AND status='running' AND commit_hash='${rebased_sha}';"
                return 0
            else
                db_update "UPDATE pipeline_jobs SET commit_hash='${rebased_sha}', updated_at=NOW() WHERE job_id='${job_id}';"
                current_sha="$rebased_sha"
                push_state="fast_forward"
            fi
        else
            if [[ "$project" == "AADS" ]]; then
                _fail_job "$job_id" "$session_id" "deploy_isolated_push_state" "승인 SHA push 사전판별 실패: stale_base; 자동 rebase 안전 조건 미충족" "deploy_isolated_push_state: stale_base"
                _release_deploy_lock "$project" "$job_id"
                return 1
            fi
            stale_detail="push_stale_base: 승인 SHA(${current_sha}) 의 base 가 origin/main 보다 낡아 non-fast-forward 입니다. force push 는 금지이므로 자동 복구하지 않습니다 — 최신 origin/main 위에서 재작업 후 재승인하십시오."
            db_update "UPDATE pipeline_jobs SET status='error', phase='push_stale_base',
                       error_detail=$(sql_escape "$stale_detail"),
                       review_feedback=COALESCE(review_feedback,'') || E'\n[자동] push 사전판별 stale_base — 최신 origin/main 기준 재작업 필요',
                       completed_at=NOW(), updated_at=NOW() WHERE job_id='${job_id}';"
            record_git_diagnostics "$job_id" "push_stale_base" "$worktree_dir" 1 "" "" >/dev/null
            record_runner_event "$job_id" "job_terminal" "error" "push_stale_base" "" "" "" "" "{\"error_detail\":\"push_stale_base\"}"
            post_to_chat "$session_id" "🔴 [Pipeline Runner] push 중단 — 승인 SHA 의 base 가 낡음(non-fast-forward): $job_id (${stale_detail:0:400})"
            _release_deploy_lock "$project" "$job_id"
            promote_next_queued "$project"
            return 1
        fi
    fi

    if [[ "$push_skipped" != "true" ]]; then
        push_out=$(mktemp "/tmp/pipeline-push-${job_id}.out.XXXXXX")
        push_err=$(mktemp "/tmp/pipeline-push-${job_id}.err.XXXXXX")
        if ! exec {push_lock_fd}>"$lock_file"; then
            push_exit=75
            echo "failed to open push lock fd: $lock_file" >"$push_err"
        else
            {
                if flock -w 300 "$push_lock_fd"; then
                    runner_push_release "$job_id" "$worktree_dir" "$current_sha" || push_exit=$?
                else
                    push_exit=75
                fi
            } >"$push_out" 2>"$push_err"
            exec {push_lock_fd}>&-
        fi
        # push 실패 시 1회 재판별 — 동시 push 경합으로 이미 반영된 경우는 성공 처리
        if [[ "$push_exit" -ne 0 ]]; then
            push_recheck=$(classify_push_state "$worktree_dir" "$current_sha")
            log "  PUSH_RECHECK job=$job_id exit=$push_exit state=$push_recheck"
            if [[ "$push_recheck" == "already_present" ]]; then
                log "  PUSH_RACE_RESOLVED job=$job_id — push 는 거부됐으나 승인 SHA 가 origin/main 에 이미 존재"
                push_exit=0
            fi
        fi
        push_diag=$(record_git_diagnostics "$job_id" "$([[ "$push_exit" -eq 0 ]] && echo push_succeeded || echo push_failed)" \
            "$worktree_dir" "$push_exit" "$(tail -30 "$push_out")" "$(tail -30 "$push_err")")
        rm -f "$push_out" "$push_err"
    fi

    if [[ "$push_exit" -ne 0 ]]; then
        local push_error_detail failure_sql
        push_error_detail="push_fail(state=${push_state}/recheck=${push_recheck:-none}): ${push_diag:0:1700}"
        failure_sql="UPDATE pipeline_jobs SET status='error', phase='push_fail',
                   error_detail=$(sql_escape "$push_error_detail"),
                   review_feedback=COALESCE(review_feedback,'') || E'\n[자동] isolated worktree git push 실패 — 진단은 error_detail/logs 참조',
                   completed_at=NOW(), updated_at=NOW() WHERE job_id='${job_id}'"
        if [[ "$delegate_push_only" == true ]]; then
            # push 중 취소되거나 승인 SHA 가 바뀐 작업의 상태를 덮지 않는다.
            local failed_job
            if ! failed_job=$(db_exec "$failure_sql AND status='deploying' AND commit_hash='${current_sha}'
                    RETURNING job_id;" -v ON_ERROR_STOP=1) || [[ "$failed_job" != "$job_id" ]]; then
                log "  DELEGATE_PUSH_ONLY_FAILURE_NOT_RECORDED job=$job_id sha=$current_sha"
                _release_deploy_lock "$project" "$job_id"
                return 1
            fi
        else
            db_update "$failure_sql;"
        fi
        record_runner_event "$job_id" "job_terminal" "error" "push_fail" "" "" "" "" "{\"error_detail\":\"push_fail\"}"
        post_to_chat "$session_id" "🔴 [Pipeline Runner] git push 실패 — 배포 중단: $job_id (${push_error_detail:0:500})"
        _release_deploy_lock "$project" "$job_id"
        _notify_ai "$job_id"
        promote_next_queued "$project"
        return 1
    fi
    log "  GIT_PUSH_OK job=$job_id sha=$current_sha worktree=$worktree_dir"
    local already_present_remote_sha=""
    if [[ "$delegate_push_only" != true && "$project" == "AADS" && "$push_state" == "already_present" ]]; then
        already_present_remote_sha=$(git -C "$worktree_dir" ls-remote origin refs/heads/main 2>/dev/null | awk 'NR==1 {print $1}') || already_present_remote_sha=""
    fi
    local _ap_diverged="false" _ap_decision="" _ap_live="no" _ap_instruction="" _ap_deploy_only_proceed="false" _ap_live_rc=0
    if [[ "$delegate_push_only" != true && "$project" == "AADS" && "$push_state" == "already_present" \
        && "$already_present_remote_sha" != "$expected_sha" \
        && "$already_present_remote_sha" =~ ^[0-9a-f]{40}$ ]]; then
        _ap_diverged="true"
        _ap_instruction=$(read_job_instruction_strict "$job_id") || _ap_instruction=""
        approved_sha_is_live "$worktree_dir" "$expected_sha" "$main_workdir" "$job_id" && _ap_live="yes" || _ap_live_rc=$?
        if [[ "${main_workdir%/}" == */aads-dashboard && "$_ap_live_rc" -eq 2 ]]; then
            _ap_live="unknown"
        fi
        _ap_decision=$(already_present_decision "$_ap_instruction" "$_ap_live")
        if [[ "$_ap_decision" == "proceed" ]]; then
            # DEPLOY_ONLY 는 승인 SHA 가 정의상 origin 에 있다 — 미반영이면 실패가 아니라 배포 대상이다.
            _ap_deploy_only_proceed="true"
            log "  DEPLOY_ONLY_ALREADY_PRESENT_PROCEED job=$job_id sha=$expected_sha remote=$already_present_remote_sha"
            record_runner_event "$job_id" "deploy_only_already_present_proceed" "info" "deploying" "" "" "" "" "{\"sha\":\"${expected_sha}\",\"remote_sha\":\"${already_present_remote_sha}\"}"
        fi
    fi
    if [[ "$_ap_diverged" == "true" && "$_ap_decision" != "proceed" ]]; then
        if [[ "$_ap_decision" != "done" ]]; then
            _fail_job "$job_id" "$session_id" "deploy_already_present_unverified" "원격 포함 SHA 의 활성 릴리스 검증 실패"
            _release_deploy_lock "$project" "$job_id"
            promote_next_queued "$project"
            return 1
        fi
        db_update "UPDATE pipeline_jobs SET status='done', phase='deploy_already_present',
                   error_detail=NULL, completed_at=NOW(), updated_at=NOW()
                   WHERE job_id='${job_id}' AND status='deploying' AND commit_hash='${expected_sha}';"
        if [[ "$(get_job_status "$job_id")" != "done" ]]; then
            _fail_job "$job_id" "$session_id" "deploy_already_present_persist_failed" "이미 반영된 승인 SHA 완료 기록 실패"
            _release_deploy_lock "$project" "$job_id"
            return 1
        fi
        record_runner_event "$job_id" "job_terminal" "done" "deploy_already_present" "" "" "" "" "{\"sha\":\"${current_sha}\"}"
        runner_handover_record "$job_id" "done"
        _release_deploy_lock "$project" "$job_id"
        _notify_ai "$job_id"
        promote_next_queued "$project"
        return 0
    fi
    if [[ "$delegate_push_only" != true && "$project" == "AADS" ]]; then
        local pushed_remote_sha
        pushed_remote_sha=$(git -C "$worktree_dir" ls-remote origin refs/heads/main 2>/dev/null | awk 'NR==1 {print $1}') || pushed_remote_sha=""
        if [[ "$_ap_deploy_only_proceed" == "true" && "$current_sha" == "$expected_sha" ]] \
            && git -C "$worktree_dir" merge-base --is-ancestor "$expected_sha" origin/main 2>/dev/null; then
            : # DEPLOY_ONLY: origin/main 이 승인 SHA 보다 전진했어도 승인 SHA 가 조상이면 승인 SHA 그대로 배포한다
        elif [[ "$pushed_remote_sha" != "$expected_sha" || "$current_sha" != "$expected_sha" ]]; then
            _fail_job "$job_id" "$session_id" "deploy_isolated_remote_changed" "승인 SHA와 실제 origin/main 불일치: 배포 차단"
            _release_deploy_lock "$project" "$job_id"
            return 1
        fi
    fi
    db_update "UPDATE pipeline_jobs SET updated_at=NOW() WHERE job_id='${job_id}' AND status='deploying';"

    # ── 지시서의 배포 금지 제약 강제 (AADS-RUNNER-DEPLOY-DIRECTIVE-GATE) ──
    # 2026-09-16 11:06 GO100 runner-1791da41 의 지시서에는 "커밋까지만, 배포·재기동
    # 절대 금지" 가 명시돼 있었는데 승인 즉시 push→빌드→배포가 돌았고, 그 배포가
    # 헬스체크에 실패해 11:09 에 P0 청산 안전장치를 자동 revert 시켰다.
    # 사람이 쓴 제약은 코드가 막지 않으면 지켜지지 않는다(R-ERRBOOK).
    local job_instruction="" _deploy_directive_state=""
    if [[ "${delegate_push_only:-false}" == true ]]; then
        job_instruction="$_job_instruction"
    elif ! job_instruction=$(read_job_instruction_strict "$job_id"); then
        _fail_job "$job_id" "$session_id" "deploy_directive_unverifiable" "지시서 조회 실패/빈 값 — 배포 금지 제약을 확인할 수 없어 빌드·배포를 중단 (push 는 완료됨, 재승인 필요)"
        _release_deploy_lock "$project" "$job_id"
        promote_next_queued "$project"
        return 1
    fi
    if instruction_forbids_deploy "$job_instruction" || [[ "${delegate_push_only:-false}" == true ]]; then
        log "  DEPLOY_SKIPPED_BY_DIRECTIVE job=$job_id — 지시서가 배포를 금지함, push 까지만 수행"
        local finish_sql="UPDATE pipeline_jobs SET status='done', phase='push_only_by_directive',
                   review_feedback=COALESCE(review_feedback,'') || E'\n[게이트] 지시서의 배포 금지 제약에 따라 push 까지만 수행하고 빌드·배포를 건너뜀',
                   deployed_at=NULL, completed_at=NOW(), updated_at=NOW() WHERE job_id='${job_id}'"
        if [[ "${delegate_push_only:-false}" == true ]]; then
            local dependents
            # 완료 UPDATE 와 같은 스냅샷에서 아직 queued 인 후속 작업만 읽는다.
            if ! dependents=$(db_exec "$finish_sql AND status='deploying' AND commit_hash='${current_sha}'
                    RETURNING COALESCE((SELECT string_agg(d.job_id, ',' ORDER BY d.job_id)
                        FROM pipeline_jobs d WHERE d.status='queued' AND d.depends_on=pipeline_jobs.job_id), '-');" -v ON_ERROR_STOP=1) ||
                [[ -z "$dependents" ]]; then
                log "  DELEGATE_PUSH_ONLY_FINISH_FAILED job=$job_id sha=$current_sha"
                _release_deploy_lock "$project" "$job_id"
                return 1
            fi
            log "  DELEGATE_PUSH_ONLY_UNBLOCKS job=$job_id dependents=$dependents"
        else
            db_update "$finish_sql;"
        fi
        record_runner_event "$job_id" "job_terminal" "done" "push_only_by_directive" "" "" "" "" "{\"reason\":\"deploy_forbidden_by_instruction\"}"
        runner_handover_record "$job_id" "done"
        post_to_chat "$session_id" "✅ [Pipeline Runner] 지시서 제약에 따라 push 까지만 수행했습니다 (빌드·배포 건너뜀): $job_id — 릴리스가 필요하면 별도 승인 후 진행하십시오."
        _release_deploy_lock "$project" "$job_id"
        _notify_ai "$job_id"
        promote_next_queued "$project"
        return 0
    fi
    _deploy_directive_state="allowed:${job_id}"

    if acct_repo_is_aads_server "$project" "$main_workdir"; then
        acct_release_via_aads "$job_id" "$session_id" "$project" "$current_sha" && return 0
        return 1
    fi

    # ═══ 무중단 배포 v3.0 — build→swap→healthcheck→rollback ═══
    # 원칙: 빌드 중 기존 서비스 유지, 빌드 성공 후에만 교체, 실패 시 롤백
    local _build_fail=""
    local _aads_live_gate="" _aads_live_blocked=""
    # 빌드 직전 불변식: 위 게이트가 이 잡에 대해 "허용" 으로 끝났을 때만 빌드한다.
    # 게이트를 건너뛰는 경로가 생겨도(리팩터·분기 추가) 여기서 fail-closed 로 막힌다.
    if [[ "$_deploy_directive_state" != "allowed:${job_id}" ]]; then
        _fail_job "$job_id" "$session_id" "deploy_directive_gate_bypassed" "배포 금지 게이트 통과 기록 없이 빌드 단계에 도달 — 빌드·배포 중단"
        _release_deploy_lock "$project" "$job_id"
        promote_next_queued "$project"
        return 1
    fi

    # ── GO100 배포 범위 판정 (AADS-RUNNER-GO100-DEPLOY-SCOPE-GUARD-20261028) ──
    # push 한 current_sha 와 _pre_sha 로만 계산한다(런타임 checkout HEAD 금지). 문서 전용이면 재기동·빌드·프론트 배포를 모두 생략한다.
    local _deploy_deferred="" _deploy_files="" _deploy_files_ok="false"
    if [[ "$project" == "GO100" ]]; then
        if _deploy_files=$(deploy_changed_files "$worktree_dir" "$_pre_sha" "$current_sha"); then
            _deploy_files_ok="true"
        fi
        if [[ "$_deploy_files_ok" == "true" ]] && deploy_files_docs_only <<< "$_deploy_files"; then
            log "  DEPLOY_SKIP docs_only job=$job_id sha=${current_sha} files=$(printf '%s\n' "$_deploy_files" | wc -l) — 빌드·재기동·프론트 배포 생략"
            db_update "UPDATE pipeline_jobs SET status='done', phase='deploy_skip_docs_only',
                       review_feedback=COALESCE(review_feedback,'') || E'\n[게이트] DEPLOY_SKIP docs_only — 변경 파일이 전부 docs/**, *.md, .gitignore 라 빌드·재기동·프론트 배포를 건너뜀',
                       deployed_at=NULL, completed_at=NOW(), updated_at=NOW() WHERE job_id='${job_id}';"
            record_runner_event "$job_id" "job_terminal" "done" "deploy_skip_docs_only" "" "" "" "" "{\"reason\":\"docs_only\",\"sha\":\"${current_sha}\"}"
            runner_handover_record "$job_id" "done"
            post_to_chat "$session_id" "✅ [Pipeline Runner] 문서 전용 커밋이라 빌드·재기동 없이 push 까지만 수행했습니다 (DEPLOY_SKIP docs_only): $job_id"
            _release_deploy_lock "$project" "$job_id"
            _notify_ai "$job_id"
            promote_next_queued "$project"
            return 0
        fi
    fi

    # ── 운영 폴더 동기화 (2026-11-04, 오류 사전 runner.go100_deploy_not_applied_to_live) ──
    # 비-AADS 프로젝트의 서비스는 main workdir 을 직접 실행한다. 지금까지 push 뒤 운영 폴더를
    # 승인 SHA 로 옮기는 단계가 없어, 재기동이 옛 코드를 다시 띄우고도 done 이 됐다
    # (GO100 최근 14일 backend 변경 150건 운영 미반영, NTV2 13커밋 미반영 — 2026-11-04 실측).
    if [[ "$project" != "AADS" ]]; then
        local _live_files="$_deploy_files" _live_rc=0
        if [[ -z "$_live_files" ]]; then
            _live_files=$(deploy_changed_files "$worktree_dir" "$_pre_sha" "$current_sha" 2>/dev/null) || _live_files=""
        fi
        runner_sync_live_workdir "$project" "$main_workdir" "$current_sha" "$_live_files" || _live_rc=$?
        if (( _live_rc == 0 )); then
            log "  LIVE_WORKDIR_SYNCED project=$project sha=${current_sha:0:12} workdir=$main_workdir"
        elif (( _live_rc == 2 )); then
            log "  LIVE_WORKDIR_NOT_SYNCED project=$project sha=${current_sha:0:12} reason=${RUNNER_LIVE_SYNC_REASON}"
            db_update "UPDATE pipeline_jobs SET review_feedback=COALESCE(review_feedback,'') || E'\\n[경고] 운영 폴더 미동기화(${RUNNER_LIVE_SYNC_REASON}) — 재기동해도 이번 변경이 운영에 반영되지 않을 수 있음', updated_at=NOW() WHERE job_id='${job_id}';"
            post_to_chat "$session_id" "⚠️ [Pipeline Runner] 운영 미반영 경고: ${project} 운영 폴더(${main_workdir})를 승인 SHA(${current_sha:0:9})로 옮기지 않았습니다(${RUNNER_LIVE_SYNC_REASON}). push 는 완료됐지만 재기동으로는 이번 변경이 운영에 들어가지 않습니다: $job_id"
        else
            log "  LIVE_WORKDIR_SYNC_FAILED project=$project sha=${current_sha:0:12} reason=${RUNNER_LIVE_SYNC_REASON} — 재기동하지 않음"
            _fail_job "$job_id" "$session_id" "deploy_live_sync_failed" "운영 폴더(${main_workdir})를 승인 SHA 로 옮기지 못해 재기동하지 않음: ${RUNNER_LIVE_SYNC_REASON} (push 는 완료)"
            _release_deploy_lock "$project" "$job_id"
            promote_next_queued "$project"
            return 1
        fi
    fi

    case "$project" in
        AADS)
            # API 릴리스는 승인된 격리 worktree의 immutable blue/green 경로만
            # 사용한다. 공유 main worktree와 hot-reload는 릴리스 SHA/이미지 증거를
            # 분리시키므로 금지한다.
            if [[ "$target_repo" == "aads-dashboard" ]]; then
                log "  SKIP aads-server deploy — dashboard-targeted AADS job"
            else
                local _release_relevant="false"
                if [[ "$_py_changed" == "true" ]]; then
                    _release_relevant="true"
                elif git -C "$worktree_dir" diff-tree --no-commit-id --name-only -r "$current_sha" 2>/dev/null \
                    | grep -qE '^(app/|scripts/|migrations/|deploy\.sh|Dockerfile|docker-compose|requirements|pyproject\.toml)'; then
                    _release_relevant="true"
                fi

                if [[ "$_release_relevant" == "true" ]]; then
                    _aads_live_gate="required"
                    local _aads_deploy_log="/tmp/pipeline-deploy-aads-${job_id}.log"
                    local _aads_deploy_since _aads_follow_out="" _aads_follow_reason=""
                    # deploy_runs.created_at 과 비교한다 — 시계 오차를 감안해 5초 앞당긴다.
                    _aads_deploy_since=$(( $(date +%s) - 5 ))
                    local _aads_pre_state="" _aads_pre_sha=""
                    _aads_pre_state=$(aads_active_slot_state 2>/dev/null) || _aads_pre_state=""
                    _aads_pre_sha="${_aads_pre_state#* }"
                    log "  BLUEGREEN aads-server — approved isolated worktree=$worktree_dir"
                    if AADS_DEPLOY_FOREGROUND=1 \
                       AADS_RUNNER_JOB_ID="$job_id" \
                       AADS_DEPLOY_SOURCE_DIR="$worktree_dir" \
                       AADS_DEPLOY_STATE_DIR="$main_workdir" \
                       bash "$worktree_dir/deploy.sh" bluegreen >"$_aads_deploy_log" 2>&1; then
                        tail -20 "$_aads_deploy_log" 2>/dev/null || true
                        log "  BLUEGREEN aads-server 완료 — deploy.sh certification gates passed"
                    elif _aads_follow_out=$(follow_autoheal_successor "$job_id" "$current_sha" \
                            "$_aads_deploy_since" "$worktree_dir" "$main_workdir" "$project"); then
                        # deploy.sh 는 rc=1 이지만 같은 릴리스를 successor 가 끝까지 배포했다.
                        _aads_follow_out=$(tail -1 <<< "$_aads_follow_out")
                        log "  BLUEGREEN aads-server 완료 — autoheal successor 인계 성공: ${_aads_follow_out}"
                        db_update "UPDATE pipeline_jobs SET review_feedback=COALESCE(review_feedback,'') || E'\n[배포인계] deploy.sh rc≠0 이었으나 autoheal successor 가 같은 릴리스를 배포함 — ' || $(sql_escape "$_aads_follow_out") WHERE job_id='${job_id}';"
                        record_runner_event "$job_id" "deploy_autoheal_successor_succeeded" "deploying" "deploying" "" "" "" "" "{\"sha\":\"${current_sha}\"}"
                    else
                        _aads_follow_out=$(tail -1 <<< "$_aads_follow_out")
                        log "  AUTOHEAL_FOLLOW 결과: ${_aads_follow_out:-none}"
                        case "$_aads_follow_out" in
                            *deploy_lock_lost*|*deploy_lock_unreadable*)
                                _aads_follow_reason="deploy_lock_lost"
                                [[ "$_aads_follow_out" == *deploy_lock_unreadable* ]] && _aads_follow_reason="deploy_lock_unreadable"
                                record_runner_event "$job_id" "deploy_autoheal_follow_abandoned" "deploying" "deploying" "" "" "" "" "{\"sha\":\"${current_sha}\",\"reason\":\"${_aads_follow_reason}\"}" ;;
                        esac
                        local _aads_deploy_tail
                        _aads_deploy_tail=$(tail -20 "$_aads_deploy_log" 2>/dev/null | head -c 1500)
                        local _aads_now_state="" _aads_now_slot="" _aads_now_sha="" _aads_cutover="false"
                        _aads_now_state=$(aads_active_slot_state 2>/dev/null) || _aads_now_state=""
                        if [[ -n "$_aads_now_state" ]]; then
                            _aads_now_slot="${_aads_now_state%% *}"
                            _aads_now_sha="${_aads_now_state#* }"
                        fi
                        grep -q 'nginx upstream 전환 완료' "$_aads_deploy_log" 2>/dev/null && _aads_cutover="true"
                        local _aads_fail_msg
                        _aads_fail_msg=$(aads_deploy_failure_message "$current_sha" "$_aads_now_slot" "$_aads_now_sha" \
                            "$_aads_pre_sha" "$_aads_cutover" "${_aads_deploy_tail:0:500}")
                        log "  ERROR: isolated bluegreen 실패 — 운영 중=${_aads_now_slot:-?}(${_aads_now_sha:-?}) cutover=${_aads_cutover}: ${_aads_deploy_tail//$'\n'/ }"
                        post_to_chat "$session_id" "$_aads_fail_msg"
                        _build_fail="${_build_fail:+${_build_fail};}aads-server:bluegreen_failed"
                        db_update "UPDATE pipeline_jobs SET review_feedback=COALESCE(review_feedback,'') || E'\n[배포실패:aads-server-bluegreen] ' || $(sql_escape "[운영중=${_aads_now_slot:-?}(${_aads_now_sha:-?}) cutover=${_aads_cutover}] [${_aads_follow_out:-autoheal_follow: none}] ${_aads_deploy_tail}") WHERE job_id='${job_id}';"
                    fi
                    rm -f "$_aads_deploy_log" 2>/dev/null || true
                else
                    log "  SKIP-DEPLOY: 런타임 무관 변경 — aads-server 릴리스 불필요 (docs/tests only)"
                fi
            fi
            # HEARTBEAT: aads-server 배포 완료 후 갱신 (dashboard 빌드 전)
            db_update "UPDATE pipeline_jobs SET updated_at=NOW() WHERE job_id='${job_id}' AND status='deploying';"

            # 2) aads-dashboard: Docker 이미지 빌드 서비스 → build→swap
            if [[ "$target_repo" == "aads-dashboard" ]]; then
                DASHBOARD_CHANGED=true
            elif [ -n "$(git -C /root/aads/aads-dashboard status --porcelain 2>/dev/null)" ]; then
                # 대시보드 공유 워킹트리가 더럽다. **이 잡이 만든 것인지** 부터 가른다.
                #
                # 2026-09-16: runner-168bac82(AADS-AAG-DEBT-002) 는 대시보드 파일을
                # 하나도 건드리지 않았는데, 다른 세션이 남긴 UsageBar.tsx 미커밋 1건
                # 때문에 build_fail 이 됐다. 백엔드 push 는 이미 성공한 뒤였다.
                # 남이 남긴 dirty 로 남의 잡을 죽이면, 그 파일이 커밋될 때까지
                # **모든 AADS 백엔드 배포가 인질이 된다.**
                #
                # 판정: 이 잡이 시작한 뒤에 바뀐 dirty 파일이 하나라도 있으면 이 잡을
                # 의심하고 막는다(원래 의도 — 공유 워크트리에 직접 쓴 잡을 잡는다).
                # 시작 전부터 더러웠으면 빌드만 건너뛰고 실패로 보지 않는다.
                # 시작 시각을 못 읽으면 예전처럼 막는다 — 모르면 안전한 쪽.
                local _dash_dirty _dash_started _dash_recent=0 _dash_f _dash_m
                _dash_dirty=$(git -C /root/aads/aads-dashboard status --porcelain 2>/dev/null \
                    | sed 's/^...//' | head -20 | tr '\n' ',' | sed 's/,$//')
                _dash_started=$(db_exec "SELECT COALESCE(EXTRACT(EPOCH FROM started_at)::bigint,0) FROM pipeline_jobs WHERE job_id='${job_id}';" 2>/dev/null | tr -cd '0-9')
                if [[ "${_dash_started:-0}" -gt 0 ]]; then
                    while IFS= read -r _dash_f; do
                        [[ -n "$_dash_f" ]] || continue
                        [[ -e "/root/aads/aads-dashboard/${_dash_f}" ]] || continue
                        _dash_m=$(stat -c %Y "/root/aads/aads-dashboard/${_dash_f}" 2>/dev/null || echo 0)
                        [[ "${_dash_m:-0}" -ge "$_dash_started" ]] && _dash_recent=$((_dash_recent + 1))
                    done < <(git -C /root/aads/aads-dashboard status --porcelain 2>/dev/null | sed 's/^...//')
                fi
                if [[ "${_dash_started:-0}" -le 0 || "${_dash_recent:-0}" -gt 0 ]]; then
                    log "  BLOCK aads-dashboard shared worktree changes — 이 잡 이후 변경 ${_dash_recent}건: ${_dash_dirty}"
                    _build_fail="${_build_fail:+${_build_fail};}aads-dashboard:isolated_worktree_required"
                else
                    log "  WARN aads-dashboard dirty — 이 잡과 무관(시작 전부터 미커밋), 빌드 생략하고 실패로 보지 않음: ${_dash_dirty}"
                fi
                DASHBOARD_CHANGED=false
            else
                DASHBOARD_CHANGED=false
            fi

            if [ "$DASHBOARD_CHANGED" = true ]; then
                log "  BLUEGREEN aads-dashboard — release launcher 호출 (헬스체크+롤백, fallback: aads-dashboard/deploy.sh)"
                local _dash_deploy_log="/tmp/pipeline-deploy-dashboard-${job_id}.log"
                local _dash_deploy_rc=0
                dashboard_deploy_release "$current_sha" >"$_dash_deploy_log" 2>&1 || _dash_deploy_rc=$?
                if [[ "$_dash_deploy_rc" -eq 0 ]]; then
                    tail -10 "$_dash_deploy_log" 2>/dev/null || true
                    log "  DASHBOARD DEPLOY: 완료 (무중단, 헬스체크+롤백 포함)"
                elif [[ "$_dash_deploy_rc" -eq 75 ]]; then
                    tail -10 "$_dash_deploy_log" 2>/dev/null || true
                    _deploy_deferred="${_deploy_deferred:+${_deploy_deferred};}aads-dashboard:launcher_locked"
                else
                    local _dash_tail
                    _dash_tail=$(tail -20 "$_dash_deploy_log" 2>/dev/null | head -c 1500)
                    log "  ERROR: dashboard blue-green deploy 실패 — 직접 docker fallback 차단: ${_dash_tail//$'\n'/ }"
                    post_to_chat "$session_id" "🔴 [Runner] AADS dashboard blue-green 배포 실패: ${_dash_tail:0:500}"
                    local _dash_reason="deploy_failed"
                    [[ "$_dash_deploy_rc" -eq 2 ]] && _dash_reason="release sha not pushed"
                    _build_fail="${_build_fail:+${_build_fail};}aads-dashboard:${_dash_reason}"
                    db_update "UPDATE pipeline_jobs SET review_feedback=COALESCE(review_feedback,'') || E'\n[배포실패:aads-dashboard] ' || $(sql_escape "${_dash_tail}") WHERE job_id='${job_id}';"
                fi
                rm -f "$_dash_deploy_log" 2>/dev/null || true

                if [[ "$_dash_deploy_rc" -eq 0 ]]; then
                    # ── QA 자동 실행: 대시보드 배포 후 프론트엔드 검증 ──
                    log "  QA: 30초 대기 후 Visual QA 실행..."
                    sleep 30
                    local _qa_response=""
                    _qa_response=$(curl -s -m 60 -X POST \
                        -H "Content-Type: application/json" \
                        -d '{"pages": ["/", "/chat", "/ops"]}' \
                        "${AADS_API_URL}/api/v1/visual-qa/full-qa" 2>/dev/null) || true

                    if [ -z "$_qa_response" ]; then
                        log "  QA: WARN — QA API 호출 실패 (응답 없음), 배포는 계속 진행"
                        post_to_chat "$session_id" "⚠️ [Runner] QA API 호출 실패 — 배포는 정상 완료, QA 수동 확인 필요"
                    else
                        local _qa_verdict=""
                        _qa_verdict=$(echo "$_qa_response" | jq -r '.verdict // empty' 2>/dev/null) || true

                        if echo "$_qa_verdict" | grep -qi "FAIL"; then
                            local _qa_summary=""
                            _qa_summary=$(echo "$_qa_response" | jq -r '.summary // "상세 정보 없음"' 2>/dev/null) || true
                            log "  QA: FAIL — $_qa_verdict: $_qa_summary"
                            post_to_chat "$session_id" "🔴 [Runner] 프론트엔드 QA FAIL [$_qa_verdict]: $_qa_summary (롤백 없음, 수동 확인 필요)"

                            # 텔레그램 긴급 알림
                            if [ -n "${TELEGRAM_BOT_TOKEN:-}" ] && [ -n "${TELEGRAM_CHAT_ID:-}" ]; then
                                curl -s -m 10 -X POST \
                                    "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
                                    -d "chat_id=${TELEGRAM_CHAT_ID}" \
                                    -d "text=🔴 [AADS Runner] 프론트엔드 QA FAIL [$_qa_verdict]: ${_qa_summary}" \
                                    -d "parse_mode=HTML" 2>/dev/null || true
                            fi
                        elif echo "$_qa_verdict" | grep -qi "PASS"; then
                            log "  QA: PASS ✅ [$_qa_verdict]"
                            post_to_chat "$session_id" "✅ [Runner] 프론트엔드 QA PASS [$_qa_verdict] — 대시보드 배포 검증 완료"
                        elif echo "$_qa_verdict" | grep -qi "CEO\|CONDITIONAL"; then
                            local _qa_summary=""
                            _qa_summary=$(echo "$_qa_response" | jq -r '.summary // "상세 정보 없음"' 2>/dev/null) || true
                            log "  QA: CONDITIONAL — $_qa_verdict: $_qa_summary"
                            post_to_chat "$session_id" "⚠️ [Runner] 프론트엔드 QA 조건부 [$_qa_verdict]: $_qa_summary — CEO 확인 필요"
                        else
                            log "  QA: WARN — verdict 파싱 불가 ($_qa_verdict), 배포는 계속 진행"
                            post_to_chat "$session_id" "⚠️ [Runner] QA 결과 불명확 [$_qa_verdict] — 배포는 정상 완료, 수동 확인 필요"
                        fi
                    fi
                fi
            else
                log "  SKIP aads-dashboard rebuild (no dashboard-targeted changes)"
            fi
            ;;
        KIS)
            # KIS: systemd 서비스 → graceful restart (~2초)
            # kis-v41-api (port 8003), kis-webapp-api (port 8001)
            # HEARTBEAT: 서비스 재시작 직전 갱신
            db_update "UPDATE pipeline_jobs SET updated_at=NOW() WHERE job_id='${job_id}' AND status='deploying';"
            systemctl restart kis-v41-api 2>/dev/null || true
            log "  RESTART kis-v41-api"
            # webapp은 별도 workdir이므로 변경 감지
            if [ -n "$(git -C /root/webapp status --porcelain 2>/dev/null)" ]; then
                log "  BLOCK webapp shared worktree changes — 별도 isolated runner job 필요"
                _build_fail="${_build_fail:+${_build_fail};}webapp:isolated_worktree_required"
            fi
            ;;
        GO100)
            # GO100 API: systemd → restart (~2초)
            # HEARTBEAT: 서비스 재시작 직전 갱신
            db_update "UPDATE pipeline_jobs SET updated_at=NOW() WHERE job_id='${job_id}' AND status='deploying';"
            # API 재기동은 backend/ 변경이 있을 때만, 그리고 재기동 금지 구간(KST 08:50~09:10, 15:15~15:30)이 아닐 때만 한다.
            # 변경 목록을 못 구하면(_deploy_files_ok=false) backend 변경으로 간주하되 금지 구간 규칙은 그대로 적용한다.
            # (AADS-RUNNER-GO100-DEPLOY-SCOPE-GUARD-20261028 — 오류 사전 runner.go100_api_unconditional_restart)
            local _go100_be_changed="true" _go100_freeze=""
            if [[ "$_deploy_files_ok" == "true" ]] && ! grep -q '^backend/' <<< "$_deploy_files"; then
                _go100_be_changed="false"
            fi
            if [[ "$_go100_be_changed" != "true" ]]; then
                log "  SKIP go100 api restart (no backend/ changes ${_pre_sha:0:9}..${current_sha:0:9})"
            elif go100_deploy_is_remote; then
                go100_queue_backend_release "$current_sha" "$worktree_dir" "$_go100_release_units" "$_go100_release_scope"
                _deploy_deferred="${_deploy_deferred:+${_deploy_deferred};}${GO100_RELEASE_QUEUE_LABEL}"
            elif _go100_freeze=$(go100_restart_freeze_window); then
                log "  DEPLOY_DEFER go100 api restart — 재기동 금지 구간 ${_go100_freeze} KST (강제 재기동 안 함, sha=${current_sha})"
                post_to_chat "$session_id" "⏸ [Pipeline Runner] GO100 API 재기동 보류 — 재기동 금지 구간(${_go100_freeze} KST). push 는 완료됐고 재기동은 구간 종료 후 별도로 필요합니다: $job_id"
                _deploy_deferred="${_deploy_deferred:+${_deploy_deferred};}go100-api:restart_window_${_go100_freeze}"
            else
                GO100_DEPLOY_CALL_TIMEOUT=180 go100_deploy_call systemctl restart go100 2>/dev/null || true
                log "  RESTART go100 api${GO100_DEPLOY_SSH_HOST:+ (host=${GO100_DEPLOY_SSH_HOST})}"
            fi
            # GO100 Frontend: npm build → restart (빌드 중 기존 서비스 유지)
            local _fe_dir="/root/kis-autotrade-v4/frontend"
            # 존재 검사는 rc=1(없음)과 통신 실패(원격 모드의 124/137/255)를 구분한다. 로컬 모드는 comm_failed 가 항상 거짓이라 기존과 같다.
            local _fe_dir_rc=0
            GO100_DEPLOY_CALL_TIMEOUT=60 go100_deploy_call test -d "$_fe_dir" || _fe_dir_rc=$?
            if go100_deploy_comm_failed "$_fe_dir_rc"; then
                log "  ERROR: go100-frontend 디렉터리 확인 실패 — 통신 실패는 '없음'이 아니다 (rc=${_fe_dir_rc} host=${GO100_DEPLOY_SSH_HOST})"
                post_to_chat "$session_id" "🔴 [Runner] GO100 프론트엔드 배포 단계 확인 실패 ($(go100_deploy_comm_label "$_fe_dir_rc"), host=${GO100_DEPLOY_SSH_HOST}) — 배포 여부 불명이라 성공으로 처리하지 않습니다"
                _build_fail="${_build_fail:+${_build_fail};}go100-frontend:$(go100_deploy_comm_label "$_fe_dir_rc")"
            elif [ "$_fe_dir_rc" -eq 0 ]; then
                # 변경 감지는 방금 push 한 current_sha 기준으로만 한다. 런타임 repo HEAD 는 origin/main 과
                # 갈라진 로컬 커밋을 품고 있어 (예: 314 behind / 21 ahead) 백엔드 전용 커밋에서도
                # frontend/ 변경으로 오판 → 장중 프론트 게이트 차단(go100-frontend:deploy_gate_blocked).
                # current_sha 객체는 worktree_dir 에 반드시 있으므로 런타임 repo 가 아니라 거기서 계산한다
                # (AADS-RUNNER-GO100-FE-CHANGED-DIFF-TARGET-20261023).
                local _fe_changed=""
                if [[ -n "$_pre_sha" ]]; then
                    _fe_changed=$(git -C "$worktree_dir" diff "$_pre_sha" "$current_sha" --name-only -- frontend/ 2>/dev/null) || true
                else
                    _fe_changed=$(git -C "$worktree_dir" diff "${current_sha}^" "$current_sha" --name-only -- frontend/ 2>/dev/null) || true
                fi
                if [ -n "$_fe_changed" ]; then
                    # 정본 무중단 경로: 비활성 슬롯 staging 빌드 → 산출물 검증 → health → nginx 전환.
                    # go100-frontend.service 는 masked 라 systemctl restart 는 no-op 이었고,
                    # frontend/.next 는 존재하지 않아 BUILD_ID 비교도 발화할 수 없었다 (2026-09-30).
                    local _fe_bg_script="${GO100_REPO_DIR}/scripts/deploy_frontend_blue_green.sh"
                    local _fe_bg_probe_rc=0
                    GO100_DEPLOY_CALL_TIMEOUT=60 go100_deploy_call test -f "$_fe_bg_script" || _fe_bg_probe_rc=$?
                    if go100_deploy_comm_failed "$_fe_bg_probe_rc"; then
                        log "  ERROR: go100-frontend blue-green 스크립트 확인 실패 — 통신 실패 (rc=${_fe_bg_probe_rc} host=${GO100_DEPLOY_SSH_HOST})"
                        post_to_chat "$session_id" "🔴 [Runner] GO100 프론트엔드 blue-green 스크립트 확인 실패 ($(go100_deploy_comm_label "$_fe_bg_probe_rc")) — 배포 안 됨"
                        _build_fail="${_build_fail:+${_build_fail};}go100-frontend:$(go100_deploy_comm_label "$_fe_bg_probe_rc")"
                    elif [ "$_fe_bg_probe_rc" -ne 0 ]; then
                        # npx 직접 빌드로 폴백하지 않는다 — 활성 슬롯에 닿지 않는 경로다.
                        log "  ERROR: go100-frontend blue-green 스크립트 없음: $_fe_bg_script"
                        post_to_chat "$session_id" "🔴 [Runner] GO100 프론트엔드 blue-green 스크립트 없음 — 배포 안 됨"
                        _build_fail="${_build_fail:+${_build_fail};}go100-frontend:bluegreen_script_missing"
                    else
                        # 공유 런타임 워크트리(상시 dirty, HEAD 가 origin/main 과 다를 수 있음)가 아니라
                        # 방금 push 한 SHA(current_sha)의 clean 워크트리에서 돌린다 (AADS-RUNNER-GO100-FE-CLEAN-WORKTREE).
                        # 생성 실패 시 런타임 워크트리로 폴백하지 않는다.
                        local _fe_release_dir="" _fe_release_errf=""
                        _fe_release_errf=$(mktemp "/tmp/go100-release-wt-${job_id}.XXXXXX")
                        GO100_DEPLOY_CALL_TIMEOUT=300 go100_deploy_call go100_prune_release_worktrees "$GO100_REPO_DIR" "$(( GO100_RELEASE_WORKTREE_KEEP > 0 ? GO100_RELEASE_WORKTREE_KEEP - 1 : 0 ))" || true
                        if ! _fe_release_dir=$(go100_deploy_call go100_create_frontend_release_worktree "$GO100_REPO_DIR" "$current_sha" 2>"$_fe_release_errf") \
                            || [ -z "$_fe_release_dir" ]; then
                            tail -20 "$_fe_release_errf" | tee -a "$LOG_DIR/runner.log" || true
                            log "  ERROR: go100-frontend release worktree 생성 실패 (sha=${current_sha}) — 런타임 워크트리 폴백 안 함"
                            post_to_chat "$session_id" "🔴 [Runner] GO100 프론트엔드 clean 릴리스 워크트리 생성 실패 (sha=${current_sha:0:9}) — 배포 안 됨: $(tail -1 "$_fe_release_errf" 2>/dev/null | head -c 300)"
                            _build_fail="${_build_fail:+${_build_fail};}go100-frontend:release_worktree_failed"
                        else
                            sed 's/^/  /' "$_fe_release_errf" | tee -a "$LOG_DIR/runner.log" || true
                            _fe_bg_script="${_fe_release_dir}/scripts/deploy_frontend_blue_green.sh"
                            # HEARTBEAT: GO100 프론트엔드 BG 배포 시작 직전 갱신
                            db_update "UPDATE pipeline_jobs SET updated_at=NOW() WHERE job_id='${job_id}' AND status='deploying';"
                            log "  ZERO-DOWNTIME go100-frontend blue-green start (changed: $(echo "$_fe_changed" | wc -l) files, sha=${current_sha}, release=${_fe_release_dir})"
                            local _fe_bg_rc=0 _fe_bg_outf="" _fe_bg_label=""
                            # 전체 출력을 파일에 받아 분류하고, runner.log 에는 마지막 30줄만 남긴다.
                            # (tail -30 을 분류보다 앞에 두면 초반의 Deploy Gate 차단 메시지가 잘려 나간다.)
                            # 파일로 리다이렉트하므로 rc 는 BG 스크립트의 것이 그대로 남는다.
                            # .next-build-cache 시드·회수와 슬롯 교체는 GO100_RUNTIME_WORKDIR(런타임) 기준으로 그대로 돈다.
                            _fe_bg_outf=$(mktemp "/tmp/go100-fe-bg-${job_id}.XXXXXX")
                            if go100_deploy_call env GO100_RELEASE_WORKDIR="$_fe_release_dir" GO100_RUNTIME_WORKDIR="$GO100_REPO_DIR" \
                                bash "$_fe_bg_script" --apply >"$_fe_bg_outf" 2>&1; then
                                _fe_bg_rc=0
                            else
                                _fe_bg_rc=$?
                            fi
                            tail -30 "$_fe_bg_outf" | tee -a "$LOG_DIR/runner.log" || true
                            _fe_bg_label=$(go100_fe_bg_classify "$_fe_bg_rc" "$_fe_bg_outf") || _fe_bg_label=""
                            if go100_deploy_comm_failed "$_fe_bg_rc"; then
                                _fe_bg_label="go100-frontend:$(go100_deploy_comm_label "$_fe_bg_rc")"
                            fi
                            rm -f "$_fe_bg_outf"
                            # HEARTBEAT: GO100 프론트엔드 BG 배포 종료 직후 갱신
                            db_update "UPDATE pipeline_jobs SET updated_at=NOW() WHERE job_id='${job_id}' AND status='deploying';"
                            if [[ "$_fe_bg_label" == *:deploy_deferred_intraday ]]; then
                                # 장중 게이트 차단은 빌드 실패가 아니다 — error 로 끝내지 않고 보류로 분류한다.
                                log "  DEPLOY_DEFER go100-frontend 장중 게이트 차단 (rc=$_fe_bg_rc label=${_fe_bg_label})"
                                post_to_chat "$session_id" "⏸ [Runner] $(go100_fe_failure_chat_text "$_fe_bg_label" "$_fe_bg_rc")"
                                _deploy_deferred="${_deploy_deferred:+${_deploy_deferred};}${_fe_bg_label}"
                            elif [ -n "$_fe_bg_label" ]; then
                                log "  ERROR: go100-frontend blue-green 배포 실패 (rc=$_fe_bg_rc label=${_fe_bg_label})"
                                post_to_chat "$session_id" "🔴 [Runner] $(go100_fe_failure_chat_text "$_fe_bg_label" "$_fe_bg_rc")"
                                _build_fail="${_build_fail:+${_build_fail};}${_fe_bg_label}"
                            fi
                        fi
                        rm -f "$_fe_release_errf"
                        # 성공·실패와 무관하게 최근 N 개만 남긴다(큐 워커가 쓰는 워크트리는 in_use 로 보존).
                        GO100_DEPLOY_CALL_TIMEOUT=300 go100_deploy_call go100_prune_release_worktrees "$GO100_REPO_DIR" "$GO100_RELEASE_WORKTREE_KEEP" || true
                    fi

                    # 번들 신선도 게이트: URL 200 이 아니라 활성 슬롯 BUILD_ID 가 병합 커밋보다 새것인지 본다.
                    if [[ "$_build_fail" != *"go100-frontend:"* ]] && [[ "$_deploy_deferred" != *"go100-frontend:"* ]]; then
                        local _fresh_out="" _fresh_status="" _fresh_color="" _fresh_bid="" _fresh_built="" _fresh_commit="" _fresh_rc=0
                        _fresh_out=$(GO100_DEPLOY_CALL_TIMEOUT=60 go100_deploy_call verify_go100_bundle_fresh "$GO100_REPO_DIR" "$GO100_NGINX_CONF") || { _fresh_rc=$?; _fresh_out=""; }
                        IFS='|' read -r _fresh_status _fresh_color _fresh_bid _fresh_built _fresh_commit <<< "$_fresh_out" || true
                        go100_deploy_comm_failed "$_fresh_rc" && _fresh_status="comm_failed"
                        local _fresh_built_kst="-" _fresh_commit_kst="-"
                        [[ "$_fresh_built" =~ ^[0-9]+$ ]] && _fresh_built_kst=$(TZ=Asia/Seoul date -d "@$_fresh_built" '+%Y-%m-%d %H:%M:%S KST' 2>/dev/null || echo "$_fresh_built")
                        [[ "$_fresh_commit" =~ ^[0-9]+$ ]] && _fresh_commit_kst=$(TZ=Asia/Seoul date -d "@$_fresh_commit" '+%Y-%m-%d %H:%M:%S KST' 2>/dev/null || echo "$_fresh_commit")
                        case "$_fresh_status" in
                            comm_failed)
                                log "  ERROR: go100-frontend 신선도 확인 실패 — 통신 실패 (rc=${_fresh_rc} host=${GO100_DEPLOY_SSH_HOST})"
                                post_to_chat "$session_id" "🔴 [Runner] GO100 프론트엔드 번들 신선도 확인 실패 ($(go100_deploy_comm_label "$_fresh_rc")) — 서빙 번들 미확인"
                                _build_fail="${_build_fail:+${_build_fail};}go100-frontend:$(go100_deploy_comm_label "$_fresh_rc")"
                                ;;
                            fresh)
                                log "  go100-frontend bundle fresh (color=${_fresh_color} BUILD_ID=${_fresh_bid} built=${_fresh_built_kst})"
                                ;;
                            stale)
                                log "  ERROR: go100-frontend stale bundle (color=${_fresh_color} BUILD_ID=${_fresh_bid} built=${_fresh_built_kst} < commit=${_fresh_commit_kst})"
                                post_to_chat "$session_id" "🔴 [Runner] GO100 프론트엔드 구번들 서빙 중 — color=${_fresh_color} BUILD_ID=${_fresh_bid} built=${_fresh_built_kst} < commit=${_fresh_commit_kst}"
                                _build_fail="${_build_fail:+${_build_fail};}go100-frontend:stale_bundle"
                                ;;
                            build_id_missing)
                                log "  ERROR: go100-frontend BUILD_ID 없음 (color=${_fresh_color} dir=${_fe_dir}/.next.${_fresh_color})"
                                post_to_chat "$session_id" "🔴 [Runner] GO100 프론트엔드 활성 슬롯(${_fresh_color}) BUILD_ID 없음"
                                _build_fail="${_build_fail:+${_build_fail};}go100-frontend:build_id_missing"
                                ;;
                            commit_epoch_unknown)
                                log "  ERROR: go100-frontend 신선도 판정 불가 (color=${_fresh_color} built=${_fresh_built:-?} commit=${_fresh_commit:-?})"
                                post_to_chat "$session_id" "🔴 [Runner] GO100 프론트엔드 번들 신선도 판정 불가 (commit/BUILD_ID 시각 조회 실패)"
                                _build_fail="${_build_fail:+${_build_fail};}go100-frontend:freshness_unknown"
                                ;;
                            *)
                                log "  ERROR: go100-frontend 활성 슬롯 판정 불가 (${GO100_NGINX_CONF} upstream go100_frontend)"
                                post_to_chat "$session_id" "🔴 [Runner] GO100 프론트엔드 활성 슬롯 판정 불가 — 번들 신선도 미확인"
                                _build_fail="${_build_fail:+${_build_fail};}go100-frontend:active_slot_unknown"
                                ;;
                        esac
                    fi
                else
                    log "  SKIP go100-frontend (no frontend changes since $_pre_sha)"
                fi
            fi
            ;;
        SF)
            # ShortFlow: 볼륨마운트 서비스 → docker restart (~3초)
            local _sf_compose="/data/shortflow/docker-compose.yml"
            # HEARTBEAT: 서비스 재시작 직전 갱신
            db_update "UPDATE pipeline_jobs SET updated_at=NOW() WHERE job_id='${job_id}' AND status='deploying';"
            docker restart shortflow-worker 2>/dev/null || true
            docker restart shortflow-dashboard 2>/dev/null || true
            log "  RESTART shortflow-worker, shortflow-dashboard"
            # saas-dashboard: Docker 이미지 빌드 → build→swap
            # FIX (P0-A): 커밋 전 SHA 기준으로 변경 감지
            local _saas_changed=""
            if [[ -n "$_pre_sha" ]]; then
                _saas_changed=$(git -C /data/shortflow diff "$_pre_sha" HEAD --name-only -- saas-dashboard/ 2>/dev/null) || true
            else
                # FALLBACK: _pre_sha 비었을 때 HEAD~1..HEAD로 비교
                _saas_changed=$(git -C /data/shortflow diff HEAD~1 HEAD --name-only -- saas-dashboard/ 2>/dev/null) || true
            fi
            if [ -n "$_saas_changed" ]; then
                # HEARTBEAT: SF 프론트엔드 BG 배포 시작 직전 갱신
                db_update "UPDATE pipeline_jobs SET updated_at=NOW() WHERE job_id='${job_id}' AND status='deploying';"
                log "  ZERO-DOWNTIME shortflow-saas-dashboard"
                if docker compose -f "$_sf_compose" build saas-dashboard 2>&1 | tail -5; then
                    docker compose -f "$_sf_compose" up -d --no-build saas-dashboard 2>/dev/null || true
                    log "  saas-dashboard zero-downtime swap complete"
                else
                    log "  ERROR: saas-dashboard build failed — 배포 error 처리"
                    post_to_chat "$session_id" "🔴 [Runner] SF saas-dashboard 빌드 실패"
                    _build_fail="sf-saas:build_failed"
                fi
            fi
            ;;
        NTV2)
            # NTV2 Laravel: 볼륨마운트 → OPcache clear (다운타임 없음)
            local _ntv2_compose="/srv/newtalk-v2/docker-compose.yml"
            docker exec newtalk-v2-app php artisan optimize 2>/dev/null || true
            log "  OPTIMIZE newtalk-v2-app (OPcache clear)"
            # NTV2 Frontend: Docker 이미지 빌드 → build→swap
            # FIX (P0-A): 커밋 전 SHA 기준으로 변경 감지 (GO100/SF와 동일 패턴)
            local _ntv2_fe_changed=""
            # 런타임 repo HEAD 가 아니라 방금 push 한 current_sha 를 worktree_dir 에서 비교한다
            # (GO100 b29de785 와 같은 방식 — AADS-RUNNER-GO100-DEPLOY-SCOPE-GUARD-20261028).
            if [[ -n "$_pre_sha" ]]; then
                _ntv2_fe_changed=$(git -C "$worktree_dir" diff "$_pre_sha" "$current_sha" --name-only -- frontend/ 2>/dev/null) || true
            else
                _ntv2_fe_changed=$(git -C "$worktree_dir" diff "${current_sha}^" "$current_sha" --name-only -- frontend/ 2>/dev/null) || true
            fi
            if [ -n "$_ntv2_fe_changed" ]; then
                log "  ZERO-DOWNTIME newtalk-v2-frontend"
                if docker compose -f "$_ntv2_compose" build frontend 2>&1 | tail -5; then
                    docker compose -f "$_ntv2_compose" up -d --no-build frontend 2>/dev/null || true
                    log "  newtalk-v2-frontend zero-downtime swap complete"
                else
                    log "  ERROR: newtalk-v2-frontend build failed — 배포 error 처리"
                    post_to_chat "$session_id" "🔴 [Runner] NTV2 frontend 빌드 실패"
                    _build_fail="ntv2-frontend:build_failed"
                fi
            fi
            # Reverb: 볼륨마운트 → restart
            # HEARTBEAT: 서비스 재시작 직전 갱신
            db_update "UPDATE pipeline_jobs SET updated_at=NOW() WHERE job_id='${job_id}' AND status='deploying';"
            docker restart newtalk-v2-reverb 2>/dev/null || true
            log "  RESTART newtalk-v2-reverb"
            ;;
    esac

    # HEARTBEAT: 서비스 배포 완료, 헬스체크 시작 전 갱신
    db_update "UPDATE pipeline_jobs SET updated_at=NOW() WHERE job_id='${job_id}' AND status='deploying';"

    # HEARTBEAT: 서비스 배포 완료, 헬스체크 시작 전 갱신
    db_update "UPDATE pipeline_jobs SET updated_at=NOW() WHERE job_id='${job_id}' AND status='deploying';"

    # ═══ 헬스체크 (retry 루프 — 최대 60초, 5초 간격) ═══
    local health_ok="unknown"
    local health_url=""
    case "$project" in
        AADS)   health_url="${AADS_API_URL}/api/v1/health" ;;
        KIS)    health_url="http://localhost:8003/health" ;;
        GO100)  health_url="http://localhost:8002/health" ;;
        SF)     health_url="http://localhost:8000/health" ;;
        NTV2)   health_url="http://localhost:8080" ;;
    esac

    # ── 예산 기반 헬스체크 (AADS-RUNNER-HEALTH-BUDGET, 2026-09-16) ──────────
    # 기존은 sleep 10 × 3 = 최대 약 63초였다. 그런데 실측은 이렇다:
    #   11:06:34 systemctl restart go100
    #   11:06:37 gunicorn Listening at 127.0.0.1:8002   ← 소켓은 3초 만에 열린다
    #   11:07:53 uvicorn "Application startup complete"  ← 앱은 79초 걸린다
    # 헬스체크는 11:06:56 / 11:07:16 / 11:07:37 에 돌고 11:07:43 에 FAIL 로 단정했다.
    # **준비 완료 10초 전에 포기하고** 승인된 GO100 P0 청산 안전장치를 git revert 로
    # 되돌렸다(runner-1791da41). 소켓이 열리는 시점과 앱이 준비되는 시점은 다르다.
    # 예산을 넉넉히 두고 짧게 폴링하면 빠른 서비스는 오히려 더 빨리 통과한다
    # (첫 확인이 10초 뒤 → 5초 뒤).
    local health_budget_sec="${HEALTH_CHECK_BUDGET_SEC:-180}"
    local health_interval_sec="${HEALTH_CHECK_INTERVAL_SEC:-5}"
    # GO100 백엔드 health_url 은 localhost 다 — 배포 호스트가 따로 있으면 그 호스트에서 확인한다.
    local -a _health_via=()
    if [[ "$project" == "GO100" ]] && go100_deploy_is_remote; then
        _health_via=(go100_deploy_call)
    fi
    if [[ -n "$health_url" ]]; then
        health_ok="FAIL"
        local _waited=0
        while (( _waited < health_budget_sec )); do
            sleep "$health_interval_sec"
            _waited=$(( _waited + health_interval_sec ))
            if GO100_DEPLOY_CALL_TIMEOUT=30 ${_health_via[@]+"${_health_via[@]}"} curl -sf -m 10 -o /dev/null "$health_url"; then
                health_ok="OK"
                log "  HEALTH_OK job=$job_id after=${_waited}s url=$health_url"
                break
            fi
            if (( _waited % 30 == 0 )); then
                log "  헬스체크 대기 ${_waited}/${health_budget_sec}s job=$job_id url=$health_url"
            fi
        done
        [[ "$health_ok" == "OK" ]] || log "  HEALTH_FAIL job=$job_id budget=${health_budget_sec}s url=$health_url"
    fi

    # ═══ 프론트엔드 헬스체크 (GO100/SF/NTV2) ═══
    local frontend_health_ok="N/A"
    local frontend_health_url=""
    case "$project" in
        GO100)  frontend_health_url="https://go100.newtalk.kr/auth/login" ;;
        SF)     frontend_health_url="http://localhost:3000" ;;
        NTV2)   frontend_health_url="http://localhost:3000" ;;
    esac

    if [[ -n "$frontend_health_url" ]]; then
        frontend_health_ok="FAIL"
        for _fe_retry in 1 2 3; do
            sleep 5
            # 프론트 2xx/3xx 모두 OK (로그인 리다이렉트 대응)
            if curl -sf -o /dev/null -w "%{http_code}" -m 10 "$frontend_health_url" 2>/dev/null | grep -qE "^[23]"; then
                frontend_health_ok="OK"
                break
            fi
            local _fe_code=""
            _fe_code=$(curl -s -o /dev/null -w "%{http_code}" -m 10 "$frontend_health_url" 2>/dev/null)
            _fe_code=${_fe_code:-000}
            if [[ "$_fe_code" =~ ^[23] ]]; then
                frontend_health_ok="OK"
                break
            fi
            log "  프론트엔드 헬스체크 재시도 ${_fe_retry}/3 code=$_fe_code url=$frontend_health_url"
        done
    fi

    # ═══ 자동 롤백: health-check FAIL 시 이전 커밋으로 복구 ═══
    if [[ "$health_ok" == "FAIL" || "$frontend_health_ok" == "FAIL" ]]; then
        log "  ROLLBACK_START job=$job_id project=$project — health-check 실패 (backend=$health_ok frontend=$frontend_health_ok)"
        post_to_chat "$session_id" "🔴 [Pipeline Runner] health-check 실패 (backend=$health_ok frontend=$frontend_health_ok) — 자동 롤백 시작: $job_id"

        cd "$worktree_dir" 2>/dev/null || true
        if verify_isolated_job_worktree "$job_id" "$worktree_dir" "$main_workdir" \
            && git -C "$worktree_dir" revert --no-edit "$current_sha" 2>/dev/null; then
            local rollback_sha rollback_out rollback_err rollback_exit=0 _rollback_remote_note=""
            rollback_sha=$(git -C "$worktree_dir" rev-parse HEAD 2>/dev/null || true)
            rollback_out=$(mktemp "/tmp/pipeline-rollback-${job_id}.out.XXXXXX")
            rollback_err=$(mktemp "/tmp/pipeline-rollback-${job_id}.err.XXXXXX")
            AADS_RUNNER_JOB_ID="$job_id" git -C "$worktree_dir" push origin "${rollback_sha}:refs/heads/main" >"$rollback_out" 2>"$rollback_err" || rollback_exit=$?
            record_git_diagnostics "$job_id" "$([[ "$rollback_exit" -eq 0 ]] && echo rollback_push_succeeded || echo rollback_push_failed)" \
                "$worktree_dir" "$rollback_exit" "$(tail -30 "$rollback_out")" "$(tail -30 "$rollback_err")" >/dev/null
            rm -f "$rollback_out" "$rollback_err"
            if [[ "$rollback_exit" -ne 0 ]]; then
                _build_fail="${_build_fail:+${_build_fail};}rollback:push_fail"
                log "  ROLLBACK_PUSH_FAIL: 진단을 pipeline_jobs.logs에 저장"
            fi
            log "  ROLLBACK_REVERT: git revert HEAD 성공"

            case "$project" in
                AADS)
                    if [[ "$target_repo" == "aads-dashboard" ]]; then
                        local _dash_rollback_rc=0
                        dashboard_deploy_release "$rollback_sha" 2>&1 | tail -10 || _dash_rollback_rc=$?
                        case "$_dash_rollback_rc" in
                            0) log "  ROLLBACK_DEPLOY: dashboard deploy 성공" ;;
                            75)
                                _rollback_remote_note="aads-dashboard:launcher_locked"
                                log "  ROLLBACK_DEPLOY: dashboard 보류 — launcher lock retry exhausted"
                                ;;
                            2)
                                _rollback_remote_note="aads-dashboard:release sha not pushed"
                                log "  ROLLBACK_DEPLOY: dashboard 실패 — release sha not pushed"
                                ;;
                            *) log "  ROLLBACK_DEPLOY: dashboard deploy 실패 — 기존 서비스 유지" ;;
                        esac
                    else
                        # 롤백/revert 커밋도 격리 worktree에서 동일한 인증 경로로 배포한다.
                        if AADS_DEPLOY_FOREGROUND=1 \
                           AADS_DEPLOY_SOURCE_DIR="$worktree_dir" \
                           AADS_DEPLOY_STATE_DIR="$main_workdir" \
                           bash "$worktree_dir/deploy.sh" bluegreen 2>&1 | tail -10; then
                            log "  ROLLBACK_DEPLOY: isolated bluegreen 성공"
                        else
                            log "  ROLLBACK_DEPLOY: bluegreen 실패 — 기존 서비스 유지"
                        fi
                    fi
                    ;;
                KIS)
                    systemctl restart kis-v41-api 2>/dev/null || true
                    ;;
                GO100)
                    if go100_deploy_is_remote; then
                        go100_queue_backend_release "$rollback_sha" "$worktree_dir" "$_go100_release_units" "$_go100_release_scope"
                        _rollback_remote_note="${GO100_RELEASE_QUEUE_LABEL}"
                        log "  ROLLBACK_REMOTE_RESTART_NOT_DONE job=$job_id sha=${rollback_sha} label=${_rollback_remote_note} — 실제 슬롯 미반영, 수동 blue/green 승인 필요"
                    else
                        GO100_DEPLOY_CALL_TIMEOUT=180 go100_deploy_call systemctl restart go100 2>/dev/null || true
                    fi
                    ;;
                SF)
                    docker restart shortflow-worker 2>/dev/null || true
                    ;;
                NTV2)
                    docker exec newtalk-v2-app php artisan optimize 2>/dev/null || true
                    ;;
            esac

            sleep 10
            local rollback_health="FAIL"
            if [[ -n "$health_url" ]]; then
                if GO100_DEPLOY_CALL_TIMEOUT=30 ${_health_via[@]+"${_health_via[@]}"} curl -sf -o /dev/null "$health_url" 2>/dev/null; then
                    rollback_health="OK"
                fi
            fi

            post_to_chat "$session_id" "↩️ [Pipeline Runner] 자동 롤백 완료 (롤백 후 health=${rollback_health}): $job_id"
            log "  ROLLBACK_DONE job=$job_id rollback_health=$rollback_health"

            if [[ -n "${TELEGRAM_BOT_TOKEN:-}" && -n "${TELEGRAM_CHAT_ID:-}" ]]; then
                curl -s -m 10 -X POST \
                    "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
                    -d "chat_id=${TELEGRAM_CHAT_ID}" \
                    -d "text=🔴 [Runner] 자동 롤백 실행: ${job_id} (${project}) — health=${rollback_health}" \
                    -d "parse_mode=HTML" 2>/dev/null || true
            fi

            db_update "UPDATE pipeline_jobs SET status='error', phase='health_check_fail_rollback',
                       error_detail='health_check_fail_rollback',
                       review_feedback=COALESCE(review_feedback,'') || E'\n[자동롤백] health-check 실패 → git revert → rollback_health=${rollback_health}${_rollback_remote_note:+ remote_restart=${_rollback_remote_note}}',
                       completed_at=NOW(), updated_at=NOW() WHERE job_id='${job_id}';"
            record_runner_event "$job_id" "job_terminal" "error" "health_check_fail_rollback" "" "" "" "" "{\"error_detail\":\"health_check_fail_rollback\",\"rollback_health\":\"${rollback_health}\"${_rollback_remote_note:+,\"remote_restart\":\"${_rollback_remote_note}\"}}"
            post_to_chat "$session_id" "🔴 [Pipeline Runner] 자동 롤백으로 에러 처리: $job_id"
            _release_deploy_lock "$project" "$job_id"
            _notify_ai "$job_id"
            promote_next_queued "$project"
            return 1
        else
            log "  ROLLBACK_REVERT_FAIL: git revert 실패 — 수동 복구 필요"
            _release_deploy_lock "$project" "$job_id"
            post_to_chat "$session_id" "🔴 [Pipeline Runner] 자동 롤백 실패 (git revert 불가) — 수동 복구 필요: $job_id"
            _notify_ai "$job_id"
            promote_next_queued "$project"
        fi
    fi

    # 배포 반영 게이트: AADS backend 릴리스를 시도한 잡만, 빌드 실패가 없을 때만 검사한다.
    # (대시보드·비-AADS 경로는 건드리지 않는다.)
    if [[ "$_aads_live_gate" == "required" && -z "$_build_fail" ]]; then
        aads_deploy_live_gate "$job_id" "$session_id" "$current_sha" "$worktree_dir" "$main_workdir" \
            || _aads_live_blocked="true"
    fi

    # 최종 판정: 빌드 실패 플래그가 있으면 성공 처리 금지
    if [[ "$_aads_live_blocked" == "true" ]]; then
        :  # aads_deploy_live_gate 가 error(deploy_not_live) 또는 deploying(deploy_queued) 을 이미 기록했다.
    elif [[ -n "$_build_fail" ]]; then
        db_update "UPDATE pipeline_jobs SET status='error', phase='build_fail',
                   error_detail='${_build_fail}',
                   review_feedback=COALESCE(review_feedback,'') || E'\n[v2.1][배포실패] backend_health=${health_ok} frontend_health=${frontend_health_ok} build_fail=${_build_fail}',
                   completed_at=NOW(), updated_at=NOW() WHERE job_id='${job_id}';"
        record_runner_event "$job_id" "job_terminal" "error" "build_fail" "" "" "" "" "{\"error_detail\":\"${_build_fail}\"}"
        post_to_chat "$session_id" "🔴 [Pipeline Runner] 배포 부분 실패 — 빌드 실패 감지: ${_build_fail} (backend=${health_ok} frontend=${frontend_health_ok}): $job_id"
        log "  DEPLOYED_PARTIAL_FAIL job=$job_id build_fail=$_build_fail"
    elif [[ -n "$_deploy_deferred" ]]; then
        # 보류는 오류가 아니다: status=done(기존 소비자 호환), phase=deploy_deferred_intraday, deployed_at=NULL.
        db_update "UPDATE pipeline_jobs SET status='done', phase='deploy_deferred_intraday',
                   review_feedback=COALESCE(review_feedback,'') || E'\n[게이트] 배포 보류(장중/재기동 금지 구간): ${_deploy_deferred} — push 는 완료, 해당 단계는 미수행 backend=${health_ok} by=${RUNNER_HOSTNAME}',
                   deployed_at=NULL, completed_at=NOW(), updated_at=NOW() WHERE job_id='${job_id}';"
        record_runner_event "$job_id" "job_terminal" "done" "deploy_deferred_intraday" "" "" "" "" "{\"deferred\":\"${_deploy_deferred}\",\"backend_health\":\"${health_ok}\"}"
        runner_handover_record "$job_id" "done"
        post_to_chat "$session_id" "⏸ [Pipeline Runner] 배포 보류 (오류 아님): ${_deploy_deferred} — push 완료, 보류 단계는 금지 구간 종료 후 별도 배포 필요 (backend=${health_ok})"
        log "  DEPLOY_DEFERRED job=$job_id deferred=$_deploy_deferred backend_health=$health_ok"
    else
        db_update "UPDATE pipeline_jobs SET status='done', phase='done',
                   review_feedback=COALESCE(review_feedback,'') || E'\n[v2.1][배포완료] backend_health=${health_ok} frontend_health=${frontend_health_ok} by=${RUNNER_HOSTNAME}',
                   deployed_at=NOW(), completed_at=NOW(), updated_at=NOW() WHERE job_id='${job_id}';"
        record_runner_event "$job_id" "job_terminal" "done" "done" "" "" "" "" "{\"backend_health\":\"${health_ok}\",\"frontend_health\":\"${frontend_health_ok}\"}"
        runner_handover_record "$job_id" "done"
        _generate_wrap "$job_id" "$project" "${priority:-P2}" "${title:-$job_id}"
        post_to_chat "$session_id" "✅ [Pipeline Runner] 배포 완료 (backend=${health_ok} frontend=${frontend_health_ok})"
        log "  DEPLOYED job=$job_id backend_health=$health_ok frontend_health=$frontend_health_ok"
    fi

    # Redis deploy lock 해제
    _release_deploy_lock "$project" "$job_id"

    # 채팅AI 자동 반응 트리거
    _notify_ai "$job_id"

    # worktree 정리
    _reap_job_temp_pg "$job_id" || true
    _reap_job_test_containers "$job_id" || true
    if [[ -d "/tmp/aads-wt-${job_id}" ]]; then
        cd "$main_workdir"
        git worktree remove "/tmp/aads-wt-${job_id}" --force 2>/dev/null || rm -rf "/tmp/aads-wt-${job_id}" 2>/dev/null || true
        log "  WORKTREE_CLEANUP: /tmp/aads-wt-${job_id}"
    fi

    # 배포 완료 후 다음 queued 작업 승격
    promote_next_queued "$project"
}

# ── 거부된 작업 원복 ──────────────────────────────────────────────────
reject_job() {
    local job_id="$1" project="$2" session_id="$3"
    local _job_instruction=""
    _job_instruction=$(get_job_instruction "$job_id")
    local workdir
    if ! workdir=$(resolve_project_workdir "$project" "$_job_instruction"); then
        fail_invalid_aads_target "$job_id" "$session_id"
        return 1
    fi
    [[ -z "$workdir" || ! -d "$workdir" ]] && return 1

    log "▶ REJECT job=$job_id project=$project workdir=$workdir"
    cd "$workdir"

    # v2.2: 해당 Runner의 변경사항만 선택적 원복 (다른 Runner의 배포된 변경 보호)
    local worktree_dir="/tmp/aads-wt-${job_id}"
    _reap_job_temp_pg "$job_id" || true
    _reap_job_test_containers "$job_id" || true
    if [[ -d "$worktree_dir" ]]; then
        _preserve_worktree_patch "$job_id" "$worktree_dir"
        cd "$workdir"
        git worktree remove "$worktree_dir" --force 2>/dev/null || rm -rf "$worktree_dir" 2>/dev/null || true
        log "  REJECT_WORKTREE_CLEANUP: $worktree_dir"
    else
        log "  REJECT_NO_WORKTREE: $job_id — main workdir mutation skipped"
    fi

    db_update "UPDATE pipeline_jobs SET status='rejected_done', phase='rejected_done', rejected_at=COALESCE(rejected_at, NOW()), completed_at=NOW(), updated_at=NOW() WHERE job_id='${job_id}';"
    record_runner_event "$job_id" "job_terminal" "rejected_done" "rejected_done" "" "" "" "" "{\"reason\":\"user_rejected\"}"
    _release_work_lock "$project" "$job_id"
    _release_deploy_lock "$project" "$job_id"
    post_to_chat "$session_id" "↩️ [Pipeline Runner] 거부된 작업 코드 원복 완료: $job_id"
    log "  REJECTED job=$job_id"

    # worktree 정리
    _reap_job_temp_pg "$job_id" || true
    _reap_job_test_containers "$job_id" || true
    if [[ -d "/tmp/aads-wt-${job_id}" ]]; then
        cd "$workdir"
        git worktree remove "/tmp/aads-wt-${job_id}" --force 2>/dev/null || rm -rf "/tmp/aads-wt-${job_id}" 2>/dev/null || true
        log "  WORKTREE_CLEANUP: /tmp/aads-wt-${job_id}"
    fi

    # 거부 후 다음 queued 작업 승격
    promote_next_queued "$project"
}

# stuck 후보 한 건의 처분: recover | skip_alive | skip_peer (stdout).
#  - 이 호스트가 집은 작업(runner_host 일치 또는 미기록)의 runner_pid 가 살아 있으면 skip_alive.
#  - 다른 호스트가 집은 작업은 그 호스트 러너가 살아 있는 동안 판정하지 않는다(skip_peer).
#    pid 는 호스트 간에 의미가 없다. 그 호스트 러너 하트비트가 RUNNER_PEER_DEAD_SEC(기본 1800) 넘게
#    끊겼거나 기록이 없으면 recover — 죽은 서버의 작업이 영원히 슬롯을 쥐지 않게 한다.
#    조회 실패는 skip_peer(확인 못 한 작업은 죽이지 않는다).
_stale_job_verdict() {
    local _pid="${1// /}" _host="${2// /}" _age
    if [[ -n "$_host" && "$_host" != "$RUNNER_HOST_NAME" ]]; then
        _age=$(db_exec "SELECT COALESCE(EXTRACT(EPOCH FROM (NOW() - last_seen_at))::bigint, -1)
                        FROM pipeline_runner_hosts WHERE host=$(sql_escape "$_host");" 2>/dev/null) || { echo skip_peer; return 0; }
        _age="${_age//[[:space:]]/}"
        if [[ "$_age" =~ ^[0-9]+$ ]] && (( _age < ${RUNNER_PEER_DEAD_SEC:-1800} )); then
            echo skip_peer
        else
            echo recover
        fi
        return 0
    fi
    if [[ "$_pid" =~ ^[1-9][0-9]*$ ]] && kill -0 "$_pid" 2>/dev/null; then
        echo skip_alive
    else
        echo recover
    fi
}

# C3: 크래시 복구 — 시작 시 stuck 작업 정리
_recover_stuck_jobs() {
    local filter="$1"

    # deploy_queued 잡은 아래 BUG-7(deploying 20분) 보다 먼저 같은 판정으로 마무리한다.
    aads_finalize_deploy_queued_jobs || true

    # BUG-7: 좀비 작업 강제 kill — running 상태 + MAX_RUNTIME(7200초) 초과 + runner_pid 존재
    local zombie_rows
    zombie_rows=$(db_exec "SELECT job_id, runner_pid, chat_session_id, project
                           FROM pipeline_jobs
                           WHERE status='running'
                             AND runner_pid IS NOT NULL
                             AND started_at IS NOT NULL
                             AND started_at < NOW() - INTERVAL '${MAX_RUNTIME} seconds'
                             AND updated_at < NOW() - INTERVAL '10 minutes'
                             $filter $(runner_own_jobs_sql);" 2>/dev/null) || true
    if [[ -n "$zombie_rows" ]]; then
        while IFS=$'\x1e' read -r z_job z_pid z_session z_project; do
            z_job="${z_job// /}"
            z_pid="${z_pid// /}"
            z_session="${z_session// /}"
            z_project="${z_project// /}"
            [[ -z "$z_job" || -z "$z_pid" ]] && continue
            log "  ZOMBIE_KILL: job=$z_job pid=$z_pid — SIGTERM 전송"
            kill -15 "$z_pid" 2>/dev/null || true
            sleep 5
            if kill -0 "$z_pid" 2>/dev/null; then
                log "  ZOMBIE_KILL: job=$z_job pid=$z_pid — SIGTERM 무시, SIGKILL 전송"
                kill -9 "$z_pid" 2>/dev/null || true
            fi
            db_update "UPDATE pipeline_jobs SET status='error', phase='error',
                       error_detail='zombie_killed',
                       runner_pid=NULL,
                       review_feedback=COALESCE(review_feedback,'') || E'\n[Zombie Kill] PID=${z_pid} SIGTERM→SIGKILL, MAX_RUNTIME=${MAX_RUNTIME}s 초과',
                       completed_at=NOW(), updated_at=NOW() WHERE job_id='${z_job}';"
            record_runner_event "$z_job" "job_terminal" "error" "error" "" "" "" "" "{\"error_detail\":\"zombie_killed\",\"runner_pid\":\"${z_pid}\"}"
            post_to_chat "$z_session" "💀 [Pipeline Runner] 좀비 작업 강제 종료 (PID=${z_pid}, ${MAX_RUNTIME}s 초과): $z_job"
            _notify_ai "$z_job"
            if [[ -n "${TELEGRAM_BOT_TOKEN:-}" && -n "${TELEGRAM_CHAT_ID:-}" ]]; then
                curl -s -m 10 -X POST \
                    "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
                    -d "chat_id=${TELEGRAM_CHAT_ID}" \
                    -d "text=💀 [Runner] 좀비 작업 강제 종료: ${z_job} (PID=${z_pid}, ${MAX_RUNTIME}s 초과)" \
                    -d "parse_mode=HTML" 2>/dev/null || true
            fi
            [[ -n "$z_project" ]] && promote_next_queued "$z_project"
        done <<< "$zombie_rows"
    fi

    # BUG-7: deploying 상태 20분 초과 → error 전환
    local deploy_timed_out
    deploy_timed_out=$(db_exec "UPDATE pipeline_jobs SET status='error', phase='error',
                                error_detail='deploy_timeout',
                                review_feedback=COALESCE(review_feedback,'') || E'\n[Deploy Timeout] deploying 상태 20분 초과',
                                completed_at=NOW(), updated_at=NOW()
                                WHERE status='deploying'
                                  AND phase IS DISTINCT FROM 'deploy_queued'
                                  AND updated_at < NOW() - INTERVAL '20 minutes'
                                  $filter
                                RETURNING job_id;" 2>/dev/null) || true
    if [[ -n "$deploy_timed_out" ]]; then
        log "  DEPLOY_TIMEOUT: $deploy_timed_out"
        while IFS= read -r _dt_id; do
            _dt_id="${_dt_id// /}"
            [[ -z "$_dt_id" ]] && continue
            [[ ! "$_dt_id" =~ ^(runner-[0-9a-f]+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$ ]] && continue
            local _dt_session _dt_project
            _dt_session=$(db_exec "SELECT chat_session_id FROM pipeline_jobs WHERE job_id='${_dt_id}';" 2>/dev/null) || true
            _dt_session="${_dt_session// /}"
            _dt_project=$(db_exec "SELECT project FROM pipeline_jobs WHERE job_id='${_dt_id}';" 2>/dev/null) || true
            _dt_project="${_dt_project// /}"
            post_to_chat "$_dt_session" "⏰ [Pipeline Runner] 배포 타임아웃 (20분 초과): $_dt_id — 자동 에러 처리됨"
            record_runner_event "$_dt_id" "job_terminal" "error" "error" "" "" "" "" "{\"error_detail\":\"deploy_timeout\"}"
            _notify_ai "$_dt_id"
            [[ -n "$_dt_project" ]] && promote_next_queued "$_dt_project"
        done <<< "$deploy_timed_out"
    fi

    # running/claimed 상태에서 updated_at 이 60분 멈춘 작업 → error로 전환.
    # 멈춘 시각만으로 회수하지 않는다: 이 호스트가 집은 작업의 runner_pid 가 살아 있으면
    # 회수 대신 updated_at 만 갱신한다 (runner.stale_recovered_kills_live_worker, 2026-10-07).
    # 살아 있는 작업의 상한은 _watchdog_check 의 timeout_max_runtime 이 맡는다.
    local stuck="" _st_rows _st_id _st_pid _st_host _st_verdict _st_hit
    _st_rows=$(db_exec "SELECT job_id, COALESCE(runner_pid::text, ''), COALESCE(runner_host, '')
                        FROM pipeline_jobs
                        WHERE status IN ('running','claimed')
                          AND updated_at < NOW() - INTERVAL '60 minutes'
                          $filter;" 2>/dev/null) || true
    while IFS=$'\x1e' read -r _st_id _st_pid _st_host; do
        _st_id="${_st_id// /}"
        [[ "$_st_id" =~ ^(runner-[0-9a-f]+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$ ]] || continue
        _st_verdict=$(_stale_job_verdict "$_st_pid" "$_st_host")
        case "$_st_verdict" in
            skip_alive)
                log "  STALE_SKIP_ALIVE job=${_st_id} pid=${_st_pid// /} host=${RUNNER_HOST_NAME}"
                db_update "UPDATE pipeline_jobs SET updated_at=NOW() WHERE job_id='${_st_id}' AND status IN ('running','claimed');" || true
                ;;
            skip_peer)
                log "  STALE_SKIP_PEER job=${_st_id} host=${_st_host// /} — 다른 호스트가 집은 작업, 판정하지 않음"
                ;;
            *)
                _st_hit=$(db_exec "UPDATE pipeline_jobs SET status='error', phase='error',
                         error_detail='stale_recovered',
                         review_feedback=COALESCE(review_feedback,'') || E'\n[Runner 크래시 복구] ${RUNNER_HOSTNAME}',
                         completed_at=NOW(), updated_at=NOW()
                         WHERE job_id='${_st_id}'
                           AND status IN ('running','claimed')
                           AND updated_at < NOW() - INTERVAL '60 minutes'
                         RETURNING job_id;" 2>/dev/null) || true
                if [[ -n "$_st_hit" ]]; then
                    stuck+="${stuck:+$'\n'}${_st_hit}"
                fi
                ;;
        esac
    done <<< "$_st_rows"
    if [[ -n "$stuck" ]]; then
        log "  RECOVERED stuck jobs: $stuck"
        # 복구된 작업의 프로젝트별로 다음 queued 승격 + 채팅 알림
        while IFS= read -r _recovered_id; do
            _recovered_id="${_recovered_id// /}"
            [[ -z "$_recovered_id" ]] && continue
            [[ ! "$_recovered_id" =~ ^(runner-[0-9a-f]+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$ ]] && continue
            local _rec_project _rec_session
            _rec_project=$(db_exec "SELECT project FROM pipeline_jobs WHERE job_id='${_recovered_id}';" 2>/dev/null) || true
            _rec_project="${_rec_project// /}"
            _rec_session=$(db_exec "SELECT chat_session_id FROM pipeline_jobs WHERE job_id='${_recovered_id}';" 2>/dev/null) || true
            _rec_session="${_rec_session// /}"
            post_to_chat "$_rec_session" "🔄 [Pipeline Runner] 장기 중단 작업 복구: $_recovered_id — 에러 처리됨"
            record_runner_event "$_recovered_id" "job_terminal" "error" "error" "" "" "" "" "{\"error_detail\":\"stale_recovered\"}"
            _notify_ai "$_recovered_id"
            [[ -n "$_rec_project" ]] && promote_next_queued "$_rec_project"
        done <<< "$stuck"
    fi

    # review_hold 복구 커밋이 러너 재시작/크래시로 중단된 경우.
    # 표시만 남고 아무도 집지 않는 상태로 영원히 두지 않는다 — 산출물은
    # 워크트리에 그대로 있으므로 종결해도 되살릴 수 있다.
    local hold_recovery_stalled
    hold_recovery_stalled=$(db_exec "UPDATE pipeline_jobs SET status='error', phase='review_hold_recovery_failed',
                                     error_detail='review_hold_recovery_stalled',
                                     review_feedback=COALESCE(review_feedback,'') || E'\n[Runner] review_hold 복구 커밋 30분 초과 — 종결(워크트리 산출물은 보존)',
                                     completed_at=NOW(), updated_at=NOW()
                                     WHERE status='review_hold'
                                       AND error_detail='review_hold_recovery_committing'
                                       AND updated_at < NOW() - INTERVAL '30 minutes'
                                       $filter
                                     RETURNING job_id;" 2>/dev/null) || true
    if [[ -n "$hold_recovery_stalled" ]]; then
        log "  REVIEW_HOLD_RECOVERY_STALLED: $hold_recovery_stalled"
    fi

    # H4: 승인 대기 타임아웃
    local expired
    expired=$(db_exec "UPDATE pipeline_jobs SET status='error', phase='error',
                       error_detail='approval_timeout',
                       review_feedback=COALESCE(review_feedback,'') || E'\n[승인 타임아웃 ${APPROVAL_TIMEOUT_HOURS}h]',
                       completed_at=NOW(), updated_at=NOW()
                       WHERE status='awaiting_approval'
                         AND updated_at < NOW() - INTERVAL '${APPROVAL_TIMEOUT_HOURS} hours'
                         $filter
                       RETURNING job_id;" 2>/dev/null) || true
    if [[ -n "$expired" ]]; then
        log "  EXPIRED approval-timeout jobs: $expired"
        while IFS= read -r _exp_id; do
            _exp_id="${_exp_id// /}"
            [[ -z "$_exp_id" ]] && continue
            [[ ! "$_exp_id" =~ ^(runner-[0-9a-f]+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$ ]] && continue
            local _exp_session _exp_project
            _exp_session=$(db_exec "SELECT chat_session_id FROM pipeline_jobs WHERE job_id='${_exp_id}';" 2>/dev/null) || true
            _exp_session="${_exp_session// /}"
            _exp_project=$(db_exec "SELECT project FROM pipeline_jobs WHERE job_id='${_exp_id}';" 2>/dev/null) || true
            _exp_project="${_exp_project///}"
            post_to_chat "$_exp_session" "⏰ [Pipeline Runner] 승인 타임아웃 (${APPROVAL_TIMEOUT_HOURS}시간 초과): $_exp_id — 자동 에러 처리됨"
            record_runner_event "$_exp_id" "job_terminal" "error" "error" "" "" "" "" "{\"error_detail\":\"approval_timeout\"}"
            _notify_ai "$_exp_id"
            [[ -n "$_exp_project" ]] && promote_next_queued "$_exp_project"
        done <<< "$expired"
    fi
}

# H3: 오래된 임시파일 정리
_cleanup_old_artifacts() {
    find "$ARTIFACT_DIR" -type f -mmin +$((ARTIFACT_MAX_AGE_HOURS * 60)) -delete 2>/dev/null || true

    # worktree 소멸 후에도 남은 단위테스트 컨테이너 스윕 (종결 경로를 못 탄 job 의 보험)
    _reap_orphan_test_containers || true

    # STALE_WORKTREE_CLEANUP: delegate runner worktrees to the shared guard.
    # It checks job status, ignored files, unmerged commits, and active users.
    local _reclaim_script
    _reclaim_script="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/reclaim_runner_worktrees.sh"
    if [[ -x "$_reclaim_script" ]]; then
        # 회수 스크립트는 자식 프로세스라 러너의 셸 변수(PGHOST 등)를 상속하지 못한다.
        # 2026-10-12 contabo14: 접속값이 없어 psql 이 로컬 소켓의 다른 DB 로 붙었고, 모든 job 이
        # unknown → 168h 보존이었다. 이 호출에만 접속값을 넘긴다(전역 export 금지).
        # 값은 명령 인자가 아닌 환경변수로만 전달해 ps 에 노출하지 않는다.
        local _sweep_ctr="" _sweep_out _sweep_line _sweep_db_down=0
        if [[ "$DB_MODE" == "docker" ]]; then _sweep_ctr="$PG_CONTAINER"; fi
        _sweep_out=$(PGHOST="$PGHOST" PGPORT="$PGPORT" PGUSER="$PGUSER" PGDATABASE="$PGDATABASE" \
            PGPASSWORD="$PGPASSWORD" PG_CONTAINER="$_sweep_ctr" RUNNER_WT_TOTAL_BUDGET=80 \
            timeout 90 bash "$_reclaim_script" 2>&1) || true
        while IFS= read -r _sweep_line; do
            [[ -n "$_sweep_line" ]] || continue
            log "  WORKTREE_SWEEP ${_sweep_line}"
            if [[ "$_sweep_line" == *"DB unavailable"* ]]; then _sweep_db_down=1; fi
        done <<< "$_sweep_out"
        if (( _sweep_db_down )); then
            _warn_reclaimer_db_unavailable "$_reclaim_script"
        elif [[ -z "$_sweep_out" ]]; then
            log "  WORKTREE_SWEEP no output (timeout 또는 비정상 종료)"
        fi
    else
        _warn_reclaimer_unavailable "$_reclaim_script"
    fi
}

# 회수 스크립트는 러너와 같은 디렉터리에 있어야 한다(sync_pipeline_runner_remote.sh 가 함께 배치).
_reclaimer_script_path() {
    printf '%s/reclaim_runner_worktrees.sh' "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
}

# 회수 스크립트 부재 경고. 2026-10-05 contabo14 는 이 스크립트가 없어 5분 주기 정리마다
# "reclaimer unavailable" 이 조용히 181회/일 찍혔고 RUNNER_WT_MAX_KEEP 상한이 한 번도 돌지 않았다.
# 결함은 지속되므로 주기마다 알리면 스팸이다 — 로그·텔레그램·오류사전을 RECLAIMER_WARN_INTERVAL_MIN(기본 24h)에 한 번만 낸다.
_warn_reclaimer_unavailable() {
    local script="$1"
    local flag="${RECLAIMER_MISSING_FLAG:-/tmp/aads-runner-reclaimer-missing.flag}"
    local interval="${RECLAIMER_WARN_INTERVAL_MIN:-1440}"
    [[ "$interval" =~ ^[0-9]+$ ]] || interval=1440
    if [[ -f "$flag" && -z "$(find "$flag" -mmin +"$interval" 2>/dev/null)" ]]; then
        return 0
    fi
    : > "$flag" 2>/dev/null || true
    local msg="STALE_WORKTREE_CLEANUP: reclaimer unavailable: ${script}"
    log "  WARN ${msg} — worktree 수량 상한(RUNNER_WT_MAX_KEEP)·보존기간 정리·즉시 회수가 동작하지 않는다. sync_pipeline_runner_remote.sh 로 같은 디렉터리에 배치하라 (이 경고는 ${interval}분에 한 번)"
    if [[ -n "${TELEGRAM_BOT_TOKEN:-}" && -n "${TELEGRAM_CHAT_ID:-}" ]]; then
        curl -s -m 10 -X POST \
            "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
            -d "chat_id=${TELEGRAM_CHAT_ID}" \
            -d "text=⚠️ [Runner] ${RUNNER_HOST_NAME:-$(hostname -s)}: ${msg} — worktree 회수 정지 (디스크 누적 위험)" \
            -d "parse_mode=HTML" >/dev/null 2>&1 || true
    fi
    local err_file
    err_file=$(mktemp /tmp/reclaimer-missing.XXXXXX 2>/dev/null) || return 0
    printf '%s (host=%s)\n' "$msg" "${RUNNER_HOST_NAME:-unknown}" > "$err_file"
    lookup_error_book "$err_file" "reclaimer-missing"
    rm -f "$err_file"
}

# 회수 스크립트가 DB 를 못 읽을 때의 경고. 이 상태에서는 모든 job 이 unknown 이라 RUNNER_WT_UNKNOWN_RETENTION_HOURS(168h)
# 동안 폴더가 쌓인다. 결함은 지속되므로 RECLAIMER_WARN_INTERVAL_MIN(기본 24h)에 한 번만 알린다.
_warn_reclaimer_db_unavailable() {
    local script="$1"
    local flag="${RECLAIMER_DB_FLAG:-/tmp/aads-runner-reclaimer-db.flag}"
    local interval="${RECLAIMER_WARN_INTERVAL_MIN:-1440}"
    [[ "$interval" =~ ^[0-9]+$ ]] || interval=1440
    if [[ -f "$flag" && -z "$(find "$flag" -mmin +"$interval" 2>/dev/null)" ]]; then
        return 0
    fi
    : > "$flag" 2>/dev/null || true
    local msg="STALE_WORKTREE_CLEANUP: reclaimer DB unavailable: ${script} (DB_MODE=${DB_MODE:-?} host=${PGHOST:-?}:${PGPORT:-?})"
    log "  WARN ${msg} — 모든 worktree 가 unknown 상태로 ${RUNNER_WT_UNKNOWN_RETENTION_HOURS:-168}h 보존된다 (이 경고는 ${interval}분에 한 번)"
    if [[ -n "${TELEGRAM_BOT_TOKEN:-}" && -n "${TELEGRAM_CHAT_ID:-}" ]]; then
        curl -s -m 10 -X POST \
            "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
            -d "chat_id=${TELEGRAM_CHAT_ID}" \
            -d "text=⚠️ [Runner] ${RUNNER_HOST_NAME:-$(hostname -s)}: ${msg} — 주기 회수가 DB 를 읽지 못해 worktree 가 쌓인다" \
            -d "parse_mode=HTML" >/dev/null 2>&1 || true
    fi
    local err_file
    err_file=$(mktemp /tmp/reclaimer-db.XXXXXX 2>/dev/null) || return 0
    printf '%s (host=%s)\n' "$msg" "${RUNNER_HOST_NAME:-unknown}" > "$err_file"
    lookup_error_book "$err_file" "reclaimer-db"
    rm -f "$err_file"
}

# 종료한 job 의 worktree 가 깨끗하면 즉시 회수한다 (AADS-RUNNER-WT-RECLAIM-ON-FINISH).
# 판정은 reclaim_runner_worktrees.sh 의 즉시 회수 모드가 한다 — 종료 상태 여부, 미커밋/ignored 변경,
# origin/main 에 없는 커밋, 열린 프로세스. 하나라도 걸리면 보존하고 기존 24h 정책에 맡긴다.
# awaiting_approval·review_hold 등 비종료 상태는 DB 상태 확인에서 걸러진다(승인 시 커밋에 필요).
_reclaim_finished_worktree() {
    local job_id="$1" status phase is_rework meta script out line delim tmp raw_phase raw_rework
    [[ "${RUNNER_WT_IMMEDIATE_RECLAIM:-1}" == "1" ]] || return 0
    [[ "$job_id" =~ ^runner-[0-9a-zA-Z_-]+$ ]] || return 0
    [[ -d "/tmp/aads-wt-${job_id}" ]] || return 0
    status=$(db_exec "SELECT status FROM pipeline_jobs WHERE job_id=$(sql_escape "$job_id");" -v ON_ERROR_STOP=1 2>/dev/null | tr -d '[:space:]') || status=""
    case "$status" in
        done|error|cancelled|rejected_done|failed) ;;
        *)
            log "  WORKTREE_RECLAIM_SKIP job=$job_id status=${status:-unknown} (비종료 상태 — 보존)"
            return 0
            ;;
    esac
    # review_failed·자동 재작업 대상 등 산출물 재사용 판정은 reclaim 스크립트가 phase/is_rework 로 한다.
    # SQL 에서 전체 error_detail 로 재작업 여부(is_rework)를 판정해 1000자 절단 오판을 방지한다.
    # 조회 실패·오류 출력·구분자 불일치·미지 값은 fail-closed: phase=__unknown__ 로 넘겨 즉시 아카이브·삭제를 막는다(24h 보존 약속).
    phase="__unknown__"; is_rework=0
    meta=$(db_exec "SELECT COALESCE(phase,''), (CASE WHEN status != 'error' THEN 0 WHEN phase = 'review_failed' THEN (CASE WHEN COALESCE(error_detail, '') LIKE 'review_failed: verdict=REQUEST_CHANGES%' THEN 1 ELSE 0 END) WHEN phase = 'push_stale_base' THEN 1 WHEN phase = 'deploy_isolated_stale_approval' THEN 1 WHEN phase = 'error' AND COALESCE(error_detail, '') = 'deploy_isolated_stale_approval' THEN 1 WHEN (phase = 'deploy_isolated_push_state' OR (phase = 'error' AND COALESCE(error_detail, '') LIKE 'deploy_isolated_push_state%')) THEN (CASE WHEN COALESCE(error_detail, '') LIKE '%stale_base%' AND COALESCE(error_detail, '') NOT LIKE '%fetch_fail%' THEN 1 ELSE 0 END) ELSE 0 END) FROM pipeline_jobs WHERE job_id=$(sql_escape "$job_id");" -v ON_ERROR_STOP=1 2>/dev/null) || meta=""
    delim=$'\x1e'
    tmp="${meta//[^$delim]/}"
    if [[ -n "$meta" && "$meta" != *$'\n'* && ! "$meta" =~ (ERROR|FATAL|PANIC|psql:) && "${#tmp}" -eq 1 ]]; then
        IFS=$'\x1e' read -r raw_phase raw_rework <<< "$meta" || true
        raw_phase="${raw_phase//[[:space:]]/}"
        raw_rework="${raw_rework//[[:space:]]/}"
        [[ -n "$raw_phase" ]] || raw_phase="__none__"
        case "$raw_phase" in
            ""|__none__|review_failed|push_stale_base|deploy_isolated_push_state|deploy_isolated_stale_approval|review_hold|review_hold_*|ai_review|done|error|cancelled|failed|rejected_done|completed|no_changes|queued|queued_for_deploy|running|awaiting_approval|approved|before|blocked_dependency|dedup_blocked|build_fail|deploy_failed|deploying|deploy_lock_fail|deploy_lock_wait|deploy_not_live|deploy_queued|deploy_skip_docs_only|deploy_already_present|deploy_deferred_intraday|health_check_fail_rollback|push_fail|push_only_by_directive|reconciled_stale|retry_execution_blocked|rolling_back|token_missing|acct_release_via_aads|auth_unavailable|auth_recovery_pending|claude_code_detached|claude_code_work|tool_timeout|cancelled_by_operator)
                phase="$raw_phase"
                [[ "$raw_rework" == "1" ]] && is_rework=1 || is_rework=0
                ;;
            *)
                phase="__unknown__"
                is_rework=0
                ;;
        esac
    fi
    # worktree 가 깨끗하지 않아 보존되더라도 종료 job 이 띄운 임시 PG 는 회수한다.
    _reap_job_temp_pg "$job_id" || true
    _reap_job_test_containers "$job_id" || true
    script="$(_reclaimer_script_path)"
    if [[ ! -x "$script" ]]; then
        _warn_reclaimer_unavailable "$script"
        return 0
    fi
    out=$(RUNNER_WT_ONLY_JOB="$job_id" RUNNER_WT_ONLY_STATUS="$status" RUNNER_WT_ONLY_PHASE="$phase" RUNNER_WT_ONLY_IS_REWORK="$is_rework" RUNNER_WT_ONLY_ERROR_DETAIL="" timeout 45 bash "$script" 2>&1) || true
    while IFS= read -r line; do
        [[ -n "$line" ]] && log "  WORKTREE_RECLAIM job=$job_id ${line}"
    done <<< "$out"
    return 0
}

# BUG-5: 소요시간 이상치 알림 — running 작업 60분/120분 초과 시 텔레그램 알림 (중복 방지 플래그)
_check_runtime_alerts() {
    local filter="$1"
    local running_rows
    running_rows=$(db_exec "SELECT job_id, chat_session_id, project,
                            FLOOR(EXTRACT(EPOCH FROM (NOW() - started_at))/60)::int
                            FROM pipeline_jobs
                            WHERE status='running'
                              AND started_at IS NOT NULL
                              $filter;" 2>/dev/null) || true
    [[ -z "$running_rows" ]] && return 0

    while IFS=$'\x1e' read -r r_job_id r_session r_project r_elapsed; do
        r_job_id="${r_job_id// /}"
        r_elapsed="${r_elapsed// /}"
        [[ -z "$r_job_id" || -z "$r_elapsed" ]] && continue
        [[ ! "$r_job_id" =~ ^(runner-[0-9a-f]+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$ ]] && continue
        [[ ! "$r_elapsed" =~ ^[0-9]+$ ]] && continue

        if [[ "$r_elapsed" -ge 120 ]]; then
            # 2차 경고 (120분 초과)
            local flag_120="/tmp/runner_alert_${r_job_id}_120"
            if [[ ! -f "$flag_120" ]]; then
                touch "$flag_120"
                log "  RUNTIME_ALERT_120 job=$r_job_id elapsed=${r_elapsed}m"
                post_to_chat "$r_session" "🚨 [Pipeline Runner] 2차 경고 — 작업 120분 초과 (${r_elapsed}분 경과): $r_job_id"
                if [[ -n "${TELEGRAM_BOT_TOKEN:-}" && -n "${TELEGRAM_CHAT_ID:-}" ]]; then
                    curl -s -m 10 -X POST \
                        "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
                        -d "chat_id=${TELEGRAM_CHAT_ID}" \
                        -d "text=🚨 [Runner] 2차 경고 — 작업 120분 초과: ${r_job_id} (${r_project}, ${r_elapsed}분 경과)" \
                        -d "parse_mode=HTML" 2>/dev/null || true
                fi
            fi
        elif [[ "$r_elapsed" -ge 60 ]]; then
            # 1차 알림 (60분 초과)
            local flag_60="/tmp/runner_alert_${r_job_id}_60"
            if [[ ! -f "$flag_60" ]]; then
                touch "$flag_60"
                log "  RUNTIME_ALERT_60 job=$r_job_id elapsed=${r_elapsed}m"
                post_to_chat "$r_session" "⚠️ [Pipeline Runner] 소요시간 이상 — 작업 60분 초과 (${r_elapsed}분 경과): $r_job_id"
                if [[ -n "${TELEGRAM_BOT_TOKEN:-}" && -n "${TELEGRAM_CHAT_ID:-}" ]]; then
                    curl -s -m 10 -X POST \
                        "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
                        -d "chat_id=${TELEGRAM_CHAT_ID}" \
                        -d "text=⚠️ [Runner] 작업 60분 초과: ${r_job_id} (${r_project}, ${r_elapsed}분 경과)" \
                        -d "parse_mode=HTML" 2>/dev/null || true
                fi
            fi
        fi
    done <<< "$running_rows"
}

# ── 메인 루프 ─────────────────────────────────────────────────────────
# ── 스크립트 변경 시 자기 재적용 (RUNNER-SELF-RELOAD) ────────────────
# 러너는 몇 시간에서 며칠을 도는 bash 프로세스다. bash 는 기동 시 함수 정의를
# 전부 파싱하므로, 릴리스가 이 파일을 갈아도 **이미 돌고 있는 러너는 옛 코드로
# 계속 돈다.** 2026-09-29 이 함정으로 하루를 잃었다 — 배포 게이트 연쇄 차단
# 교정(ae3c1712)이 09:46 KST 에 main 에 들어갔는데, 데몬은 08:00 KST 기동본
# 이었고 그 뒤로도 승인 4건이 전부 같은 `deploy_isolated_stale_approval` 로
# 죽었다. 파일을 고치고 "고쳤다"고 보고하는 동안 운영은 옛 코드였다.
#
# 그래서 유휴 시점에 스스로 갈아끼운다. 조건 셋을 모두 만족할 때만 한다.
#   1) 진행 중 작업이 0건 — 작업 중에 바꾸면 자식 프로세스가 고아가 된다.
#   2) 새 파일이 `bash -n` 을 통과 — 쓰다 만 파일로 자살하지 않는다.
#   3) 싱글턴 lock FD 9 를 먼저 닫는다 — flock 은 같은 프로세스의 다른 FD
#      에도 걸리므로, 닫지 않고 exec 하면 새 인스턴스가 자기 락에 막힌다.
# 끄는 법: RUNNER_SELF_RELOAD=0
RUNNER_SELF_PATH="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
RUNNER_SELF_FINGERPRINT=""
RUNNER_SELF_ARGV=()

_runner_self_fingerprint() {
    [[ -f "$RUNNER_SELF_PATH" ]] || return 1
    sha256sum "$RUNNER_SELF_PATH" 2>/dev/null | awk '{print $1}'
}

maybe_reexec_on_self_change() {
    # Protocol v1 applies immutable files only in a controller transaction.
    # Self-exec must not release/reacquire the lifetime lease under admission EX.
    [[ "${RUNNER_MAINTENANCE_ACTIVE:-0}" == 1 ]] && return 0
    [[ "${RUNNER_SELF_RELOAD:-1}" == "1" ]] || return 0
    [[ -n "$RUNNER_SELF_FINGERPRINT" ]] || return 0
    (( ${#_bg_jobs[@]} == 0 )) || return 0
    [[ -z "${_current_job_id:-}" ]] || return 0
    local _now=""
    _now=$(_runner_self_fingerprint) || return 0
    [[ -n "$_now" && "$_now" != "$RUNNER_SELF_FINGERPRINT" ]] || return 0
    if ! bash -n "$RUNNER_SELF_PATH" 2>/dev/null; then
        log "  SELF_RELOAD_SKIP: 새 스크립트 구문 오류 — 현재 코드 유지 (${_now:0:12})"
        RUNNER_SELF_FINGERPRINT="$_now"
        return 0
    fi
    log "  SELF_RELOAD: 스크립트 변경 감지 — exec 로 재적용 (${RUNNER_SELF_FINGERPRINT:0:12} → ${_now:0:12})"
    exec 9>&- || true
    exec bash "$RUNNER_SELF_PATH" "${RUNNER_SELF_ARGV[@]+"${RUNNER_SELF_ARGV[@]}"}"
}

# Main-shell state: command substitutions would discard the five-minute throttle.
declare -A _runner_slot_wait_at=()
runner_record_slot_wait() {
    local filter="$1" rows jid project queued running limit holders meta now="$SECONDS"
    local scope engine holder separator
    local -a holder_tokens=()
    local server_limit="${MAX_CONCURRENT_SERVER:-${MAX_CONCURRENT_GLOBAL:-10}}"
    scope="$(runner_pool_host_scope_sql r)"
    if [[ -z "${MAX_CONCURRENT_SERVER:-}" ]]; then
        scope="AND r.runner_host=$(sql_escape "$RUNNER_HOST_NAME")"
        [[ "${RUNNER_THROTTLE_SCOPE:-host}" == global ]] && scope=""
    fi
    if [[ "${RUNNER_ENGINE_MODE:-general}" == litellm ]]; then
        engine="AND COALESCE(NULLIF(p.worker_model,''),NULLIF(p.model,''),'') LIKE 'litellm:%'"
    else
        engine="AND NOT (COALESCE(NULLIF(p.worker_model,''),NULLIF(p.model,''),'') LIKE 'litellm:%' AND p.project IN ('GO100','KIS','SF','NTV2'))"
    fi
    rows=$(db_exec "WITH eligible AS (
        SELECT p.job_id, p.project, count(*) OVER (PARTITION BY p.project) AS queued
        FROM pipeline_jobs p WHERE p.status='queued' AND p.phase IN ('queued','coding') $filter $engine
        AND (p.depends_on IS NULL OR EXISTS (SELECT 1 FROM pipeline_jobs dep WHERE dep.job_id=p.depends_on AND dep.status='done'))
    ) SELECT p.job_id, p.project, p.queued, h.running, h.lim, h.holders
      FROM eligible p CROSS JOIN LATERAL (
        SELECT count(*) AS running, ${server_limit} AS lim,
          COALESCE(string_agg(r.job_id || ':' || floor(EXTRACT(EPOCH FROM
            (NOW()-COALESCE(r.started_at,r.updated_at)))/60)::text, ',' ORDER BY r.job_id),'') AS holders
        FROM pipeline_jobs r WHERE r.status IN ('running','claimed') $scope
          $([[ -n "${MAX_CONCURRENT_SERVER:-}" ]] && printf '%s' "$filter")
      ) h WHERE h.running >= h.lim
      UNION ALL
      SELECT p.job_id, p.project, p.queued, count(*), ${MAX_CONCURRENT_PER_PROJECT:-6},
        string_agg(r.job_id || ':' || floor(EXTRACT(EPOCH FROM
          (NOW()-COALESCE(r.started_at,r.updated_at)))/60)::text, ',' ORDER BY r.job_id)
      FROM eligible p JOIN pipeline_jobs r ON r.project=p.project
      WHERE r.status IN ('running','claimed') $(runner_pool_host_scope_sql r)
      GROUP BY p.job_id,p.project,p.queued HAVING count(*) >= ${MAX_CONCURRENT_PER_PROJECT:-6};" 2>/dev/null) || return 0
    while IFS=$'\x1e' read -r jid project queued running limit holders; do
        [[ -n "$jid" ]] || continue
        if [[ -n "${_runner_slot_wait_at[$jid]+set}" ]] && (( now - _runner_slot_wait_at[$jid] < 300 )); then continue; fi
        # Only this restricted alphabet is interpolated into JSON (no escaping needed).
        meta='{"reason":"slot_full","holders":['
        separator=""
        IFS=',' read -r -a holder_tokens <<< "$holders"
        for holder in "${holder_tokens[@]}"; do
            [[ "$holder" =~ ^[A-Za-z0-9_-]+:[0-9]+$ ]] || continue
            meta+="${separator}\"${holder}\""
            separator=','
        done
        meta+=']}'
        record_runner_event "$jid" queue_wait queued queued "" "" "" "" "$meta" || continue
        _runner_slot_wait_at[$jid]=$now
        log "SLOT_WAIT project=$project queued=$queued running=$running/$limit holders=$holders"
    done <<< "$rows"
}

# A failed probe alone is not proof of death (EPERM/proc unavailable => skip).
runner_worker_dead() {
    [[ "$1" =~ ^[1-9][0-9]*$ ]] || return 1
    if kill -0 "$1" 2>/dev/null; then return 1; fi
    [[ -r /proc/self/stat && ! -d "/proc/$1" ]]
}

runner_recover_dead_workers() {
    local filter="$1" rows jid pid host project session status unstarted hit reason
    rows=$(db_exec "SELECT job_id, COALESCE(runner_pid::text,''), runner_host, project,
        COALESCE(chat_session_id::text,''), status,
        (status='claimed' AND started_at IS NULL AND updated_at < NOW()-INTERVAL '10 minutes')::text
        FROM pipeline_jobs WHERE status IN ('running','claimed')
          AND runner_host=$(sql_escape "$RUNNER_HOST_NAME") $filter;" 2>/dev/null) || return 0
    while IFS=$'\x1e' read -r jid pid host project session status unstarted; do
        [[ "$jid" =~ ^[A-Za-z0-9_-]+$ && "$host" == "$RUNNER_HOST_NAME" ]] || continue
        [[ "$pid" =~ ^[1-9][0-9]*$ ]] || continue
        # A live PID wins even for an old, unstarted claim.
        runner_worker_dead "$pid" || continue
        reason=worker_pid_dead
        # This label applies only to an existing, dead PID. NULL-PID orphan
        # claims remain the responsibility of reclaim_orphan_claims (2 minutes).
        [[ "$unstarted" == true || "$unstarted" == t ]] && reason=claimed_unstarted_10m
        hit=$(db_exec "UPDATE pipeline_jobs SET status='error', phase='error',
            error_detail='stale_recovered', runner_pid=NULL,
            review_feedback=COALESCE(review_feedback,'') || E'\n[Runner 워커 소멸 복구] ${reason}',
            completed_at=NOW(), updated_at=NOW()
            WHERE job_id='${jid}' AND status='${status}'
              AND runner_host=$(sql_escape "$RUNNER_HOST_NAME") AND runner_pid=${pid}
            RETURNING job_id;" 2>/dev/null) || continue
        [[ -n "$hit" ]] || continue
        log "RECOVERED dead worker job=$jid pid=$pid reason=$reason"
        post_to_chat "$session" "🔄 [Runner 워커 소멸 복구] $jid"
        record_runner_event "$jid" job_terminal error error "" "" "" "" "{\"error_detail\":\"stale_recovered\",\"reason\":\"${reason}\"}" || true
        _notify_ai "$jid"
        promote_next_queued "$project"
    done <<< "$rows"
}

main() {
    RUNNER_SELF_ARGV=("$@")
    _init_db_mode
    log "═══ Pipeline Runner v2.1 시작 (mode=${RUNNER_ENGINE_MODE}, 승인→커밋→푸시→빌드→배포) poll=${POLL_INTERVAL}s, max_runtime=${MAX_RUNTIME}s, retries=${MAX_RETRIES} ═══"
    if [[ -n "${MAX_CONCURRENT_SERVER:-}" ]]; then
        [[ "$MAX_CONCURRENT_SERVER" =~ ^[1-9][0-9]{0,2}$ && -n "${RUNNER_PROJECTS:-}" ]] || {
            log "ERROR: server capacity requires a positive limit and RUNNER_PROJECTS"
            return 1
        }
        log "SERVER_CAPACITY limit=${MAX_CONCURRENT_SERVER} projects=${RUNNER_PROJECTS} per_project=${MAX_CONCURRENT_PER_PROJECT} (shared across engines)"
    fi

    runner_heartbeat
    local _last_heartbeat_at=$SECONDS
    log "RUNNER_HOST=${RUNNER_HOST_NAME}"
    RUNNER_SELF_FINGERPRINT=$(_runner_self_fingerprint) || RUNNER_SELF_FINGERPRINT=""
    log "RUNNER_SELF=${RUNNER_SELF_PATH} fingerprint=${RUNNER_SELF_FINGERPRINT:0:12} self_reload=${RUNNER_SELF_RELOAD:-1}"

    # 프로젝트 필터 구성
    local project_filter=""
    if [[ -n "${RUNNER_PROJECTS:-}" ]]; then
        local _pf=""
        IFS=',' read -ra _projects <<< "$RUNNER_PROJECTS"
        for _p in "${_projects[@]}"; do
            [[ -n "$_pf" ]] && _pf="$_pf,"
            _pf="$_pf'$_p'"
        done
        project_filter="AND project IN ($_pf)"
        log "프로젝트 필터: $RUNNER_PROJECTS"
    fi

    # 파일 기반 잔여 job 정리 — 서브셸 전파 불가 문제 보완
    # 러너가 재시작될 때, 이전 실행에서 running 상태로 남은 작업을 즉시 error로 마킹
    if [ -f /tmp/.pipeline_current_job ]; then
        prev_job=$(cat /tmp/.pipeline_current_job)
        if [ -n "$prev_job" ]; then
            # SIGKILL 등으로 cleanup 트랩이 돌지 못한 경우의 복구 경로.
            # error 확정 대신 큐로 되돌려 자동 복구시킨다(재큐잉 한도는 helper가 판단).
            _shutdown_finalize_job "$prev_job" "" quiet
            log "WARN: 이전 running 작업 $prev_job 재큐잉 처리 (러너 재시작)"
        fi
        rm -f /tmp/.pipeline_current_job
    fi

    runner_recover_dead_workers "$project_filter"
    # C3: 시작 시 stuck 작업 복구
    _recover_stuck_jobs "$project_filter"
    reclaim_orphan_claims

    local _cycle=0
    # BUG-7: STUCK_CHECK_INTERVAL(기본 300초/5분) 기반 동적 cycle 계산
    local _stuck_check_cycles
    _stuck_check_cycles=$(( STUCK_CHECK_INTERVAL / POLL_INTERVAL ))
    [[ "$_stuck_check_cycles" -lt 1 ]] && _stuck_check_cycles=1
    log "STUCK_CHECK_INTERVAL=${STUCK_CHECK_INTERVAL}s → 매 ${_stuck_check_cycles} cycle마다 감지"
    while true; do
        runner_heartbeat_if_due
        # Poll admission before throttle, claims, recovery, or self reload. A
        # maintenance controller keeps us alive in QUIESCENT; no SIGTERM/requeue.
        runner_maintenance_checkpoint_or_hold
        # LR04: 서버별 정책(max_concurrent·heavy 슬롯)을 재기동 없이 반영하고 shim 대기 이벤트를 옮긴다.
        runner_host_policy_refresh || true
        runner_heavy_flush_events || true
        runner_recover_dead_workers "$project_filter"
        runner_record_slot_wait "$project_filter"
        # Legacy hosts retain the global limit. Hosts with an explicit server
        # budget enforce it atomically at claim time and keep servicing reviews.
        if [[ -z "${MAX_CONCURRENT_SERVER:-}" ]]; then
        # 기본은 이 호스트(runner_host)가 쥔 건수만 센다. 예전에는 전 서버 합계를
        # MAX_CONCURRENT_GLOBAL 과 비교해, contabo14 상한을 20 으로 올리자 AADS 러너가
        # 자기 실행 1건으로 THROTTLE 10/10 에 굶었다(2026-10-02). 전 서버 합계는
        # RUNNER_THROTTLE_SCOPE=global 로 명시한 경우에만 쓴다.
        local _running_count _throttle_host_filter=""
        if [[ "${RUNNER_THROTTLE_SCOPE:-host}" != "global" ]]; then
            _throttle_host_filter="AND runner_host=$(sql_escape "$RUNNER_HOST_NAME")"
        fi
        _running_count=$(db_exec "SELECT count(*) FROM pipeline_jobs WHERE status IN ('running','claimed') ${_throttle_host_filter};" 2>/dev/null) || _running_count="0"
        _running_count="${_running_count// /}"

        if [[ "$_running_count" -ge "${MAX_CONCURRENT_GLOBAL:-10}" ]]; then
            # 상한 도달 — 이번 사이클 대기
            if (( _cycle % 12 == 0 )); then
                log "  THROTTLE: ${_running_count}/${MAX_CONCURRENT_GLOBAL:-10} 동시 작업 — 대기"
            fi
            sleep "$POLL_INTERVAL"
            _cycle=$((_cycle + 1))
            continue
        fi
        fi

        # 방안A: 완료된 백그라운드 작업 정리
        _reap_bg_jobs

        # 유휴 시점에 스크립트가 바뀌었으면 새 코드로 갈아끼운다 (RUNNER-SELF-RELOAD)
        maybe_reexec_on_self_change

        # 선행 작업이 실패/거부/누락된 queued 작업은 claim 전에 terminal 상태로 정리
        cleanup_blocked_dependencies

        # 1) queued 작업 원자적 클레임 (C4)
        # 장중 입장 제한(RUNNER_MARKET_HOURS_GATE=1): 비긴급 실행 수가 상한이면 이번 claim 은 긴급 작업만 고른다.
        RUNNER_MH_CLAIM_EXTRA=""
        if [[ "${RUNNER_MARKET_HOURS_GATE:-0}" == "1" ]]; then
            runner_market_hours_claim_extra "$project_filter" || true
        fi
        local pending
        if runner_claim_psi_ok; then
            pending=$(claim_queued_job "$project_filter" 2>/dev/null) || true
            runner_overflow_log_claim "$pending" "$project_filter"
        else
            pending=""
        fi

        if [[ -n "$pending" ]]; then
            dispatch_claimed_job "$pending"
        fi

        # 2) approved 작업 원자적 클레임 (C4)
        local approved delegate_push_only=false
        if runner_is_deploy_delegate; then
            runner_deploy_handoff_sweep || true
            approved=""
            if [[ -f "$RUNNER_DELEGATE_PUSH_ONLY_ENABLE_FILE" ]]; then
                delegate_push_only=true
                approved=$(claim_approved_job "$project_filter" 2>/dev/null) || true
            fi
        else
            approved=$(claim_approved_job "$project_filter" 2>/dev/null) || true
        fi

        if [[ -n "$approved" ]]; then
            # FIX: ASCII RS(0x1e) 구분자 사용
            IFS=$'\x1e' read -r job_id project session_id <<< "$approved"
            if [[ -n "$job_id" && -n "$project" ]]; then
                # 방안A: 백그라운드 병렬 실행
                deploy_job "$job_id" "$project" "$session_id" "$delegate_push_only" &
                _bg_jobs[$!]="${job_id}|${session_id}"
                log "  BG_DEPLOY: job=$job_id pid=$! (parallel)"
            fi
        fi

        # 3) rejected 작업 코드 원복
        local rejected
        if runner_is_deploy_delegate; then
            rejected=""
        else
            rejected=$(claim_rejected_job "$project_filter" 2>/dev/null) || true
        fi

        if [[ -n "$rejected" ]]; then
            IFS=$'\x1e' read -r job_id project session_id <<< "$rejected"
            if [[ -n "$job_id" && -n "$project" ]]; then
                reject_job "$job_id" "$project" "$session_id" &
                _bg_jobs[$!]="${job_id}|${session_id}"
                log "  BG_REJECT: job=$job_id pid=$! (parallel)"
            fi
        fi

        # 4) review_hold dirty 산출물 복구 — 스위퍼가 diff 동일성을 확정한 건만
        local hold_recovery
        hold_recovery=$(claim_review_hold_recovery_job "$project_filter" 2>/dev/null) || true

        if [[ -n "$hold_recovery" ]]; then
            IFS=$'\x1e' read -r job_id project session_id <<< "$hold_recovery"
            if [[ -n "$job_id" && -n "$project" ]]; then
                recover_review_hold_job "$job_id" "$project" "$session_id" &
                _bg_jobs[$!]="${job_id}|${session_id}"
                log "  BG_HOLD_RECOVERY: job=$job_id pid=$! (parallel)"
            fi
        fi

        # 주기적 정리 (STUCK_CHECK_INTERVAL 초마다 — BUG-7: 동적 주기)
        _cycle=$((_cycle + 1))
        if (( _cycle % _stuck_check_cycles == 0 )); then
            _recover_stuck_jobs "$project_filter"
            reclaim_orphan_claims
            _watchdog_check "$project_filter"
            _cleanup_old_artifacts
            _check_runtime_alerts "$project_filter"
            cleanup_blocked_dependencies
        fi

        # P2-2: 적응형 폴링 — 작업 발견 시 즉시 재폴링, 유휴 시에만 대기
        if [[ -n "$pending" || -n "$approved" || -n "$rejected" || -n "$hold_recovery" ]]; then
            sleep 1  # 작업 발견 — 1초 후 즉시 재폴링 (기존 5초 → 80% 지연 감소)
        else
            sleep "$POLL_INTERVAL"
        fi
    done
}

# ── 백그라운드 작업 추적 (방안A: 병렬 실행) ───────────────────────────
declare -A _bg_jobs   # PID -> "job_id|session_id"

_reap_bg_jobs() {
    for _pid in "${!_bg_jobs[@]}"; do
        if ! kill -0 "$_pid" 2>/dev/null; then
            wait "$_pid" 2>/dev/null || true
            _reclaim_finished_worktree "${_bg_jobs[$_pid]%%|*}"
            unset '_bg_jobs[$_pid]'
        fi
    done
}

# ── 시그널 핸들링 ────────────────────────────────────────────────────
_current_job_id=""
_current_session_id=""
# ── 러너 종료 시 작업 마감 정책 (RUNNER-SHUTDOWN-REQUEUE) ───────────
# systemctl restart 등으로 러너가 종료되면 진행 중 작업을 error로 확정하지 않고
# 큐로 되돌려 재시작 후 자동 복구시킨다. 동일 작업이 SHUTDOWN_REQUEUE_MAX회
# 이상 종료에 휘말리면 무한 재큐잉을 막기 위해 error로 확정한다.
SHUTDOWN_REQUEUE_MARK='[RUNNER_SHUTDOWN_REQUEUE]'
SHUTDOWN_REQUEUE_MAX="${SHUTDOWN_REQUEUE_MAX:-2}"

# ── M2 체크포인트 저장 (CKPT-BEGIN) ─────────────────────────────────
# 러너 종료로 재대기하는 작업의 작업 폴더 진행분(추적+미추적 diff)을 pipeline_job_checkpoints 에
# 저장한다. 기준: docs/design/20261104_AADS_러너 재시작 시 작업 이어가기 기획.md 3.1.
# 저장은 부가 기능이다 — 어떤 실패·시간 초과도 재대기 UPDATE 를 막으면 안 되므로 모든 DB·git 작업(이벤트
# 기록 포함)은 _ckpt_bounded 의 시간 상한 안에서만 돌고, 이 블록의 함수는 항상 0 으로 끝난다.
CHECKPOINT_MAX_BYTES="${CHECKPOINT_MAX_BYTES:-2097152}"
CHECKPOINT_SAVE_TIMEOUT="${CHECKPOINT_SAVE_TIMEOUT:-10}"
CHECKPOINT_SAVE_TOTAL_BUDGET="${CHECKPOINT_SAVE_TOTAL_BUDGET:-20}"
CHECKPOINT_EVENT_TIMEOUT="${CHECKPOINT_EVENT_TIMEOUT:-2}"
_CKPT_SPENT_MS=0
_CKPT_LAST_ID=""

_ckpt_now_ms() { echo $(( $(date +%s%N) / 1000000 )); }

# psql -t -A 의 boolean 은 t/f 이지만 ::text 캐스트는 true/false 다 — 둘 다 참으로 읽는다.
_ckpt_is_true() { [[ "${1:-}" == "t" || "${1:-}" == "true" ]]; }

_ckpt_pos_int() { if [[ "${1:-}" =~ ^[0-9]+$ ]]; then printf '%s' "$1"; else printf '%s' "$2"; fi; }

_ckpt_kill_tree() {
    local _p="$1" _c
    for _c in $(pgrep -P "$_p" 2>/dev/null); do _ckpt_kill_tree "$_c"; done
    kill -9 "$_p" 2>/dev/null || true
}

# _ckpt_bounded <밀리초> <출력파일> <함수> [인자...]  — 함수를 하위 셸에서 돌리고 초과하면 프로세스 트리를 죽인다.
# 반환: 0=정상 종료, 124=시간 초과, 그 외=함수 종료코드. 쓴 시간은 _CKPT_SPENT_MS 에 합산한다.
_ckpt_bounded() {
    local _ms="$1" _out="$2" _t0 _deadline _pid _rc=0
    shift 2
    _t0=$(_ckpt_now_ms)
    _deadline=$(( _t0 + _ms ))
    (( _ms > 0 )) || return 124
    ( "$@" ) >"$_out" 2>/dev/null &
    _pid=$!
    while kill -0 "$_pid" 2>/dev/null; do
        if (( $(_ckpt_now_ms) >= _deadline )); then
            _ckpt_kill_tree "$_pid"
            wait "$_pid" 2>/dev/null || true
            _rc=124
            break
        fi
        sleep 0.05
    done
    if (( _rc != 124 )); then
        if wait "$_pid" 2>/dev/null; then _rc=0; else _rc=$?; fi
    fi
    _CKPT_SPENT_MS=$(( _CKPT_SPENT_MS + $(_ckpt_now_ms) - _t0 ))
    return "$_rc"
}

# 저장할 patch 원문 바이트 전체를 검사한다. 바이너리 patch(literal/delta/Binary files)는 해독하지 않고 거부한다 —
# 해독은 끝까지 완전해질 수 없기 때문이다. 값 마스킹도 하지 않는다: 치환한 patch 는 git apply 가 적용할 수 없다.
# stdout: OK | FOUND | BINARY (한 단어). 비정상 종료·다른 출력은 호출자가 검사 실패로 읽는다. findings 에는 패턴 이름과 경로만 쓴다.
_ckpt_scan_py() {
    cat <<'PY'
import fnmatch, json, re, sys

PATS = [(n, re.compile(p.encode())) for n, p in (
    ("google_api_key", r"AIzaSy[a-zA-Z0-9_-]{20,}"),
    ("anthropic_api_key", r"sk-ant-api[a-zA-Z0-9_-]{20,}"),
    ("openai_project_key", r"sk-proj-[a-zA-Z0-9_-]{20,}"),
    ("groq_key", r"gsk_[a-zA-Z0-9]{20,}"),
    ("hex_sk_key", r"sk-[a-f0-9]{28,}"),
    ("slack_bot_token", r"xoxb-[0-9]{10,}-[a-zA-Z0-9]+"),
    ("github_token", r"ghp_[a-zA-Z0-9]{30,}"),
    ("aws_access_key", r"AKIA[0-9A-Z]{16}"),
    ("api_key_assignment", r"API_KEY=[A-Za-z0-9][A-Za-z0-9_-]{15,}"),
    ("anthropic_oauth_token", r"sk-ant-oat[0-9]{2}-[A-Za-z0-9_-]{20,}"),
    ("private_key_block", r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)]
BINARY = [re.compile(x) for x in (
    rb"(?m)^GIT binary patch\r?$",
    rb"(?m)^(?:literal|delta) [0-9]+\r?$",
    rb"(?m)^Binary files .* differ\r?$",
)]
NAME_GLOBS = (".env", ".env.*", "*.pem", "*.key", "id_rsa*", "id_ed25519*", "*credentials*.json", "*.p12")
ESC = {ord("n"): b"\n", ord("t"): b"\t", ord("r"): b"\r", ord("a"): b"\a", ord("b"): b"\b",
       ord("f"): b"\f", ord("v"): b"\v"}
MAX_FINDINGS = 50


def unquote(raw):
    raw = raw.rstrip(b"\t\r")
    if len(raw) >= 2 and raw[:1] == b'"' and raw[-1:] == b'"':
        body, out, i = raw[1:-1], bytearray(), 0
        while i < len(body):
            c = body[i]
            if c == 0x5C and i + 1 < len(body):
                m = re.match(rb"[0-7]{1,3}", body[i + 1:])
                if m:
                    out.append(int(m.group(0), 8) & 255)
                    i += 1 + len(m.group(0))
                else:
                    out += ESC.get(body[i + 1], body[i + 1:i + 2])
                    i += 2
                continue
            out.append(c)
            i += 1
        raw = bytes(out)
    return raw.decode("utf-8", "replace")


def strip_ab(p):
    return p[2:] if p[:2] in ("a/", "b/") else p


def header_paths(sec):
    head = sec.split(b"\n@@", 1)[0]
    found = []
    for line in head.split(b"\n"):
        if line.startswith(b"diff --git "):
            rest = line[11:].rstrip(b"\r")
            if rest[:1] == b'"':
                found += [strip_ab(unquote(t)) for t in re.findall(rb'"(?:[^"\\]|\\.)*"', rest)]
            else:
                n = (len(rest) - 5) // 2
                if n > 0 and rest[:2] == b"a/" and rest[2 + n:5 + n] == b" b/" and rest[2:2 + n] == rest[5 + n:]:
                    found.append(rest[2:2 + n].decode("utf-8", "replace"))
                else:
                    found += [strip_ab(x.decode("utf-8", "replace")) for x in rest.split(b" b/")]
        else:
            for pre in (b"--- ", b"+++ ", b"rename from ", b"rename to ", b"copy from ", b"copy to "):
                if line.startswith(pre):
                    p = unquote(line[len(pre):])
                    if p != "/dev/null":
                        found.append(strip_ab(p) if pre[:1] in b"-+" else p)
    return [p for p in found if p]


def is_secret_name(path):
    base = path.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if base == ".env.example":
        return False
    return any(fnmatch.fnmatchcase(base, g) for g in NAME_GLOBS)


def safe_path(path):
    pb = path.encode("utf-8", "replace")
    for name, rx in PATS:
        if rx.search(pb):
            return "<redacted:%s>" % name
    return path[:160]


patch = open(sys.argv[1], "rb").read()
files = json.load(open(sys.argv[2], encoding="utf-8"))
if not isinstance(files, list) or not all(isinstance(x, str) for x in files):
    sys.exit(3)

starts = [m.start() for m in re.finditer(rb"(?m)^diff --git ", patch)]
bounds = ([0] if not starts or starts[0] > 0 else []) + starts + [len(patch)]
sections = []
for a, b in zip(bounds, bounds[1:]):
    sec = patch[a:b]
    hp = header_paths(sec) if sec.startswith(b"diff --git ") else []
    sections.append((hp, sec))

hits = []


def add(pattern, path):
    item = (pattern, safe_path(path))
    if item not in hits:
        hits.append(item)


for name, rx in PATS:
    if not rx.search(patch):
        continue
    attributed = False
    for hp, sec in sections:
        if rx.search(sec):
            add(name, hp[0] if hp else "(patch)")
            attributed = True
    if not attributed:
        add(name, "(patch)")

names = set(files)
for hp, _ in sections:
    names.update(hp)
for p in sorted(names):
    if is_secret_name(p):
        add("secret_filename", p)

verdict = "FOUND" if hits else "OK"
if not hits:
    for hp, sec in sections:
        if any(rx.search(sec) for rx in BINARY):
            add("binary_patch", hp[0] if hp else "(patch)")
    if not hits and any(rx.search(patch) for rx in BINARY):
        add("binary_patch", "(patch)")
    if hits:
        verdict = "BINARY"

if hits:
    out = {"findings": [{"pattern": n, "path": p} for n, p in hits[:MAX_FINDINGS]],
           "count": len(hits), "truncated": len(hits) > MAX_FINDINGS}
    with open(sys.argv[3], "w", encoding="utf-8") as fh:
        fh.write(json.dumps(out, separators=(",", ":")))
sys.stdout.write(verdict + "\n")
PY
}

# 반환: 0=검사 통과(시크릿·바이너리 없음) 10=시크릿 발견 11=바이너리 patch(검사 불가) 그 외=검사 실패(fail-closed).
# 인자: <patch 파일> <files_json 파일> <findings 출력 파일> <임시 디렉터리>
_ckpt_secret_scan() {
    local patch="$1" files="$2" out="$3" tmpd="$4" verdict gl glrc=0
    verdict=$(python3 -c "$(_ckpt_scan_py)" "$patch" "$files" "$out" 2>/dev/null) || return 3
    case "$verdict" in
        OK) ;;
        FOUND) return 10 ;;
        BINARY) return 11 ;;
        *) return 3 ;;
    esac
    gl="${CHECKPOINT_GITLEAKS_BIN:-gitleaks}"
    if command -v "$gl" >/dev/null 2>&1; then
        ( cd "$tmpd" && timeout "$(_ckpt_pos_int "${CHECKPOINT_GITLEAKS_TIMEOUT:-}" 5)" "$gl" stdin --no-banner --redact \
            --ignore-gitleaks-allow --exit-code 2 <"$patch" >/dev/null 2>&1 ) || glrc=$?
        case "$glrc" in
            0) ;;
            2) printf '%s' '{"findings":[{"pattern":"gitleaks","path":"(patch)"}],"count":1,"truncated":false}' >"$out" || return 3
               return 10 ;;
            *) return 3 ;;
        esac
    fi
    return 0
}

# findings 파일을 그대로(자르지 않고) 검증해 한 줄 JSON 으로 낸다. 형식이 틀리면 실패 — 호출자는 scan 필드를 생략한다.
_ckpt_read_findings() {
    [[ -s "$1" ]] || return 1
    python3 -c 'import json,sys
d=json.load(open(sys.argv[1],encoding="utf-8"))
assert isinstance(d,dict) and isinstance(d.get("findings"),list)
sys.stdout.write(json.dumps(d,separators=(",",":")))' "$1" 2>/dev/null
}

# ── patch 열 암호화 (v1) ──────────────────────────────────────────────
# 채팅 SELECT 도구가 superuser 로 접속해 patch 원문을 읽을 수 있으므로(필터·역할 방식은 우회됨) 내용 자체를 암호화한다.
# 형식: "v1:" + nonce(16) + 암호문 + tag(32).  tag = HMAC-SHA256(mac키, "v1:" + job_id + "\n" + base_sha + "\0" + nonce + 암호문)
#   → 버전·행(job/base)에 묶인 encrypt-then-MAC(변조·행 바꿔치기 모두 복호화 전에 거부).
# 도구 선택: 러너 호스트에서 확인한 것은 python3 표준 라이브러리(hmac/hashlib/secrets: AES 없음)와 openssl 3 CLI 다.
#   `openssl enc` 는 GCM 을 지원하지 않아 AES-256-GCM 은 쓸 수 없으므로 AES-256-CTR(openssl) + HMAC-SHA256(python) 로 한다.
#   키 분리: 마스터 키에서 HMAC 으로 mac키·메시지별 암호화 비밀번호를 따로 파생한다(같은 키를 두 용도로 쓰지 않는다).
#   openssl 의 -K(키 인자)는 ps 에 보이므로 쓰지 않는다. 파생값은 파이프 fd 로 `-pass fd:N` 에 넘긴다(명령줄·환경변수·임시 파일에 없음).
#   마스터 키는 python 이 파일에서 직접 읽는다 — bash 변수·인자·로그에 오지 않는다. 평문 입출력도 파일이다(호출자의 mktemp -d 0700 아래).
# 키 파일: 기본 /root/.config/aads-runner/checkpoint.key (RUNNER_CHECKPOINT_KEY_FILE 로 경로만 변경). 일반 파일·0600·호출자 소유·
#   hex 64자(=32바이트) 가 아니면 쓰지 않는다(fail-closed). 키를 만들거나 커밋하는 코드는 여기에 없다.
# 종료코드: 0=성공  3=키 사용 불가(없음·권한·길이)  그 외=암호/형식 실패.
_ckpt_crypt_py() {
    cat <<'PY'
import hashlib, hmac, os, re, secrets, shutil, stat, subprocess, sys

DEFAULT_KEY = "/root/.config/aads-runner/checkpoint.key"
VER = b"v1:"
NONCE, TAG = 16, 32

def key_or_exit():
    path = os.environ.get("RUNNER_CHECKPOINT_KEY_FILE") or DEFAULT_KEY
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        sys.exit(3)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o600 or st.st_uid != os.geteuid():
            sys.exit(3)
        raw = os.read(fd, 129)
    finally:
        os.close(fd)
    txt = raw.strip()
    if len(raw) > 128 or not re.fullmatch(rb"[0-9a-fA-F]{64}", txt):
        sys.exit(3)
    return bytes.fromhex(txt.decode())

def openssl_ctr(passphrase, data, decrypt):
    exe = shutil.which("openssl")
    if not exe:
        sys.exit(4)
    r, w = os.pipe()
    try:
        os.write(w, passphrase)
        os.close(w)
        cmd = [exe, "enc"] + (["-d"] if decrypt else []) + ["-aes-256-ctr", "-pbkdf2", "-iter", "1",
                                                            "-md", "sha256", "-nosalt", "-pass", "fd:%d" % r]
        p = subprocess.run(cmd, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           pass_fds=(r,), timeout=20)
    finally:
        os.close(r)
    if p.returncode != 0 or len(p.stdout) != len(data):
        sys.exit(4)
    return p.stdout

def derive(master, nonce):
    mac_key = hmac.new(master, b"aads-ckpt-v1|mac", hashlib.sha256).digest()
    enc_pass = hmac.new(master, b"aads-ckpt-v1|enc|" + nonce, hashlib.sha256).hexdigest().encode()
    return mac_key, enc_pass

def tag_of(mac_key, aad, nonce, ct):
    return hmac.new(mac_key, VER + aad + b"\0" + nonce + ct, hashlib.sha256).digest()

def write_private(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)

mode, aad, src, dst = sys.argv[1], sys.argv[2].encode(), sys.argv[3], sys.argv[4]
master = key_or_exit()
with open(src, "rb") as fh:
    blob = fh.read()
if mode == "enc":
    nonce = secrets.token_bytes(NONCE)
    mac_key, enc_pass = derive(master, nonce)
    ct = openssl_ctr(enc_pass, blob, False)
    write_private(dst, VER + nonce + ct + tag_of(mac_key, aad, nonce, ct))
elif mode == "dec":
    if not blob.startswith(VER) or len(blob) < len(VER) + NONCE + TAG:
        sys.exit(4)
    nonce = blob[len(VER):len(VER) + NONCE]
    ct = blob[len(VER) + NONCE:-TAG]
    mac_key, enc_pass = derive(master, nonce)
    if not hmac.compare_digest(blob[-TAG:], tag_of(mac_key, aad, nonce, ct)):
        sys.exit(4)
    write_private(dst, openssl_ctr(enc_pass, ct, True))
else:
    sys.exit(4)
PY
}

# <enc|dec> <job_id> <base_sha> <입력 파일> <출력 파일>.  실패하면 출력 파일을 남기지 않는다. 키·평문은 stdout/stderr 로 내지 않는다.
_ckpt_crypt() {
    local mode="$1" jid="$2" base="$3" src="$4" dst="$5" rc=0
    python3 -c "$(_ckpt_crypt_py)" "$mode" "${jid}"$'\n'"${base}" "$src" "$dst" >/dev/null 2>&1 || rc=$?
    (( rc == 0 )) || rm -f "$dst"
    return "$rc"
}
# ── patch 열 암호화 끝 ────────────────────────────────────────────────

# 하위 셸 안에서 실행. stdout 한 줄: saved|<id>|<files>|<bytes>  또는  skipped|<reason>
_ckpt_build_and_store() {
    local jid="$1" attempt="$2" tmpd="$3"
    local wt="/tmp/aads-wt-${jid}" out base idx patch bytes sha files files_json nfiles scan_rc b64 meta ihash model id
    out=$(db_exec "SELECT to_regclass('public.pipeline_job_checkpoints') IS NOT NULL;" 2>/dev/null | tr -d '[:space:]') \
        || { echo "skipped|db_error"; return 0; }
    _ckpt_is_true "$out" || { echo "skipped|table_missing"; return 0; }
    git -C "$wt" rev-parse --git-dir >/dev/null 2>&1 || { echo "skipped|no_changes"; return 0; }
    base=$(resolve_job_base_sha "$wt")
    [[ "$base" =~ ^[0-9a-f]{40}$ ]] || base=$(git -C "$wt" rev-parse HEAD 2>/dev/null) || base=""
    [[ "$base" =~ ^[0-9a-f]{40}$ ]] || { echo "skipped|no_changes"; return 0; }
    # 실제 작업 폴더의 index 를 건드리지 않도록 복사본에서 git add -A 한다.
    idx="$tmpd/index"; patch="$tmpd/patch"
    cp "$(git -C "$wt" rev-parse --path-format=absolute --git-path index)" "$idx" 2>/dev/null || : >"$idx"
    GIT_INDEX_FILE="$idx" git -C "$wt" add --all -- . >/dev/null 2>&1 || { echo "skipped|db_error"; return 0; }
    # 실패를 삼키지 않는다: git 종료코드를 PIPESTATUS 로 읽고, 비정상이면 저장하지 않는다(head 가 먼저 닫은 SIGPIPE 141 은 too_large 일 때만 정상).
    local -a rcs=()
    GIT_INDEX_FILE="$idx" git -C "$wt" diff --cached --binary --no-renames "$base" -- . "${JOB_DIFF_EXCLUDE_SPECS[@]}" 2>/dev/null \
        | head -c $(( CHECKPOINT_MAX_BYTES + 1 )) >"$patch" && rcs=("${PIPESTATUS[@]}") || rcs=("${PIPESTATUS[@]}")
    bytes=$(wc -c <"$patch" | tr -d '[:space:]')
    [[ "$bytes" =~ ^[0-9]+$ && "${rcs[1]:-1}" == 0 ]] || { echo "skipped|secret_scan_failed"; return 0; }
    [[ "${rcs[0]:-1}" == 0 ]] || { [[ "${rcs[0]}" == 141 ]] && (( bytes > CHECKPOINT_MAX_BYTES )); } || { echo "skipped|secret_scan_failed"; return 0; }
    (( bytes > 0 )) || { echo "skipped|no_changes"; return 0; }
    (( bytes <= CHECKPOINT_MAX_BYTES )) || { echo "skipped|too_large"; return 0; }
    files="$tmpd/files.json"
    GIT_INDEX_FILE="$idx" git -C "$wt" diff --cached --name-only -z --no-renames "$base" -- . "${JOB_DIFF_EXCLUDE_SPECS[@]}" 2>/dev/null \
        | python3 -c 'import sys,json; print(json.dumps([p for p in sys.stdin.buffer.read().decode("utf-8","replace").split("\0") if p]))' >"$files" \
        && rcs=("${PIPESTATUS[@]}") || rcs=("${PIPESTATUS[@]}")
    [[ "${rcs[0]:-1}" == 0 && "${rcs[1]:-1}" == 0 && -s "$files" ]] || { echo "skipped|secret_scan_failed"; return 0; }
    files_json=$(<"$files")
    nfiles=$(python3 -c 'import sys,json; print(len(json.load(open(sys.argv[1],encoding="utf-8"))))' "$files" 2>/dev/null) \
        && [[ "$nfiles" =~ ^[0-9]+$ ]] || { echo "skipped|secret_scan_failed"; return 0; }
    scan_rc=0
    _ckpt_secret_scan "$patch" "$files" "$tmpd/findings.json" "$tmpd" || scan_rc=$?
    if (( scan_rc != 0 )); then
        rm -f "$patch"
        case "$scan_rc" in
            10) echo "skipped|secret_detected" ;;
            11) echo "skipped|secret_unscannable" ;;
            *) echo "skipped|secret_scan_failed" ;;
        esac
        return 0
    fi
    sha=$(sha256sum "$patch" | cut -d' ' -f1)
    # 시크릿·바이너리 검사를 통과한 patch 만 암호화한다. 키 사용 불가·암호화 실패면 저장하지 않는다(fail-closed).
    local enc_rc=0
    _ckpt_crypt enc "$jid" "$base" "$patch" "$tmpd/patch.enc" || enc_rc=$?
    rm -f "$patch"
    if (( enc_rc != 0 )); then
        if (( enc_rc == 3 )); then echo "skipped|key_unavailable"; else echo "skipped|encrypt_failed"; fi
        return 0
    fi
    meta=$(db_exec "SELECT COALESCE(instruction_hash,''), COALESCE(NULLIF(actual_model,''), NULLIF(model,''), '') FROM pipeline_jobs WHERE job_id=$(sql_escape "$jid");" 2>/dev/null) \
        || { echo "skipped|db_error"; return 0; }
    IFS=$'\x1e' read -r ihash model <<< "$meta"
    [[ -n "$ihash" ]] || { echo "skipped|db_error"; return 0; }
    b64=$(base64 -w0 "$tmpd/patch.enc")
    # SQL 은 stdin 으로 넘긴다(db_exec). base64 알파벳은 따옴표 안전하므로 sql_escape 를 거치지 않는다.
    id=$(db_exec "INSERT INTO pipeline_job_checkpoints (job_id, base_sha, patch, patch_sha256, files, bytes, model, attempt, host, instruction_hash)
        VALUES ($(sql_escape "$jid"), '${base}', decode('${b64}','base64'), '${sha}', $(sql_escape "$files_json")::jsonb, ${bytes},
                NULLIF($(sql_escape "$model"),''), ${attempt}, $(sql_escape "$RUNNER_HOSTNAME"), $(sql_escape "$ihash"))
        RETURNING id;" 2>/dev/null | tr -d '[:space:]') || { echo "skipped|db_error"; return 0; }
    [[ "$id" =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] || { echo "skipped|db_error"; return 0; }
    echo "saved|${id}|${nfiles}|${bytes}"
    # 행이 생기는 경로는 위 INSERT 하나뿐이므로 저장 직후 정리하면 cron 없이도 표 크기가 제한된다.
    # saved 줄을 먼저 내보낸 뒤 돌리므로 정리가 느리거나 실패해도(시간 초과 포함) 저장 결과는 유지된다.
    db_exec "SELECT aads_pipeline_job_checkpoints_purge_terminal(), aads_pipeline_job_checkpoints_prune(interval '7 days');" >/dev/null 2>&1 \
        || log "  checkpoint 정리 실패(무시) job=$jid"
    return 0
}

# 이벤트 기록(record_runner_event)도 DB 를 쓰므로 같은 예산 안에서 상한을 두고 돌린다.
_ckpt_record_event() {
    local jid="$1" etype="$2" meta="$3" remain_ms ev_secs tmpf
    remain_ms=$(( $(_ckpt_pos_int "$CHECKPOINT_SAVE_TOTAL_BUDGET" 20) * 1000 - _CKPT_SPENT_MS ))
    if [[ -n "${_CKPT_EVENT_REMAIN_MS:-}" ]] && (( remain_ms > _CKPT_EVENT_REMAIN_MS )); then
        remain_ms=$_CKPT_EVENT_REMAIN_MS
    fi
    if (( remain_ms <= 0 )); then
        log "  checkpoint event $etype 생략(예산 소진) job=$jid $meta"
        return 0
    fi
    ev_secs=$(( $(_ckpt_pos_int "$CHECKPOINT_EVENT_TIMEOUT" 2) * 1000 ))
    if (( ev_secs > remain_ms )); then ev_secs=$remain_ms; fi
    tmpf=$(mktemp 2>/dev/null) || return 0
    _ckpt_bounded "$ev_secs" "$tmpf" record_runner_event "$jid" "$etype" "" "" "" "" "" "" "$meta" || true
    rm -f "$tmpf"
    return 0
}

# 저장 시도. 항상 0. 성공하면 _CKPT_LAST_ID 에 id, 아니면 빈 문자열. 호출 전 attempt(재대기 횟수+1)를 넘긴다.
_shutdown_save_checkpoint() {
    local jid="$1" attempt="${2:-1}" total_ms job_secs remain_ms tmpd res rc=0 kind="" a="" b="" c="" scan_json="" skip_meta
    local _CKPT_EVENT_REMAIN_MS _ckpt_job_start
    _ckpt_job_start=$(_ckpt_now_ms)
    _CKPT_LAST_ID=""
    total_ms=$(( $(_ckpt_pos_int "$CHECKPOINT_SAVE_TOTAL_BUDGET" 20) * 1000 ))
    job_secs=$(( $(_ckpt_pos_int "$CHECKPOINT_SAVE_TIMEOUT" 10) * 1000 ))
    remain_ms=$(( total_ms - _CKPT_SPENT_MS ))
    if (( remain_ms <= 0 )); then
        log "  checkpoint 건너뜀(합계 예산 소진) job=$jid"
        return 0
    fi
    if (( job_secs > remain_ms )); then job_secs=$remain_ms; fi
    tmpd=$(mktemp -d 2>/dev/null) || return 0
    _ckpt_bounded "$job_secs" "$tmpd/result" _ckpt_build_and_store "$jid" "$attempt" "$tmpd" || rc=$?
    res=""
    # 저장 뒤 정리 단계에서 시간 초과가 나도 saved 줄이 이미 있으면 저장 결과를 유지한다.
    if (( rc == 124 )) && [[ "$(head -n1 "$tmpd/result" 2>/dev/null)" != saved\|* ]]; then res="skipped|timeout"; fi
    if [[ -z "$res" ]]; then res=$(head -n1 "$tmpd/result" 2>/dev/null) || res=""; fi
    # findings 는 자르지 않고 통째로 읽는다(스캐너가 항목 수·경로 길이를 스스로 제한한다). 읽기 실패면 scan 필드만 생략한다.
    if [[ "$res" == skipped\|secret_detected || "$res" == skipped\|secret_unscannable ]]; then
        scan_json=$(_ckpt_read_findings "$tmpd/findings.json") || scan_json=""
    fi
    rm -rf "$tmpd"
    _CKPT_EVENT_REMAIN_MS=$(( job_secs - $(_ckpt_now_ms) + _ckpt_job_start ))
    IFS='|' read -r kind a b c <<< "$res"
    if [[ "$kind" == "saved" && -n "$a" ]]; then
        _CKPT_LAST_ID="$a"
        log "  checkpoint 저장 job=$jid id=$a files=$b bytes=$c"
        _ckpt_record_event "$jid" "checkpoint_saved" "{\"checkpoint_id\":\"$a\",\"files\":${b:-0},\"bytes\":${c:-0}}"
    else
        [[ "$kind" == "skipped" && "$a" =~ ^(no_changes|too_large|timeout|table_missing|db_error|secret_detected|secret_unscannable|secret_scan_failed|key_unavailable|encrypt_failed)$ ]] || a="db_error"
        log "  checkpoint 건너뜀 job=$jid reason=$a"
        skip_meta="{\"reason\":\"$a\"}"
        [[ -z "$scan_json" ]] || skip_meta="{\"reason\":\"$a\",\"scan\":${scan_json}}"
        _ckpt_record_event "$jid" "checkpoint_skipped" "$skip_meta"
    fi
    return 0
}
# ── M2 체크포인트 저장 (CKPT-END) ───────────────────────────────────

# RUNNER_RESTART_REQUEUE_APPLIED
_shutdown_finalize_job() {
    local _jid="$1" _sid="${2:-}" _quiet="${3:-}"
    [[ -z "$_jid" ]] && return 0
    _reap_job_test_containers "$_jid" || true
    # 배포 락 대기 중 종료된 작업은 코딩을 다시 돌리지 않고 승인 상태로 되돌린다 —
    # approved 클레임이 배포만 다시 시도한다 (AADS-LLM-M6-DEPLOY-REGRESSION-GUARD).
    db_update "UPDATE pipeline_jobs SET status='approved', phase='approved', updated_at=NOW()
               WHERE job_id=$(sql_escape "$_jid") AND status='queued' AND phase='${DEPLOY_LOCK_WAIT_PHASE}';" || true
    local _marks _hit
    if _marks=$(db_exec "SELECT (length(COALESCE(review_feedback,'')) - length(replace(COALESCE(review_feedback,''), $(sql_escape "$SHUTDOWN_REQUEUE_MARK"), ''))) / ${#SHUTDOWN_REQUEUE_MARK} FROM pipeline_jobs WHERE job_id=$(sql_escape "$_jid") AND status IN ('running','claimed') $(runner_own_jobs_sql);" 2>/dev/null); then
        if [[ -z "$_marks" ]]; then
            log "  Shutdown skipped $_jid (not owned or no longer running)"
            return 0
        fi
    else
        # 조회 장애는 소유권 불일치가 아니다. 조건부 UPDATE를 시도한다.
        log "  Shutdown ownership lookup failed for $_jid; attempting fenced update"
        # 한도 계산도 UPDATE 안에서 수행해 일시적 조회 실패가 재시도 한도를 우회하지 않게 한다.
        local _over_limit="((length(COALESCE(review_feedback,'')) - length(replace(COALESCE(review_feedback,''), $(sql_escape "$SHUTDOWN_REQUEUE_MARK"), ''))) / ${#SHUTDOWN_REQUEUE_MARK} >= ${SHUTDOWN_REQUEUE_MAX})"
        _hit=$(db_exec "UPDATE pipeline_jobs SET
            status=CASE WHEN ${_over_limit} THEN 'error' ELSE 'queued' END,
            phase=CASE WHEN ${_over_limit} THEN 'error' ELSE 'queued' END,
            runner_pid=NULL, started_at=CASE WHEN ${_over_limit} THEN started_at ELSE NULL END,
            completed_at=CASE WHEN ${_over_limit} THEN NOW() ELSE NULL END,
            error_detail=CASE WHEN ${_over_limit} THEN 'runner_shutdown' ELSE NULL END,
            review_feedback=COALESCE(review_feedback,'') || CASE WHEN ${_over_limit}
                THEN E'\n[Runner 종료로 중단] 자동 재큐잉 한도 초과'
                ELSE E'\n${SHUTDOWN_REQUEUE_MARK} 러너 종료로 중단되어 자동 재큐잉' END,
            updated_at=NOW() WHERE job_id=$(sql_escape "$_jid") AND status IN ('running','claimed') $(runner_own_jobs_sql)
            RETURNING status;" 2>/dev/null) || { log "  Shutdown update failed for $_jid"; return 0; }
        case "$_hit" in
            error)
                record_runner_event "$_jid" "job_terminal" "error" "error" "" "" "" "" "{\"error_detail\":\"runner_shutdown\"}"
                log "  Marked $_jid as error (runner shutdown, requeue limit ${SHUTDOWN_REQUEUE_MAX})"
                [[ "$_quiet" == "quiet" ]] || post_to_chat "$_sid" "🔴 [Pipeline Runner] 러너 종료로 작업 중단(자동 재큐잉 한도 초과): $_jid"
                _notify_ai "$_jid" ;;
            queued)
                record_runner_event "$_jid" "job_requeued" "queued" "queued" "" "" "" "" "{\"error_detail\":\"runner_shutdown_requeued\"}"
                log "  Requeued $_jid (runner shutdown)"
                [[ "$_quiet" == "quiet" ]] || post_to_chat "$_sid" "🔄 [Pipeline Runner] 러너 종료로 중단 → 자동 재큐잉: $_jid" ;;
            *) log "  Shutdown skipped $_jid (not owned or no longer running)" ;;
        esac
        return 0
    fi
    _marks="${_marks//[[:space:]]/}"
    [[ "$_marks" =~ ^[0-9]+$ ]] || _marks=0
    if (( _marks >= SHUTDOWN_REQUEUE_MAX )); then
        _hit=$(db_exec "UPDATE pipeline_jobs SET status='error', phase='error', runner_pid=NULL,
                   error_detail='runner_shutdown',
                   review_feedback=COALESCE(review_feedback,'') || E'\n[Runner 종료로 중단] 자동 재큐잉 한도 초과',
                   completed_at=NOW(), updated_at=NOW() WHERE job_id=$(sql_escape "$_jid") AND status IN ('running','claimed') $(runner_own_jobs_sql) RETURNING job_id;" 2>/dev/null) || { log "  Shutdown update failed for $_jid"; return 0; }
        [[ -n "$_hit" ]] || { log "  Shutdown skipped $_jid (not owned or no longer running)"; return 0; }
        record_runner_event "$_jid" "job_terminal" "error" "error" "" "" "" "" "{\"error_detail\":\"runner_shutdown\"}"
        log "  Marked $_jid as error (runner shutdown, requeue limit ${SHUTDOWN_REQUEUE_MAX})"
        [[ "$_quiet" == "quiet" ]] || post_to_chat "$_sid" "🔴 [Pipeline Runner] 러너 종료로 작업 중단(자동 재큐잉 한도 초과): $_jid"
        _notify_ai "$_jid"
        return 0
    fi
    # 재대기 직전 작업 폴더 진행분을 저장한다(실패·시간 초과여도 재대기는 그대로 진행).
    # 조회에 성공한 소유 작업만 체크포인트를 저장한다.
    _CKPT_LAST_ID=""
    _shutdown_save_checkpoint "$_jid" "$(( _marks + 1 ))" || true
    local _ckpt_note=""
    [[ -n "$_CKPT_LAST_ID" ]] && _ckpt_note=" checkpoint=${_CKPT_LAST_ID}"
    _hit=$(db_exec "UPDATE pipeline_jobs SET status='queued', phase='queued', runner_pid=NULL,
               started_at=NULL, completed_at=NULL, error_detail=NULL,
               review_feedback=COALESCE(review_feedback,'') || E'\n${SHUTDOWN_REQUEUE_MARK}${_ckpt_note} 러너 종료로 중단되어 자동 재큐잉',
               updated_at=NOW() WHERE job_id=$(sql_escape "$_jid") AND status IN ('running','claimed') $(runner_own_jobs_sql) RETURNING job_id;" 2>/dev/null) || { log "  Shutdown update failed for $_jid"; return 0; }
    [[ -n "$_hit" ]] || { log "  Shutdown skipped $_jid (not owned or no longer running)"; return 0; }
    record_runner_event "$_jid" "job_requeued" "queued" "queued" "" "" "" "" "{\"error_detail\":\"runner_shutdown_requeued\"}"
    log "  Requeued $_jid (runner shutdown)"
    [[ "$_quiet" == "quiet" ]] || post_to_chat "$_sid" "🔄 [Pipeline Runner] 러너 종료로 중단 → 자동 재큐잉: $_jid"
}

cleanup() {
    log "═══ Pipeline Runner v2.1 종료 ═══"
    # 방안A: 모든 백그라운드 작업 정리
    for _pid in "${!_bg_jobs[@]}"; do
        IFS='|' read -r _jid _sid <<< "${_bg_jobs[$_pid]}"
        kill "$_pid" 2>/dev/null || true
        wait "$_pid" 2>/dev/null || true
        _shutdown_finalize_job "$_jid" "$_sid"
    done
    # 레거시 호환: 단일 작업 추적
    if [[ -n "$_current_job_id" ]] && ! printf '%s\n' "${_bg_jobs[@]}" | grep -q "$_current_job_id"; then
        _shutdown_finalize_job "$_current_job_id" "$_current_session_id"
    fi
    exit 0
}

trap cleanup SIGTERM SIGINT

main "$@"
