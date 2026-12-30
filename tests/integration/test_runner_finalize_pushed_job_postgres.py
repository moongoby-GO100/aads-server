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
GOOD = "TASK_ID: T-1\nTARGET: /root/aads/aads-server\nTITLE: 시험 작업\nPUSH_ONLY:true\nDEPLOY_POLICY:push_only\n본문\n"
TABLES = {
    "pipeline_jobs": "job_id",
    "pipeline_runner_events": "id",
    "project_handover_entries": "entry_key",
    "project_handover_events": "id",
}
BASE_SCHEMA = """
CREATE TABLE tenants (id UUID PRIMARY KEY);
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
