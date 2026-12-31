#!/usr/bin/env python3
"""원격 main 에 이미 들어간 push 전용 approved 작업 1건을 정규 종료한다. 기본은 점검만, --apply 때만 기록.

git push·배포·러너 재시작·채팅 전송을 하지 않는다. DB 접속은 러너와 같은 환경변수
(DB_MODE, PG_CONTAINER, PGHOST, PGPORT, PGUSER, PGDATABASE, PGPASSWORD)를 쓴다.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import unicodedata
from pathlib import Path

EXIT_OK = 0
EXIT_UNEXPECTED = 1
EXIT_ARGS = 2
EXIT_STATE = 3
EXIT_REPO = 4
EXIT_DB = 5
EXIT_TERMINAL_EVENTS = 6
EXIT_HANDOVER = 7

TOOL_NAME = "runner_finalize_pushed_job.py"
FINAL_PHASE = "push_only_by_directive"
PROJECTS = ("AADS", "KIS", "GO100", "SF", "NTV2", "ACCT")

# pipeline-runner.sh 의 복사본. 원본과의 일치는 tests/unit/test_runner_finalize_pushed_job.py 가 검사한다.
DEPLOY_ONLY_HEADER_SQL = r"array_to_string((string_to_array(p.instruction, chr(10)))[1:20], chr(10)) ~ '(^|\n)[[:space:]]*DEPLOY_ONLY[[:space:]]*:[[:space:]]*true\y'"
PUSH_ONLY_VALUE_END_SQL = r"[[:blank:]]*(\(.*\))?[[:blank:]]*\r?$"
PUSH_ONLY_HEADER_SQL = (
    r"array_to_string((string_to_array(p.instruction, chr(10)))[1:20], chr(10)) ~ "
    r"'(?n)^[[:blank:]]*(PUSH_ONLY[[:blank:]]*:[[:blank:]]*true|DEPLOY_POLICY[[:blank:]]*:[[:blank:]]*push_only)"
    + PUSH_ONLY_VALUE_END_SQL + "'"
)
DEPLOY_STOP_HEADER_SQL = (
    r"array_to_string((string_to_array(p.instruction, chr(10)))[1:20], chr(10)) ~ "
    r"'(?n)^[[:blank:]]*(NO_AUTO_DEPLOY|STOP_AT_AWAITING_APPROVAL)([[:blank:]]*:[[:blank:]]*true)?"
    + PUSH_ONLY_VALUE_END_SQL + "'"
)
# 첫 줄만 사용한다. 식별자는 문자열로 비교해 정규식 메타문자가 해석되지 않는다.
CARD_TITLE_SQL = "rtrim(split_part(COALESCE(a.action_summary, ''), chr(10), 1), chr(13))"
CARD_JOB_SQL = (
    f"EXISTS (SELECT 1 FROM generate_series(1, length({CARD_TITLE_SQL})) n "
    f"WHERE substr({CARD_TITLE_SQL}, n, length(p.job_id)) = p.job_id "
    f"AND (n = 1 OR substr({CARD_TITLE_SQL}, n-1, 1) !~ '[A-Za-z0-9_-]') "
    f"AND substr({CARD_TITLE_SQL}, n+length(p.job_id), 1) !~ '[A-Za-z0-9_-]')"
)
CARD_SHA_SQL = (
    f"EXISTS (SELECT 1 FROM generate_series(1, length({CARD_TITLE_SQL})) n "
    f"CROSS JOIN LATERAL (SELECT substring(substr({CARD_TITLE_SQL}, n) from '^[0-9A-Fa-f]+') AS token) t "
    f"WHERE (n = 1 OR substr({CARD_TITLE_SQL}, n-1, 1) !~ '[0-9A-Fa-f]') "
    "AND length(t.token) BETWEEN 9 AND 40 AND lower(t.token) = left(:'sha', length(t.token)))"
)
CARD_REFERENCE_SQL = f"({CARD_JOB_SQL} AND {CARD_SHA_SQL})"
CARD_OWNER_SQL = ("a.decided_by IS NOT NULL AND a.decided_by <> '' "
                  "AND a.decided_by !~ '^(policy|manager|system):' "
                  "AND EXISTS (SELECT 1 FROM tenant_memberships m WHERE m.tenant_id = a.tenant_id "
                  "AND m.user_id = a.decided_by AND m.role = 'owner' AND m.status = 'active' "
                  "AND m.deleted_at IS NULL)")
CARD_NEGATIVE_SQL = (f"{CARD_TITLE_SQL} ~* "
                     "'(미(push|푸시|병합|merge)|(push|푸시|병합|merge)(은|는|을|를)?[[:space:]]*(없음|없이|않|안[[:space:]]*함|금지|보류|제외|하지))'")
CARD_VERB_SQL = f"{CARD_TITLE_SQL} ~* '(push|푸시|병합|merge)'"
CARD_VALID_SQL = (f"a.decision = 'approved' AND a.decided_at IS NOT NULL "
                  f"AND {CARD_OWNER_SQL} AND a.action_type = 'next_step' AND {CARD_REFERENCE_SQL} "
                  f"AND {CARD_VERB_SQL} AND NOT ({CARD_NEGATIVE_SQL})")
APPROVAL_SQL = (
    "EXISTS (SELECT 1 FROM agent_permission_requests a WHERE a.id = NULLIF(:'push_approval', '')::uuid "
    f"AND a.tenant_id = p.tenant_id AND {CARD_VALID_SQL})"
)
CARD_INFO_SQL = (
    "(SELECT json_build_object('decision', a.decision, 'decided', a.decided_at IS NOT NULL, "
    "'action_type', a.action_type, "
    f"'owner', {CARD_OWNER_SQL}, 'reference', {CARD_REFERENCE_SQL}, 'verb', {CARD_VERB_SQL}, "
    f"'negative', {CARD_NEGATIVE_SQL}, "
    f"'title', {CARD_TITLE_SQL}, 'decided_kst', to_char(a.decided_at AT TIME ZONE 'Asia/Seoul', 'YYYY-MM-DD HH24:MI:SS') "
    ") FROM agent_permission_requests a WHERE a.id = NULLIF(:'push_approval', '')::uuid AND a.tenant_id = p.tenant_id)"
)
DEPLOY_REQUEST_SQL = r"p.instruction !~* '(^|\n)[[:blank:]]*(DEPLOY|BUILD|RESTART)(_ONLY|_REQUIRED)?[[:blank:]]*:[[:blank:]]*(true|yes|on|1)\y'"
RELEASE_SCOPE_SQL = r"regexp_replace(p.instruction, '(?n)^[[:blank:]]*GO100_RELEASE_TRADING_UNITS: none[[:blank:]]*\r?$', '', 'g') !~* '(^|\n)[[:blank:]]*(GO100_RELEASE_SCOPE|GO100_RELEASE_TRADING_UNITS)[[:blank:]]*:'"
PUSH_ONLY_CONFLICT_SQL = (
    r"p.instruction !~* '(?n)^[[:blank:]]*PUSH_ONLY[[:blank:]]*:(?![[:blank:]]*true"
    + PUSH_ONLY_VALUE_END_SQL + ")'"
)
POLICY_CONFLICT_SQL = (
    r"p.instruction !~* '(?n)^[[:blank:]]*(DEPLOY|RELEASE)_POLICY[[:blank:]]*:(?![[:blank:]]*push_only"
    + PUSH_ONLY_VALUE_END_SQL + ")'"
)

PROJECT_WORKDIR = {
    "AADS": "/root/aads/aads-server",
    "KIS": "/root/webapp",
    "GO100": "/root/kis-autotrade-v4",
    "SF": "/data/shortflow",
    "NTV2": "/srv/newtalk-v2",
    "ACCT": os.environ.get("AADS_ACCT_REPO_DIR", ""),
}
AADS_DASHBOARD_WORKDIR = os.environ.get("AADS_DASHBOARD_WORKDIR") or "/root/aads/aads-dashboard"

# (결과 키, 참이어야 통과인 SQL, 거부 사유)
CONDITIONS = (
    ("push_only", f"({PUSH_ONLY_HEADER_SQL})", "지시서 앞 20줄에 push 전용 선언이 없음"),
    ("not_deploy_only", f"NOT ({DEPLOY_ONLY_HEADER_SQL})", "DEPLOY_ONLY 선언이 있음"),
    ("no_deploy_request", DEPLOY_REQUEST_SQL, "배포·빌드·재시작 요구 선언이 있음"),
    ("no_release_scope", RELEASE_SCOPE_SQL, "GO100 릴리스 범위 또는 허용되지 않은 매매 유닛 선언이 있음"),
    ("no_push_only_conflict", PUSH_ONLY_CONFLICT_SQL, "PUSH_ONLY 값이 true 가 아닌 선언이 있음"),
    ("no_policy_conflict", POLICY_CONFLICT_SQL, "DEPLOY_POLICY/RELEASE_POLICY 가 push_only 가 아닌 선언이 있음"),
)

_TERMINAL_COUNT_SQL = (
    "(SELECT count(*) FROM pipeline_runner_events e "
    "WHERE e.job_id = p.job_id AND e.event_type = 'job_terminal')"
)

READ_SQL = (
    "SELECT json_build_object("
    "'project', p.project, 'status', p.status, 'phase', p.phase, 'commit_hash', p.commit_hash, "
    "'instruction', COALESCE(p.instruction, ''), 'instruction_md5', md5(COALESCE(p.instruction, '')), "
    + "".join(f"'{key}', COALESCE(({sql}), false), " for key, sql, _ in CONDITIONS)
    + f"'deploy_stop', COALESCE(({DEPLOY_STOP_HEADER_SQL}), false), 'push_approval_valid', {APPROVAL_SQL}, 'approval_card', {CARD_INFO_SQL}, "
    + "'queued_dependents', COALESCE((SELECT json_agg(d.job_id ORDER BY d.job_id) FROM pipeline_jobs d "
    "WHERE d.status = 'queued' AND d.depends_on = p.job_id), '[]'::json), "
    + f"'terminal_events', {_TERMINAL_COUNT_SQL}, "
    "'handover_done', EXISTS(SELECT 1 FROM project_handover_entries h "
    "WHERE h.tenant_id = p.tenant_id AND h.entry_key = 'runner:' || p.job_id "
    "AND h.metadata->>'stage' = 'done'))::text "
    "FROM pipeline_jobs p WHERE p.job_id = :'job_id';\n"
)

# FOR UPDATE 를 별도 문장으로 먼저 잡아야 다음 문장의 스냅샷이 선행 프로세스의 커밋을 본다.
FINALIZE_SQL = (
    """BEGIN;
SET LOCAL lock_timeout = '30s';
SET LOCAL statement_timeout = '60s';
SELECT job_id FROM pipeline_jobs WHERE job_id = :'job_id' FOR UPDATE;
WITH target AS (
    UPDATE pipeline_jobs p
       SET status = 'done', phase = 'push_only_by_directive',
           completed_at = NOW(), updated_at = NOW(), deployed_at = NULL
     WHERE p.job_id = :'job_id' AND p.project = :'project' AND p.project <> 'KIS'
       AND p.status = 'approved' AND p.commit_hash = :'sha'
       AND md5(p.instruction) = :'instruction_md5'
"""
    + "".join(f"       AND {sql}\n" for _, sql, _ in CONDITIONS[1:])
    + f"       AND ((:'basis' = 'push_only_declaration' AND ({PUSH_ONLY_HEADER_SQL}) AND :'push_approval' = '')\n"
    + f"         OR (:'basis' = 'deploy_stop_declaration' AND NOT ({PUSH_ONLY_HEADER_SQL}) AND ({DEPLOY_STOP_HEADER_SQL}) AND {APPROVAL_SQL}))\n"
    + f"       AND {_TERMINAL_COUNT_SQL} = 0\n"
    + """ RETURNING p.*
), event AS (
    INSERT INTO pipeline_runner_events
        (job_id, tenant_id, project, event_type, status, phase, model, actual_model, size, metadata)
    SELECT job_id, tenant_id, project, 'job_terminal', status, phase,
           NULLIF(model, ''), NULLIF(actual_model, ''), NULLIF(size, ''),
           jsonb_build_object('reason', 'deploy_forbidden_by_instruction',
                              'approved_sha', :'sha'::text,
                              'verified_remote_main_sha', :'remote_sha'::text,
                              'tool', :'tool'::text,
                              'finalize_basis', :'basis'::text, 'deployed', false)
             || CASE WHEN :'basis' = 'deploy_stop_declaration'
                     THEN jsonb_build_object('push_approval_card', :'push_approval'::text) ELSE '{}'::jsonb END
      FROM target
    RETURNING id
)
SELECT (SELECT count(*) FROM target) = 1 AND (SELECT count(*) FROM event) = 1 AS finalized \\gset
\\if :finalized
COMMIT;
\\echo FINALIZED
\\else
ROLLBACK;
\\echo UNCHANGED
\\endif
"""
)

# runner_handover_record 의 payload 와 같은 모양.
HANDOVER_PAYLOAD_SQL = """SELECT json_build_object('tenant_id', tenant_id, 'project', project, 'job_id', job_id,
  'stage', 'done'::text,
  'job', json_build_object('instruction', left(COALESCE(instruction,''), 4000),
      'commit_hash', commit_hash, 'status', status,
      'review_verdict', review_verdict, 'review_score', review_score,
      'result_output', left(COALESCE(result_output,''), 6000),
      'changed_files', COALESCE(actual_changed_files, '[]'::jsonb)))::text
FROM pipeline_jobs
WHERE job_id = :'job_id' AND status = 'done' AND phase = 'push_only_by_directive' AND commit_hash = :'sha';
"""


class Refused(Exception):
    def __init__(self, code: int, reason: str):
        super().__init__(reason)
        self.code = code
        self.reason = reason


class _Once(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            parser.error(f"{option_string} 는 한 번만 지정한다 (작업 1건 전용)")
        setattr(namespace, self.dest, values)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Refused(EXIT_ARGS, f"인자 오류: {message}")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = _Parser(description=__doc__.splitlines()[0], allow_abbrev=False)
    for name in ("--project", "--job-id", "--approved-sha", "--repo"):
        parser.add_argument(name, required=True, action=_Once)
    parser.add_argument("--apply", action="store_true", help="실제로 기록한다 (기본은 점검만)")
    parser.add_argument("--push-approval", action=_Once, help="main 반영 승인 카드 UUID")
    args = parser.parse_args(argv)
    if args.project not in PROJECTS:
        raise Refused(EXIT_ARGS, f"인자 오류: --project 는 {', '.join(PROJECTS)} 중 하나")
    if args.project == "KIS":
        raise Refused(EXIT_ARGS, "인자 오류: KIS 는 이 도구의 대상이 아님")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", args.job_id):
        raise Refused(EXIT_ARGS, "인자 오류: --job-id 는 작업 ID 1개 (영숫자, _, -)")
    if not re.fullmatch(r"[0-9a-f]{40}", args.approved_sha):
        raise Refused(EXIT_ARGS, "인자 오류: --approved-sha 는 소문자 16진수 40자리")
    if args.push_approval is not None and not re.fullmatch(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}", args.push_approval):
        raise Refused(EXIT_ARGS, "인자 오류: --push-approval 은 전체 UUID")
    if not args.repo or not os.path.isdir(args.repo):
        raise Refused(EXIT_ARGS, "인자 오류: --repo 는 존재하는 디렉터리")
    return args


def db_mode() -> str:
    mode = os.environ.get("DB_MODE") or "auto"
    if mode != "auto":
        return mode
    container = os.environ.get("PG_CONTAINER") or "aads-postgres"
    try:
        out = subprocess.run(["docker", "ps", "--format", "{{.Names}}"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return "psql"
    return "docker" if out.returncode == 0 and container in out.stdout else "psql"


def _pg_env() -> dict[str, str]:
    env = dict(os.environ)
    for key, default in (("PGHOST", "localhost"), ("PGPORT", "5433"), ("PGUSER", "aads"), ("PGDATABASE", "aads")):
        env[key] = env.get(key) or default
    return env


def run_psql(sql: str, variables: dict[str, str]) -> str:
    """SQL 은 stdin, 값은 psql 변수(:'name')로만 넘긴다. 접속 정보가 섞일 수 있는 stderr 는 출력하지 않는다."""
    env = _pg_env()
    flags = ["-X", "-q", "-t", "-A", "-P", "footer=off", "-v", "ON_ERROR_STOP=1"]
    for name, value in variables.items():
        flags += ["-v", f"{name}={value}"]
    if db_mode() == "docker":
        cmd = ["docker", "exec", "-i", os.environ.get("PG_CONTAINER") or "aads-postgres",
               "psql", "-U", env["PGUSER"], "-d", env["PGDATABASE"], *flags]
    else:
        cmd = ["psql", "-w", "-h", env["PGHOST"], "-p", env["PGPORT"], "-U", env["PGUSER"],
               "-d", env["PGDATABASE"], *flags]
    try:
        out = subprocess.run(cmd, input=sql, capture_output=True, text=True, env=env, timeout=90)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refused(EXIT_DB, f"DB 호출 실패: {type(exc).__name__}") from None
    if out.returncode != 0:
        detail = next((ln[ln.index("ERROR:"):][:200] for ln in out.stderr.splitlines() if "ERROR:" in ln), "")
        raise Refused(EXIT_DB, f"DB 호출 실패: psql exit={out.returncode} {detail}".rstrip())
    return out.stdout


def _last_line(text: str) -> str:
    lines = [ln for ln in text.split("\n") if ln.strip()]
    return lines[-1] if lines else ""


def aads_target(instruction: str) -> str | None:
    """pipeline-runner.sh 의 aads_instruction_target 과 같은 판정. 거부 대상이면 None."""
    space = " \t\r\f\v"
    targets = []
    for line in instruction.split("\n"):
        match = re.match(r"[ \t\r\f\v]*TARGET[ \t\r\f\v]*:", line)
        if match:
            targets.append(line[match.end():].strip(space))
    known = {"/root/aads/aads-server": "backend", "/root/aads/aads-dashboard": "dashboard"}
    if len(targets) > 1 or any(t not in known for t in targets):
        return None
    return known[targets[0]] if targets else "backend"


def expected_workdir(project: str, instruction: str) -> str:
    if project == "AADS":
        target = aads_target(instruction)
        if target is None:
            raise Refused(EXIT_REPO, "지시서의 TARGET 선언이 모호해 대상 저장소를 정할 수 없음")
        if target == "dashboard":
            return AADS_DASHBOARD_WORKDIR
    return PROJECT_WORKDIR.get(project, "")


def _git(repo: str, *args: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in {
        "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_NAMESPACE",
        "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    }}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1")
    try:
        return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, env=env, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refused(EXIT_REPO, f"git 실행 실패: {type(exc).__name__}") from None


def _origin_identity(repo: str) -> str:
    out = _git(repo, "remote", "get-url", "origin")
    url = out.stdout.strip()
    if out.returncode != 0 or not url:
        return ""
    url = re.sub(r"^([a-z+]+://)[^/@]*@", r"\1", url).rstrip("/")
    return url[:-4] if url.endswith(".git") else url


def verify_remote_contains(repo: str, sha: str, project: str, instruction: str) -> str:
    """--repo 가 프로젝트 저장소이고 승인 SHA 가 원격 main 에 있는지 확인해 원격 main SHA 를 돌려준다."""
    canonical = expected_workdir(project, instruction)
    expected = _origin_identity(canonical) if canonical and os.path.isdir(canonical) else ""
    if not expected:
        raise Refused(EXIT_REPO, f"{project} 기준 저장소의 origin 을 확인할 수 없음")
    if _origin_identity(repo) != expected:
        raise Refused(EXIT_REPO, f"--repo 의 origin 이 {project} 저장소가 아님")

    listed = _git(repo, "ls-remote", "origin", "refs/heads/main")
    fields = listed.stdout.split()
    remote_sha = fields[0] if listed.returncode == 0 and fields else ""
    if not re.fullmatch(r"[0-9a-f]{40}", remote_sha):
        raise Refused(EXIT_REPO, "원격 main 조회 실패")
    present = ("cat-file", "-e", f"{remote_sha}^{{commit}}")
    if _git(repo, *present).returncode != 0:
        _git(repo, "fetch", "--quiet", "--no-tags", "origin", "refs/heads/main")
    if _git(repo, *present).returncode != 0:
        raise Refused(EXIT_REPO, "원격 main 커밋을 가져오지 못함")
    if _git(repo, "merge-base", "--is-ancestor", sha, remote_sha).returncode != 0:
        raise Refused(EXIT_REPO, "승인 SHA 가 원격 main 에 포함되어 있지 않음")
    return remote_sha


def read_job(args: argparse.Namespace) -> dict:
    line = _last_line(run_psql(READ_SQL, {"job_id": args.job_id, "sha": args.approved_sha,
                                          "push_approval": args.push_approval or ""}))
    if not line:
        raise Refused(EXIT_STATE, "작업 행이 없음")
    try:
        return json.loads(line)
    except ValueError:
        raise Refused(EXIT_DB, "DB 응답을 해석할 수 없음") from None


def classify(job: dict, args: argparse.Namespace) -> str:
    """'approved'(종료 대상) 또는 'finalized'(이미 종료). 그 외에는 거부."""
    if job["project"] != args.project:
        raise Refused(EXIT_STATE, "project 불일치")
    if job["commit_hash"] != args.approved_sha:
        raise Refused(EXIT_STATE, "commit_hash 가 승인 SHA 와 다름")
    if job["push_only"] and args.push_approval:
        raise Refused(EXIT_ARGS, "인자 오류: push 전용 선언에는 --push-approval 을 지정할 수 없음")
    if job["status"] == "done" and job["phase"] == FINAL_PHASE:
        if job["terminal_events"] != 1:
            raise Refused(EXIT_TERMINAL_EVENTS,
                          f"done 인데 job_terminal 이 {job['terminal_events']}건 — 고치지 않음")
        return "finalized"
    if job["status"] != "approved":
        raise Refused(EXIT_STATE, f"status 가 approved 가 아님 (status={job['status']}, phase={job['phase']})")
    if not job["push_only"]:
        if not job["deploy_stop"]:
            raise Refused(EXIT_STATE, CONDITIONS[0][2])
        if not args.push_approval:
            raise Refused(EXIT_STATE, "main 반영 승인 카드(--push-approval)가 필요함")
        if not job["push_approval_valid"]:
            card = job.get("approval_card")
            if not card:
                reason = "카드 없음 또는 다른 테넌트"
            elif card.get("decision") != "approved" or not card.get("decided"):
                reason = "승인되지 않음"
            elif not card.get("owner"):
                reason = "대표 직접 승인 아님"
            elif card.get("action_type") != "next_step":
                reason = "종류가 next_step 아님"
            elif not card.get("reference"):
                reason = "제목에 작업 번호와 SHA 가 함께 없음"
            elif not card.get("verb"):
                reason = "제목에 반영 동사 없음"
            else:
                reason = "제목에 반영 부정 표현 있음"
            raise Refused(EXIT_STATE, f"main 반영 승인 카드: {reason}")
    for key, _, reason in CONDITIONS[1:]:
        if job[key] is not True:
            raise Refused(EXIT_STATE, reason)
    if job["terminal_events"] != 0:
        raise Refused(EXIT_TERMINAL_EVENTS,
                      f"approved 인데 job_terminal 이 이미 {job['terminal_events']}건 — 기록하면 중복이 되어 고치지 않음")
    return "approved"


def _handover_command(helper: Path) -> tuple[list[str], dict[str, str], str | None]:
    if db_mode() == "docker":
        out = subprocess.run(["docker", "ps", "--format", "{{.Names}}"], capture_output=True, text=True, timeout=15)
        container = next((n for n in out.stdout.split() if re.fullmatch(r"aads-server(-blue|-green)?", n)), "")
        if not container:
            raise Refused(EXIT_HANDOVER, "aads_server_container_not_found")
        cmd = ["docker", "exec", "-i", "-w", "/app", container, "python3", "-c", helper.read_text(encoding="utf-8")]
        return cmd, dict(os.environ), None
    env = _pg_env()
    env.pop("DATABASE_URL", None)
    env["AADS_API_URL"] = env.get("AADS_API_URL") or "http://127.0.0.1"
    return [sys.executable, str(helper)], env, str(helper.parent.parent)


def write_handover(args: argparse.Namespace) -> None:
    try:
        payload = _last_line(run_psql(HANDOVER_PAYLOAD_SQL, {"job_id": args.job_id, "sha": args.approved_sha}))
        if not payload:
            raise Refused(EXIT_HANDOVER, "job_row_unavailable")
        cmd, env, cwd = _handover_command(Path(__file__).resolve().with_name("runner_handover_write.py"))
        # 항목이 아직 없을 때 두 호출이 동시에 삽입하면 한쪽이 실패한다. upsert 는 멱등이라 1회만 다시 한다.
        for _ in range(2):
            out = subprocess.run(cmd, input=payload, capture_output=True, text=True, env=env, cwd=cwd, timeout=60)
            result = json.loads(_last_line(out.stdout) or "{}")
            if out.returncode == 0 and result.get("ok") is True:
                break
        if out.returncode != 0 or result.get("ok") is not True:
            # 예외 원문에는 접속 정보가 섞일 수 있어 분류명만 남긴다.
            kind = re.match(r"[A-Za-z_]+(: HTTP \d{3})?", str(result.get("error") or ""))
            raise Refused(EXIT_HANDOVER, kind.group(0) if kind else f"rc={out.returncode}")
    except Refused as exc:
        raise _handover_failed(exc.reason) from None
    except Exception as exc:
        raise _handover_failed(type(exc).__name__) from None


def _handover_failed(reason: str) -> Refused:
    return Refused(EXIT_HANDOVER, f"작업은 done 으로 기록됨, 핸드오버 실패({reason}) — 같은 명령을 다시 실행하라")


def blob_report(repo: str, sha: str, remote_sha: str) -> str:
    """첫 부모와 비교한 경로의 승인 시점 및 원격 main blob 을 비교한다."""
    try:
        return _blob_report(repo, sha, remote_sha)
    except (Refused, UnicodeError):
        return "blob 비교 불가"


def _blob_report(repo: str, sha: str, remote_sha: str) -> str:
    parents = _git(repo, "rev-list", "--parents", "-n", "1", sha)
    if parents.returncode != 0 or not parents.stdout.strip():
        return "blob 비교 불가"
    fields = parents.stdout.split()
    if len(fields) > 1:
        changed = _git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", "--no-renames", fields[1], sha)
    else:
        changed = _git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", "--no-renames", "--root", sha)
    if changed.returncode != 0:
        return "blob 비교 불가"
    same, differs = 0, []
    for path in filter(None, changed.stdout.split("\0")):
        entries = []
        for revision in (sha, remote_sha):
            result = _git(repo, "--literal-pathspecs", "ls-tree", "-z", revision, "--", path)
            if result.returncode != 0:
                return "blob 비교 불가"
            header = result.stdout.split("\t", 1)[0].split() if result.stdout else []
            entries.append(tuple(header[1:]) if len(header) == 3 else None)
        if entries[0] == entries[1]:
            same += 1
        else:
            differs.append(path)
    return f"blob same {same}개, differs {json.dumps(differs, ensure_ascii=False)}"


def finalize(args: argparse.Namespace) -> str:
    job = read_job(args)
    state = classify(job, args)
    remote_sha = verify_remote_contains(args.repo, args.approved_sha, args.project, job["instruction"])
    info = (f"\n{blob_report(args.repo, args.approved_sha, remote_sha)}"
            f"\n후속 queued 작업: {json.dumps(job['queued_dependents'], ensure_ascii=False)} — 종결하면 자동 시작될 수 있음")

    if not job["push_only"] and args.push_approval and job.get("approval_card"):
        card = job["approval_card"]
        title = "".join(" " if unicodedata.category(c).startswith("C") else c for c in card["title"])[:160]
        info += f"\n승인 근거 카드: {args.push_approval} {card['decided_kst']} KST {title}"

    if not args.apply:
        if state == "finalized":
            missing = "있음" if job["handover_done"] else "없음(--apply 로 보충)"
            return f"DRY-RUN 이미 종료된 작업: job={args.job_id} 핸드오버={missing}" + info
        return f"DRY-RUN 종료 가능: job={args.job_id} remote_main={remote_sha} (--apply 로 기록)" + info

    if state == "approved":
        marker = _last_line(run_psql(FINALIZE_SQL, {
            "job_id": args.job_id, "project": args.project, "sha": args.approved_sha,
            "instruction_md5": job["instruction_md5"], "remote_sha": remote_sha, "tool": TOOL_NAME,
            "basis": "push_only_declaration" if job["push_only"] else "deploy_stop_declaration",
            "push_approval": args.push_approval or "",
        }))
        if marker == "UNCHANGED":
            # 잠금을 기다리는 사이 다른 호출이 끝냈거나 상태가 바뀌었다. 다시 읽어 판정한다.
            job = read_job(args)
            if classify(job, args) != "finalized":
                raise Refused(EXIT_STATE, "기록 직전 재확인에서 조건이 맞지 않아 변경하지 않음")
            state = "finalized"
        elif marker != "FINALIZED":
            raise Refused(EXIT_DB, "트랜잭션 결과를 확인할 수 없음 — 같은 명령을 다시 실행해 상태를 확인하라")

    if state == "finalized":
        if job["handover_done"]:
            return f"OK 변경 없음: job={args.job_id} 는 이미 종료·핸드오버 완료" + info
        write_handover(args)
        return f"OK 핸드오버 보충: job={args.job_id}" + info
    write_handover(args)
    return f"OK 종료 기록: job={args.job_id} done/{FINAL_PHASE} remote_main={remote_sha}" + info


def main(argv: list[str] | None = None) -> int:
    try:
        print(finalize(parse_args(sys.argv[1:] if argv is None else argv)))
        return EXIT_OK
    except Refused as exc:
        print(" ".join(f"REFUSED(exit={exc.code}) {exc.reason}".split()), file=sys.stderr)
        return exc.code
    except Exception as exc:
        print(f"REFUSED(exit={EXIT_UNEXPECTED}) 예상하지 못한 오류: {type(exc).__name__}", file=sys.stderr)
        return EXIT_UNEXPECTED


if __name__ == "__main__":
    raise SystemExit(main())
