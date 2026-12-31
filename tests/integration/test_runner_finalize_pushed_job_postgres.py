"""runner_finalize_pushed_job.py 를 실제 PostgreSQL 에서 돌린다.

RUNNER_FINALIZE_TEST_DATABASE_URL (DB 이름이 _test 로 끝나는 일회용 서버, CREATEDB 권한)이 없으면 skip 한다.
시험마다 새 `*_test` DB 를 만들고 끝나면 지운다. psql·asyncpg 가 필요하다.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "scripts" / "runner_finalize_pushed_job.py"
TENANT = "00000000-0000-0000-0000-000000000001"
JOB = "runner-target01"
OTHER = "runner-other002"
CARD = "12345678-1234-1234-1234-123456789abc"
OWNER = "11111111-1111-1111-1111-111111111111"
STOP = "TARGET: /root/aads/aads-server\nNO_AUTO_DEPLOY: true (승인 대기)\n"
GOOD = "TASK_ID: T-1\nTARGET: /root/aads/aads-server\nTITLE: 시험 작업\nPUSH_ONLY:true\nDEPLOY_POLICY:push_only\n본문\n"
TABLES = {
    "pipeline_jobs": "job_id",
    "pipeline_runner_events": "id",
    "project_handover_entries": "entry_key",
    "project_handover_events": "id",
}
BASE_SCHEMA = """
CREATE TABLE tenants (id UUID PRIMARY KEY);
CREATE TABLE agent_permission_requests (
    id UUID PRIMARY KEY, tenant_id UUID, decision TEXT, action_summary TEXT, expires_at TIMESTAMPTZ,
    action_type TEXT, decided_at TIMESTAMPTZ, decided_by TEXT);
CREATE TABLE tenant_memberships (tenant_id UUID, user_id TEXT, role TEXT, status TEXT, deleted_at TIMESTAMPTZ);
CREATE TABLE pipeline_jobs (
    job_id TEXT PRIMARY KEY, tenant_id UUID, project TEXT, status TEXT, phase TEXT, commit_hash TEXT,
    instruction TEXT, started_at TIMESTAMPTZ, completed_at TIMESTAMPTZ, created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW(), review_feedback TEXT, result_output TEXT,
    actual_changed_files JSONB, model TEXT, actual_model TEXT, size VARCHAR(10), depends_on TEXT);
CREATE TABLE code_reviews (
    job_id TEXT, verdict TEXT, score NUMERIC, flag_category TEXT, needs_retry BOOLEAN,
    created_at TIMESTAMPTZ DEFAULT NOW());
"""


@pytest.mark.parametrize("instruction, allowed", [
    (GOOD + "GO100_RELEASE_TRADING_UNITS: none\n", True),
    (GOOD + " \tGO100_RELEASE_TRADING_UNITS: none \t\r\nGO100_RELEASE_TRADING_UNITS: none\n", True),
    *[(GOOD + f"GO100_RELEASE_TRADING_UNITS: {value}\n", False)
      for value in ("all", "card119", "", "non", "NONE", '"none"', "none extra")],
    (GOOD + "GO100_RELEASE_TRADING_UNITS: none\nGO100_RELEASE_TRADING_UNITS: all\n", False),
    (GOOD + "GO100_RELEASE_TRADING_UNITS: none\nGO100_RELEASE_SCOPE: none\n", False),
    ("GO100_RELEASE_TRADING_UNITS: none\n", False),
    (GOOD + "go100_release_trading_units: none\n", False),
    (GOOD + "GO100_RELEASE_TRADING_UNITS: none\rX\n", False),
])
def test_go100_eligibility_postgres(instruction, allowed):
    parts = _admin_url()
    env = _pg_env(parts, parts.path.lstrip("/"))
    spec = importlib.util.spec_from_file_location("finalizer_sql", TOOL)
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    condition = " AND ".join(f"({sql})" for _, sql, _ in tool.CONDITIONS)
    result = _psql(env, f"SELECT ({condition}) FROM (SELECT :'instruction'::text AS instruction) p;",
                   "-v", f"instruction={instruction}")
    assert result == ("t" if allowed else "f")


@pytest.mark.parametrize("instruction, allowed", [
    ("NO_AUTO_DEPLOY", True), ("STOP_AT_AWAITING_APPROVAL: true (이유)", True),
    ("NO_AUTO_DEPLOY: false", False), ("문장 NO_AUTO_DEPLOY", False),
    ("x\n" * 20 + "NO_AUTO_DEPLOY", False), ("no_auto_deploy", False),
])
def test_stop_header_postgres(instruction, allowed):
    parts = _admin_url()
    env = _pg_env(parts, parts.path.lstrip("/"))
    spec = importlib.util.spec_from_file_location("finalizer_stop_sql", TOOL)
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    result = _psql(env, f"SELECT ({tool.DEPLOY_STOP_HEADER_SQL}) FROM (SELECT :'instruction'::text AS instruction) p;",
                   "-v", f"instruction={instruction}")
    assert result == ("t" if allowed else "f")


def _admin_url():
    url = os.environ.get("RUNNER_FINALIZE_TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("RUNNER_FINALIZE_TEST_DATABASE_URL 없음")
    parts = urlsplit(url)
    if not parts.path.lstrip("/").endswith("_test"):
        pytest.skip("DB 이름이 _test 로 끝나지 않음")
    return parts


def _pg_env(parts, dbname):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PG", "GIT_")) and k not in {
        "DATABASE_URL", "AADS_API_URL", "AADS_HANDOVER_WRITE_KEY", "AADS_MONITOR_KEY"}}
    env.update(
        DB_MODE="psql", PGHOST=parts.hostname or "127.0.0.1", PGPORT=str(parts.port or 5432),
        PGUSER=unquote(parts.username or ""), PGPASSWORD=unquote(parts.password or ""), PGDATABASE=dbname,
        # HTTP 폴백이 실제 API 에 닿지 않게 닫힌 포트로 고정한다.
        AADS_API_URL="http://127.0.0.1:9", PYTHONDONTWRITEBYTECODE="1",
    )
    return env


def _psql(env, sql, *flags):
    out = subprocess.run(
        ["psql", "-X", "-w", "-q", "-t", "-A", "-v", "ON_ERROR_STOP=1", *flags],
        input=sql, capture_output=True, text=True, env=env, timeout=60)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


def _git(cwd, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    out = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env, timeout=60)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


class World:
    def __init__(self, tmp_path, env):
        self.env = env
        self.bare = tmp_path / "remote.git"
        self.canonical = tmp_path / "canonical"
        self.repo = tmp_path / "work"
        _git(tmp_path, "init", "--quiet", "--bare", "-b", "main", str(self.bare))
        _git(tmp_path, "clone", "--quiet", str(self.bare), str(self.repo))
        _git(self.repo, "checkout", "--quiet", "-B", "main")
        _git(self.repo, "commit", "--quiet", "--allow-empty", "-m", "approved")
        self.sha = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "commit", "--quiet", "--allow-empty", "-m", "later")
        _git(self.repo, "push", "--quiet", "origin", "main")
        _git(tmp_path, "clone", "--quiet", str(self.bare), str(self.canonical))
        _git(self.repo, "commit", "--quiet", "--allow-empty", "-m", "unpushed")
        self.unpushed = _git(self.repo, "rev-parse", "HEAD")
        self.launcher = tmp_path / "launch.py"
        self.launcher.write_text(
            "import importlib.util, sys\n"
            f"spec = importlib.util.spec_from_file_location('rfp', {str(TOOL)!r})\n"
            "m = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(m)\n"
            f"m.PROJECT_WORKDIR['AADS'] = {str(self.canonical)!r}\n"
            "raise SystemExit(m.main(sys.argv[1:]))\n", encoding="utf-8")

    def sql(self, sql, *flags):
        return _psql(self.env, sql, *flags)

    def add_job(self, job_id=JOB, instruction=GOOD, sha=None, status="approved", project="AADS", phase=None):
        self.sql(
            "INSERT INTO pipeline_jobs (job_id, tenant_id, project, status, phase, commit_hash, instruction,"
            " result_output, actual_changed_files, model, size)"
            " VALUES (:'job', :'tenant', :'project', :'status', :'phase', :'sha', :'instruction',"
            " '12 passed', '[\"a.py\"]', 'm', 'M');",
            *[f for k, v in dict(job=job_id, tenant=TENANT, project=project, status=status,
                                 phase=phase or status, sha=sha or self.sha, instruction=instruction).items()
              for f in ("-v", f"{k}={v}")])

    def add_event(self, status, job_id=JOB):
        self.sql("INSERT INTO pipeline_runner_events (job_id, project, event_type, status)"
                 f" VALUES ('{job_id}', 'AADS', 'job_terminal', '{status}');")

    def add_card(self, tenant=TENANT, decision="approved", summary=None, action_type="next_step", decided=True,
                 decided_by=OWNER, card_id=CARD):
        if summary is None:
            summary = f"{JOB} {self.sha[:9]} push"
        self.sql("INSERT INTO tenant_memberships VALUES (:'tenant', :'owner', 'owner', 'active', NULL);",
                 "-v", f"tenant={TENANT}", "-v", f"owner={OWNER}")
        self.sql("INSERT INTO agent_permission_requests VALUES (:'id', :'tenant', :'decision', :'summary', NOW() - interval '1 day', :'action_type', CASE WHEN :'decided' = 'yes' THEN NOW() END, CASE WHEN :'decided_by_null' = 'yes' THEN NULL ELSE :'decided_by' END);",
                 *[f for k, v in dict(id=card_id, tenant=tenant, decision=decision, summary=summary, action_type=action_type,
                                      decided="yes" if decided else "no", decided_by=decided_by or "",
                                      decided_by_null="yes" if decided_by is None else "no").items()
                   for f in ("-v", f"{k}={v}")])

    def rows(self, table):
        out = self.sql(f"SELECT COALESCE(json_agg(t ORDER BY t.{TABLES[table]}), '[]') FROM {table} t;")
        return json.loads(out)

    def snapshot(self):
        return {table: self.rows(table) for table in TABLES}

    def refs(self):
        return _git(self.bare, "for-each-ref")

    def command(self, *extra, job_id=JOB, sha=None, project="AADS", repo=None):
        return [sys.executable, str(self.launcher), "--project", project, "--job-id", job_id,
                "--approved-sha", sha or self.sha, "--repo", str(repo or self.repo), *extra]

    def run(self, *extra, **kwargs):
        return subprocess.run(self.command(*extra, **kwargs), capture_output=True, text=True,
                              env=self.env, timeout=180)


@pytest.fixture
def world(tmp_path):
    parts = _admin_url()
    admin_env = _pg_env(parts, parts.path.lstrip("/"))
    dbname = f"rfp_{uuid.uuid4().hex[:12]}_test"
    _psql(admin_env, f"CREATE DATABASE {dbname};")
    try:
        env = _pg_env(parts, dbname)
        _psql(env, BASE_SCHEMA)
        for name in ("139_pipeline_runner_telemetry.sql", "167_global_handover_ledger.sql"):
            _psql(env, (ROOT / "migrations" / name).read_text(encoding="utf-8"))
        _psql(env, f"INSERT INTO tenants (id) VALUES ('{TENANT}');")
        yield World(tmp_path, env)
    finally:
        _psql(admin_env, f"DROP DATABASE IF EXISTS {dbname} WITH (FORCE);")


def _job(world, job_id=JOB):
    return next(r for r in world.rows("pipeline_jobs") if r["job_id"] == job_id)


def _terminal(world, job_id=JOB):
    return [r for r in world.rows("pipeline_runner_events")
            if r["job_id"] == job_id and r["event_type"] == "job_terminal"]


def _assert_finalized(world):
    job = _job(world)
    assert (job["status"], job["phase"], job["deployed_at"]) == ("done", "push_only_by_directive", None)
    assert job["completed_at"] and job["updated_at"]
    assert len(_terminal(world)) == 1
    entries = world.rows("project_handover_entries")
    assert [(e["entry_key"], e["metadata"]["stage"]) for e in entries] == [(f"runner:{JOB}", "done")]


def test_dry_run_changes_nothing(world):
    world.add_job()
    before, refs = world.snapshot(), world.refs()
    out = world.run()
    assert out.returncode == 0, out.stderr
    assert "DRY-RUN" in out.stdout
    assert world.snapshot() == before
    assert world.refs() == refs


def test_apply_records_once_and_leaves_other_jobs_and_remote_refs(world):
    world.add_job(instruction=GOOD + "GO100_RELEASE_TRADING_UNITS: none\n")
    world.add_job(job_id=OTHER)
    other, refs = _job(world, OTHER), world.refs()
    remote_main = _git(world.bare, "rev-parse", "main")

    out = world.run("--apply")

    assert out.returncode == 0, out.stderr
    _assert_finalized(world)
    event = _terminal(world)[0]
    assert (event["status"], event["phase"], str(event["tenant_id"])) == ("done", "push_only_by_directive", TENANT)
    assert event["metadata"]["approved_sha"] == world.sha
    assert event["metadata"]["verified_remote_main_sha"] == remote_main
    assert event["metadata"]["tool"] == "runner_finalize_pushed_job.py"
    assert event["metadata"]["finalize_basis"] == "push_only_declaration"
    assert event["metadata"]["deployed"] is False
    assert "push_approval_card" not in event["metadata"]
    assert _job(world, OTHER) == other
    assert not _terminal(world, OTHER)
    assert world.refs() == refs


def test_repeat_call_changes_nothing(world):
    world.add_job()
    assert world.run("--apply").returncode == 0
    before = world.snapshot()
    for _ in range(2):
        out = world.run("--apply")
        assert out.returncode == 0, out.stderr
        assert "변경 없음" in out.stdout
    assert world.snapshot() == before


@pytest.mark.parametrize("declaration", ["NO_AUTO_DEPLOY (대기)", "STOP_AT_AWAITING_APPROVAL: true (대기)"])
def test_stop_card_finalize_and_repeat(world, declaration):
    world.add_job(instruction=declaration + "\n")
    world.add_card(summary=f"{JOB} {world.sha[:9]} push")
    dry = world.run("--push-approval", CARD)
    assert dry.returncode == 0, dry.stderr
    assert "blob same" in dry.stdout and "종결하면 자동 시작될 수 있음" in dry.stdout
    out = world.run("--push-approval", CARD, "--apply")
    assert out.returncode == 0, out.stderr
    event = _terminal(world)[0]
    assert event["metadata"]["finalize_basis"] == "deploy_stop_declaration"
    assert event["metadata"]["push_approval_card"] == CARD
    assert event["metadata"]["deployed"] is False
    assert world.run("--push-approval", CARD, "--apply").returncode == 0
    assert len(_terminal(world)) == 1



@pytest.mark.parametrize("case", ["korean", "two_jobs", "uppercase", "deploy_none", "deploy_excluded"])
def test_card_title_allowed(world, case):
    world.add_job(instruction=STOP)
    summaries = {"korean": f"[다음단계 1] GO100 승인된 시험 커밋 {world.sha[:9]}({JOB}) 1개를 origin/main에 병합·푸시",
                 "two_jobs": f"{OTHER} 0123456789 및 {JOB} {world.sha[:9]} merge", "uppercase": f"{JOB} {world.sha[:9]} PUSH",
                 "deploy_none": f"{JOB} {world.sha[:9]} push (빌드·배포 없음)",
                 "deploy_excluded": f"{JOB} {world.sha[:9]} push(배포 제외)"}
    world.add_card(summary=summaries[case] + "\r\n본문 비밀")
    for extra in ((), ("--apply",)):
        out = world.run("--push-approval", CARD, *extra)
        assert out.returncode == 0, out.stderr
        assert f"승인 근거 카드: {CARD}" in out.stdout and "본문 비밀" not in out.stdout


@pytest.mark.parametrize("case,reason", [
    ("body_sha", "제목에 작업 번호와 SHA 가 함께 없음"), ("command", "종류가 next_step 아님"),
    ("parent_sha", "제목에 작업 번호와 SHA 가 함께 없음"), ("no_verb", "제목에 반영 동사 없음"),
    ("undecided", "승인되지 않음"), ("job_prefix", "제목에 작업 번호와 SHA 가 함께 없음"),
    ("sha_mismatch", "제목에 작업 번호와 SHA 가 함께 없음"),
])
def test_card_title_rejected(world, case, reason):
    world.add_job(instruction=STOP)
    bad_digit = "0" if world.sha[9] != "0" else "1"
    titles = {"body_sha": f"다른 작업 push\n{world.sha}",
              "command": f"git show {world.sha}:파일", "parent_sha": f"{OTHER} push\n부모 {world.sha}",
              "no_verb": f"{JOB} {world.sha[:9]} 확인", "undecided": f"{JOB} push",
              "job_prefix": f"{JOB}extra push", "sha_mismatch": f"{world.sha[:9]}{bad_digit} push"}
    world.add_card(summary=titles[case], action_type="run_remote_command" if case == "command" else "next_step",
                   decided=case != "undecided")
    out = world.run("--push-approval", CARD, "--apply")
    assert out.returncode == 3 and reason in out.stderr
    assert _job(world)["status"] == "approved" and not _terminal(world)


@pytest.mark.parametrize("title", ["push 없음", "푸시 보류", "push는 금지", "미push", "병합 없이", "merge 안 함", "push 하지"])
def test_negative_title_rejected_even_with_positive_verb(world, title):
    world.add_job(instruction=STOP)
    world.add_card(summary=f"{JOB} {world.sha[:9]} push 완료, {title}")
    out = world.run("--push-approval", CARD, "--apply")
    assert out.returncode == 3 and "제목에 반영 부정 표현 있음" in out.stderr
    assert _job(world)["status"] == "approved" and not _terminal(world)


@pytest.mark.parametrize("reference", ["job", "sha"])
def test_single_identifier_rejected(world, reference):
    world.add_job(instruction=STOP)
    world.add_card(summary=f"{JOB if reference == 'job' else world.sha[:9]} push")
    out = world.run("--push-approval", CARD, "--apply")
    assert out.returncode == 3 and "제목에 작업 번호와 SHA 가 함께 없음" in out.stderr
    assert _job(world)["status"] == "approved" and not _terminal(world)


@pytest.mark.parametrize("case", ["policy", "manager", "system", "null", "empty", "nonmember", "other_tenant", "role", "status", "deleted"])
def test_direct_owner_required(world, case):
    world.add_job(instruction=STOP)
    decided_by = {"policy": "policy:" + OWNER, "manager": "manager:" + OWNER,
                  "system": "system:" + OWNER, "null": None, "empty": "",
                  "nonmember": "22222222-2222-2222-2222-222222222222"}.get(case, OWNER)
    world.add_card(decided_by=decided_by)
    if case in ("policy", "manager", "system"):
        world.sql("INSERT INTO tenant_memberships VALUES (:'prior_tenant', :'prior_user', 'owner', 'active', NULL);", "-v", f"prior_tenant={TENANT}", "-v", f"prior_user={decided_by}")
    if case == "other_tenant":
        world.sql("UPDATE tenant_memberships SET tenant_id = '00000000-0000-0000-0000-000000000002';")
    elif case == "role":
        world.sql("UPDATE tenant_memberships SET role = 'member';")
    elif case == "status":
        world.sql("UPDATE tenant_memberships SET status = 'inactive';")
    elif case == "deleted":
        world.sql("UPDATE tenant_memberships SET deleted_at = NOW();")
    out = world.run("--push-approval", CARD, "--apply")
    assert out.returncode == 3 and "대표 직접 승인 아님" in out.stderr
    assert _job(world)["status"] == "approved" and not _terminal(world)


def test_paired_cards_cannot_substitute_for_single_identified_card(world):
    world.add_job(instruction=STOP)
    second = "12345678-1234-1234-1234-123456789abd"
    world.add_card(summary="[다음단계 2] 시험이 전부 통과하면 병합 커밋을 origin/main 에 일반 push 1회")
    world.add_card(card_id=second, summary=f"[다음단계 1] 승인된 수정 9건을 격리 사본에서 병합하고 지정 시험만 실행 (push 없음)\n{world.sha}")
    for card in (CARD, second):
        out = world.run("--push-approval", card, "--apply")
        assert out.returncode == 3 and "제목에 작업 번호와 SHA 가 함께 없음" in out.stderr
        assert _job(world)["status"] == "approved" and not _terminal(world)
    world.sql("UPDATE agent_permission_requests SET action_summary = :'title' WHERE id = :'id';",
              "-v", f"title=[다음단계 1] GO100 main에 push된 커밋 {world.sha[:9]}({JOB}) 1건을 종결 기록", "-v", f"id={CARD}")
    assert world.run("--push-approval", CARD, "--apply").returncode == 0


def test_missing_or_unrelated_card_then_direct_approval(world):
    world.add_job(instruction=STOP)
    out = world.run("--apply")
    assert out.returncode == 3 and "--push-approval" in out.stderr
    world.add_card(summary=f"{OTHER} {world.sha[:9]} push")
    assert world.run("--push-approval", CARD, "--apply").returncode == 3
    assert _job(world)["status"] == "approved" and not _terminal(world)
    world.sql("UPDATE agent_permission_requests SET action_summary = :'title' WHERE id = :'id';",
              "-v", f"title=[다음단계 1] GO100 main에 push된 커밋 {world.sha[:9]}({JOB}) 1건을 종결 기록", "-v", f"id={CARD}")
    assert world.run("--push-approval", CARD, "--apply").returncode == 0


def test_queued_dependents_are_reported(world):
    world.add_job()
    world.add_job(job_id=OTHER, status="queued")
    world.sql("UPDATE pipeline_jobs SET depends_on = :'job' WHERE job_id = :'other';",
              "-v", f"job={JOB}", "-v", f"other={OTHER}")
    for extra in ((), ("--apply",)):
        out = world.run(*extra)
        assert out.returncode == 0, out.stderr
        assert OTHER in out.stdout and "종결하면 자동 시작될 수 있음" in out.stdout


@pytest.mark.parametrize("case", ["missing", "tenant", "decision", "other", "deploy", "trading"])
def test_stop_invalid_card_and_conflicts(world, case):
    suffix = {"deploy": "DEPLOY: true\n", "trading": "GO100_RELEASE_TRADING_UNITS: all\n"}.get(case, "")
    world.add_job(instruction=STOP + suffix)
    if case != "missing":
        world.add_card(tenant="00000000-0000-0000-0000-000000000002" if case == "tenant" else TENANT,
                       decision="rejected" if case == "decision" else "approved",
                       summary=(OTHER if case == "other" else JOB) + " push")
    out = world.run("--push-approval", CARD, "--apply")
    assert out.returncode == 3, out.stdout + out.stderr
    assert _job(world)["status"] == "approved" and not _terminal(world)


@pytest.mark.parametrize("changed", ["card", "instruction", "title", "kind", "decided_by", "membership"])
def test_update_rechecks_card_and_instruction(world, changed):
    world.add_job(instruction=STOP)
    world.add_card()
    spec = importlib.util.spec_from_file_location("finalizer_race", TOOL)
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    md5 = world.sql("SELECT md5(instruction) FROM pipeline_jobs WHERE job_id = :'job';", "-v", f"job={JOB}")
    before = json.loads(world.sql(tool.READ_SQL, "-v", f"job_id={JOB}", "-v", f"sha={world.sha}", "-v", f"push_approval={CARD}"))
    assert before["push_approval_valid"] is True
    if changed == "card":
        world.sql("UPDATE agent_permission_requests SET decision = 'rejected';")
    elif changed == "title":
        world.sql("UPDATE agent_permission_requests SET action_summary = '다른 작업 push';")
    elif changed == "kind":
        world.sql("UPDATE agent_permission_requests SET action_type = 'run_remote_command';")
    elif changed == "decided_by":
        world.sql("UPDATE agent_permission_requests SET decided_by = 'policy:changed';")
    elif changed == "membership":
        world.sql("UPDATE tenant_memberships SET status = 'inactive';")
    else:
        world.sql("UPDATE pipeline_jobs SET instruction = 'NO_AUTO_DEPLOY: false' WHERE job_id = :'job';", "-v", f"job={JOB}")
    variables = dict(job_id=JOB, project="AADS", sha=world.sha, instruction_md5=md5,
                     remote_sha=world.sha, tool=tool.TOOL_NAME, basis="deploy_stop_declaration", push_approval=CARD)
    output = world.sql(tool.FINALIZE_SQL, *[f for k, v in variables.items() for f in ("-v", f"{k}={v}")])
    assert output.splitlines()[-1] == "UNCHANGED"
    assert _job(world)["status"] == "approved" and not _terminal(world)


@pytest.mark.parametrize("instruction", [
    "TARGET: /root/aads/aads-server\n본문\n",
    "PUSH_ONLY 아님\n",
    "x\n" * 20 + "PUSH_ONLY:true\n",
    GOOD + "DEPLOY_ONLY: true\n",
    GOOD + "DEPLOY: true\n",
    GOOD + "RESTART_REQUIRED: yes\n",
    GOOD + "GO100_RELEASE_SCOPE: trading\n",
    GOOD + "PUSH_ONLY: false\n",
    GOOD + "RELEASE_POLICY: bluegreen\n",
], ids=["none", "negated", "line21", "deploy_only", "deploy", "restart", "release_scope", "push_false", "policy"])
def test_declaration_rules_change_nothing(world, instruction):
    world.add_job(instruction=instruction)
    before = world.snapshot()
    out = world.run("--apply")
    assert out.returncode == 3, out.stdout + out.stderr
    assert world.snapshot() == before


@pytest.mark.parametrize("case, code", [
    ("missing_row", 3), ("other_project", 3), ("queued", 3), ("done_other_phase", 3),
    ("sha_differs", 3), ("not_in_remote_main", 4), ("wrong_repo", 4), ("remote_down", 4), ("kis", 2),
])
def test_mismatch_changes_nothing(world, tmp_path, case, code):
    kwargs = {}
    if case == "other_project":
        world.add_job(project="SF")
    elif case == "queued":
        world.add_job(status="queued")
    elif case == "done_other_phase":
        world.add_job(status="done", phase="done")
    elif case == "not_in_remote_main":
        world.add_job(sha=world.unpushed, instruction=GOOD + "GO100_RELEASE_TRADING_UNITS: none\n")
        kwargs["sha"] = world.unpushed
    elif case != "missing_row":
        world.add_job()
    if case == "sha_differs":
        kwargs["sha"] = world.unpushed
    elif case == "wrong_repo":
        fork = tmp_path / "fork.git"
        _git(tmp_path, "clone", "--quiet", "--bare", str(world.bare), str(fork))
        _git(tmp_path, "clone", "--quiet", str(fork), str(tmp_path / "forkwork"))
        kwargs["repo"] = tmp_path / "forkwork"
    elif case == "remote_down":
        world.bare.rename(tmp_path / "gone.git")
    elif case == "kis":
        kwargs["project"] = "KIS"
    before = world.snapshot()
    out = world.run("--apply", **kwargs)
    assert out.returncode == code, out.stdout + out.stderr
    assert len(out.stderr.strip().splitlines()) == 1
    assert world.snapshot() == before


@pytest.mark.parametrize("events", [0, 2])
def test_done_with_wrong_event_count_is_left_alone(world, events):
    world.add_job(status="done", phase="push_only_by_directive")
    for _ in range(events):
        world.add_event("done")
    before = world.snapshot()
    out = world.run("--apply")
    assert out.returncode == 6, out.stdout + out.stderr
    assert world.snapshot() == before


def test_approved_with_earlier_terminal_event_is_refused(world):
    world.add_job()
    world.add_event("review_hold")
    before = world.snapshot()
    out = world.run("--apply")
    assert out.returncode == 6, out.stdout + out.stderr
    assert world.snapshot() == before


@pytest.mark.parametrize("body, code", [("RAISE EXCEPTION 'blocked';", 5), ("RETURN NULL;", 3)],
                         ids=["raises", "silently_dropped"])
def test_event_insert_failure_rolls_back(world, body, code):
    world.add_job()
    world.sql("CREATE FUNCTION block_event() RETURNS trigger LANGUAGE plpgsql AS "
              f"$$ BEGIN {body} END $$;"
              "CREATE TRIGGER block_event BEFORE INSERT ON pipeline_runner_events "
              "FOR EACH ROW EXECUTE FUNCTION block_event();")
    before = world.snapshot()
    out = world.run("--apply")
    assert out.returncode == code, out.stdout + out.stderr
    assert world.snapshot() == before


@pytest.mark.parametrize("prior_entry", [False, True], ids=["no_entry", "awaiting_approval_entry"])
def test_recovers_handover_after_commit(world, prior_entry):
    world.add_job()
    if prior_entry:
        world.sql(
            "INSERT INTO project_handover_entries (tenant_id, project_key, entry_key, title, body, metadata) "
            f"VALUES ('{TENANT}', 'AADS', 'runner:{JOB}', 't', 'b', '{{\"stage\":\"awaiting_approval\"}}');")
    world.sql("CREATE FUNCTION block_handover() RETURNS trigger LANGUAGE plpgsql AS "
              "$$ BEGIN RAISE EXCEPTION 'blocked'; END $$;"
              "CREATE TRIGGER block_handover BEFORE INSERT OR UPDATE ON project_handover_entries "
              "FOR EACH ROW EXECUTE FUNCTION block_handover();")

    out = world.run("--apply")
    assert out.returncode == 7, out.stdout + out.stderr
    assert "다시 실행" in out.stderr
    assert _job(world)["status"] == "done"
    job, events = _job(world), world.rows("pipeline_runner_events")
    assert len(_terminal(world)) == 1

    world.sql("DROP TRIGGER block_handover ON project_handover_entries;")
    out = world.run("--apply")
    assert out.returncode == 0, out.stderr
    assert "핸드오버 보충" in out.stdout
    assert _job(world) == job
    assert world.rows("pipeline_runner_events") == events
    _assert_finalized(world)


@pytest.mark.parametrize("attempt", range(3))
def test_two_processes_at_once(world, attempt):
    world.add_job()
    refs = world.refs()
    holder = subprocess.Popen(["psql", "-X", "-w", "-q", "-t", "-A"], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True, env=world.env)
    procs = []
    try:
        holder.stdin.write(f"BEGIN; SELECT job_id FROM pipeline_jobs WHERE job_id='{JOB}' FOR UPDATE;\n")
        holder.stdin.flush()
        assert holder.stdout.readline().strip() == JOB
        procs = [subprocess.Popen(world.command("--apply"), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, env=world.env) for _ in range(2)]
        deadline = time.monotonic() + 25
        waiting = "0"
        while time.monotonic() < deadline and waiting != "2":
            waiting = world.sql("SELECT count(*) FROM pg_stat_activity "
                                "WHERE datname = current_database() AND wait_event_type = 'Lock';")
            time.sleep(0.2)
        assert waiting == "2", "두 호출이 모두 행 잠금에서 대기해야 동시 실행 시험이다"
        holder.communicate("COMMIT;\n", timeout=30)
        results = [(p.communicate(timeout=120), p.returncode) for p in procs]
    finally:
        for p in [holder, *procs]:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=10)
    assert [code for _, code in results] == [0, 0], results
    _assert_finalized(world)
    assert world.refs() == refs
