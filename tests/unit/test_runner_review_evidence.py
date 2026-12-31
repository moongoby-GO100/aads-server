"""Offline integration. SQLite executes the actual projections and returns asyncpg.Record."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from asyncpg.protocol.protocol import _create_record

from app.api import code_review as api
from app.services import approval_card_execution as execution
from app.services import code_reviewer as reviewer
from app.services import runner_approval_continuation as continuation
from app.services import runner_approval_precheck as precheck
from app.services import runner_review_evidence as evidence
from tests.unit import test_runner_approval_continuation as integration_tests
from tests.unit.test_runner_approval_continuation import (
    CARD, SESSION, JOB, TENANT, ELIGIBLE_INSTRUCTION, REQUEST_ID, APPROVER, POLICY,
)

patch_integration = integration_tests.patch_integration

ROOT = Path(__file__).resolve().parents[2]
FILE = "app/services/helper.py"
DOC = "README.md"
FIXTURE_PATH = "/usr/local/bin:/usr/bin:/bin"


def sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


def record(row):
    values = dict(row)
    for key in ("review_request_id", "request_id", "review_id", "tenant_id"):
        if values.get(key):
            values[key] = UUID(values[key])
    for key in ("needs_retry", "request_retry", "review_needs_retry"):
        if values.get(key) is not None:
            values[key] = bool(values[key])
    for key in ("created_at", "started_at", "completed_at", "request_created", "request_completed"):
        if values.get(key):
            values[key] = datetime.fromisoformat(values[key])
    return _create_record({name: i for i, name in enumerate(values)}, tuple(values.values()))


class ProjectionStore:
    """PostgreSQL syntax adapters only. Missing projection columns stay missing."""

    def __init__(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.create_function("clock_timestamp", 0, lambda: datetime.now(timezone.utc).isoformat())
        self.db.create_function("gen_random_uuid", 0, lambda: str(uuid4()))
        self.db.create_function("sha256", 1, sha)
        self.db.create_function("jsonb_set", 3, lambda data, path, value: self.db.execute(
            "SELECT json_set(?, ?, json(?))", (data, "$." + path[1:-1].replace(",", "."), value)
        ).fetchone()[0])
        self.db.executescript("""
            CREATE TABLE pipeline_jobs (
                job_id TEXT PRIMARY KEY, tenant_id TEXT, chat_session_id TEXT, project TEXT,
                status TEXT, phase TEXT, instruction TEXT, git_diff TEXT, actual_changed_files TEXT,
                commit_hash TEXT, review_request_id TEXT, runner_host TEXT, runner_pid INTEGER,
                started_at TEXT, completed_at TEXT, review_verdict TEXT, review_needs_retry INTEGER,
                review_flag_category TEXT, review_feedback TEXT, logs TEXT, approved_at TEXT,
                updated_at TEXT, size TEXT, actual_model TEXT, depends_on TEXT
            );
            CREATE TABLE code_reviews (
                id TEXT PRIMARY KEY DEFAULT (gen_random_uuid()), job_id TEXT, project TEXT,
                verdict TEXT, score REAL, feedback TEXT, diff_size INTEGER, model_used TEXT,
                cost REAL, flag_category TEXT, failure_stage TEXT, needs_retry INTEGER,
                created_at TEXT DEFAULT (clock_timestamp())
            );
            CREATE TABLE code_review_requests (
                request_id TEXT PRIMARY KEY, job_id TEXT, project TEXT, diff TEXT, instruction TEXT,
                files_changed TEXT, payload_sha256 TEXT, revert_of_verified TEXT, result_evidence TEXT,
                result_output TEXT, status TEXT DEFAULT 'queued', attempts INTEGER DEFAULT 0,
                created_at TEXT DEFAULT (clock_timestamp()), started_at TEXT, updated_at TEXT,
                error_detail TEXT, completed_at TEXT, verdict TEXT, score REAL, feedback TEXT,
                issues TEXT, flag_category TEXT, failure_stage TEXT, needs_retry INTEGER, model_used TEXT
            );
            CREATE TABLE chat_sessions (id TEXT PRIMARY KEY, tenant_id TEXT);
            CREATE TABLE agent_permission_requests (
                id TEXT PRIMARY KEY, tenant_id TEXT, requested_by TEXT, gate_source TEXT, action_type TEXT,
                decision TEXT, decided_by TEXT, decided_at TEXT, expires_at TEXT, action_summary TEXT,
                approval_scope TEXT, updated_at TEXT
            );
            CREATE TABLE session_auto_approve_policies (
                id TEXT PRIMARY KEY, tenant_id TEXT, session_id TEXT, enabled INTEGER, expires_at TEXT,
                created_by TEXT
            );
            CREATE TABLE tenants (id TEXT PRIMARY KEY, kind TEXT, status TEXT, deleted_at TEXT);
            CREATE TABLE saas_users (id TEXT PRIMARY KEY, email TEXT, role TEXT, status TEXT, deleted_at TEXT);
            CREATE TABLE tenant_memberships (
                id TEXT PRIMARY KEY, tenant_id TEXT, user_id TEXT, role TEXT, status TEXT, deleted_at TEXT
            );
        """)
        migration = (ROOT / "migrations/20261230_runner_review_evidence.sql").read_text()
        # SQLite 에는 SET LOCAL 이 없다. 시간 상한 문장만 빼고 표 정의는 그대로 실행한다.
        migration = re.sub(r"(?m)^SET LOCAL [^\n]*;\n", "", migration)
        migration = re.sub(r" CHECK \([^\n]*~ [^\n]*\)", "", migration)
        migration = migration.replace("DEFAULT clock_timestamp()", "DEFAULT (clock_timestamp())")
        migration = migration.replace("jsonb_typeof", "json_type")
        self.db.executescript(migration)
        self.db.executescript(migration)

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        self.db.execute("BEGIN")
        try:
            yield self
        except BaseException:
            self.db.rollback()
            raise
        else:
            self.db.commit()

    def run(self, sql, *args):
        sql = re.sub(r" FOR (?:UPDATE|SHARE)(?: OF [\w, ]+)?", "", sql)
        if sql == execution._CLAIM:
            sql = sql.replace("UPDATE agent_permission_requests a", "UPDATE agent_permission_requests AS a")
            update, returning = sql.split("RETURNING")
            sql = update + "RETURNING" + returning.replace("a.", "")
        sql = re.sub(r"::timestamptz", "", sql)
        sql = re.sub(r"clock_timestamp\(\) \+ interval '\d+ minutes?'", "'2099-01-01'", sql)
        sql = sql.replace("to_jsonb('2099-01-01')", "json_quote('2099-01-01')")
        sql = sql.replace("approval_scope->'approval_execution'->>'direct_allowed' = 'true'",
                          "approval_scope->'approval_execution'->>'direct_allowed' = 1")
        sql = sql.replace("jsonb_typeof", "json_type").replace("IS DISTINCT FROM", "IS NOT")
        sql = sql.replace("approval_scope->'exec_input' @> $7::jsonb",
                          "NOT EXISTS (SELECT 1 FROM json_each($7) WHERE value IS NOT "
                          "json_extract(approval_scope, '$.exec_input.' || key))")
        sql = sql.replace("a.approval_scope->'approval_execution' || jsonb_build_object(",
                          "json_patch(a.approval_scope->'approval_execution', jsonb_build_object(")
        sql = sql.replace("'lease_expires_at', '2099-01-01')),", "'lease_expires_at', '2099-01-01'))),")
        sql = sql.replace("((approval_scope->'approval_execution') - 'lease_token') || $3::jsonb",
                          "json_patch(json_remove(approval_scope->'approval_execution', '$.lease_token'), $3")
        sql = sql.replace("|| jsonb_build_object('lease_expires_at', '2099-01-01'))",
                          ")")
        sql = sql.replace("approval_scope = jsonb_set(approval_scope, '{approval_execution,lease_expires_at}',",
                          "approval_scope = json_patch(jsonb_set(approval_scope, '{approval_execution,lease_expires_at}'," if "approval_receipt" in sql else
                          "approval_scope = jsonb_set(approval_scope, '{approval_execution,lease_expires_at}',")
        sql = sql.replace("|| jsonb_build_object('approval_receipt', $3::jsonb)",
                          ", json_object('approval_receipt', json($3)))")
        sql = sql.replace("to_jsonb(COALESCE(", "json(COALESCE(")
        sql = re.sub(r"::(?:text|uuid|jsonb|bigint|int)\b", "", sql)
        sql = re.sub(r"to_jsonb\(code_review_requests\)->>?'(\w+)'", r"\1", sql)
        sql = re.sub(r"(?i)now\(\)", "clock_timestamp()", sql).replace("E'\n", "'\n")
        sql = sql.replace("clock_timestamp() - ($2 * INTERVAL '1 second')",
                          "datetime(clock_timestamp(), '-' || $2 || ' seconds')")
        sql = sql.replace("actual_changed_files ?| $5[]",
                          "EXISTS (SELECT 1 FROM json_each(actual_changed_files) WHERE value IN (SELECT value FROM json_each($5)))")
        sql = sql.replace("jsonb_build_array", "json_array").replace("jsonb_build_object", "json_object")
        sql = re.sub(r"\$(\d+)", r":p\1", sql)
        values = {}
        for i, value in enumerate(args, 1):
            if isinstance(value, (UUID, datetime)):
                value = str(value)
            elif isinstance(value, list):
                value = json.dumps(value)
            values[f"p{i}"] = value
        return self.db.execute(sql, values)

    async def fetch(self, sql, *args):
        return [record(row) for row in self.run(sql, *args)]

    async def fetchrow(self, sql, *args):
        row = self.run(sql, *args).fetchone()
        return record(row) if row else None

    async def fetchval(self, sql, *args):
        if "information_schema.columns" in sql:
            return args[0] in {r["name"] for r in self.db.execute("PRAGMA table_info(pipeline_jobs)")}
        if "to_regclass" in sql:
            name = sql.split("public.")[1].split("'")[0]
            return self.db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (name,)).fetchone() is not None
        row = self.run(sql, *args).fetchone()
        return row[0] if row else None

    async def execute(self, sql, *args):
        return f"UPDATE {self.run(sql, *args).rowcount}"

    def add_card(self, card):
        scope = dict(exec_tool=card["tool"], exec_input=card["tool_input"],
                     runner_approval=card["runner_approval"],
                     approval_execution={"status": "pending", "direct_allowed": True})
        self.db.execute("INSERT INTO chat_sessions VALUES (?,?)", (SESSION, TENANT))
        self.db.execute("INSERT INTO tenants VALUES (?,'internal','active',NULL)", (TENANT,))
        self.db.execute("INSERT INTO saas_users VALUES (?,'ceo@example.test','ceo','active',NULL)", (APPROVER,))
        self.db.execute("INSERT INTO tenant_memberships VALUES ('member',?,?,'owner','active',NULL)",
                        (TENANT, APPROVER))
        self.db.execute("INSERT INTO session_auto_approve_policies VALUES (?,?,?,1,NULL,?)",
                        (POLICY, TENANT, SESSION, APPROVER))
        self.db.execute("""INSERT INTO agent_permission_requests
            VALUES (?,?,?,'next_step','next_step','approved',?,clock_timestamp(),'2099-01-01',?,?,NULL)""",
            (CARD, TENANT, SESSION, f"policy:{POLICY}", card["title"], json.dumps(scope)))


def seeded_projection(job, review):
    """Card lease tests start after completion. Only physical table columns are seeded."""
    store = ProjectionStore()
    raw = job["git_diff"]
    body = dict(job_id=JOB, project="AADS", request_id=REQUEST_ID, files_changed=[FILE],
                instruction=job["instruction"], diff=f"{raw}\n\n[Runner commit] {job['commit_hash']} fixture",
                result_output="ok", result_output_original_chars=2, result_output_redacted_chars=2,
                result_output_truncated=False)
    req = api.AsyncCodeReviewRequest(**body)
    payload = api._payload_sha256(req)
    store.db.execute("""INSERT INTO runner_review_evidence
        (request_id,job_id,tenant_id,session_id,project,runner_host,runner_pid,started_at,
         base_sha,commit_sha,full_diff_sha256,diff_sha256,input_sha256,instruction_sha256,
         wire_sha256,files_changed,review_id,payload_sha256,completed_at)
        VALUES (?,?,?,?,'AADS','test-host',456,?,?,?,?,?,?,?,?,?,?,?,clock_timestamp())""",
        (REQUEST_ID, JOB, TENANT, SESSION, job["started_at"].isoformat(), "b"*40, job["commit_hash"],
         sha(raw+"\n"), sha(raw), sha(body["diff"]), sha(job["instruction"]), evidence.payload_digest(body),
         json.dumps([FILE]), review["id"], payload))
    store.db.execute("""INSERT INTO code_review_requests
        (request_id,job_id,project,diff,instruction,files_changed,result_evidence,result_output,
         payload_sha256,status,attempts,verdict,score,needs_retry,issues,model_used,completed_at)
        VALUES (?,?,'AADS',?,?,?,?,'ok',?,'completed',1,'APPROVE',0.95,0,'[]','test',clock_timestamp())""",
        (REQUEST_ID, JOB, body["diff"], job["instruction"], json.dumps([FILE]),
         json.dumps(req._result_evidence), payload))
    store.db.execute("""INSERT INTO code_reviews
        (id,job_id,project,verdict,score,feedback,flag_category,needs_retry,model_used)
        VALUES (?,?,'AADS',?,?,?,?,?,'test')""",
        (review["id"], JOB, review["verdict"], review["score"], json.dumps(review["feedback"]),
         review["flag_category"], review["needs_retry"]))
    store.db.execute("UPDATE runner_review_evidence SET completed_at=clock_timestamp()")
    return store


def git(repo, *args, data=b""):
    return subprocess.check_output(["git", "-C", str(repo), *args], input=data)


def git_fixture(tmp_path, *, multiple=False):
    """Use an isolated object database with a real origin/main and nonempty change."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    path = repo / FILE
    path.parent.mkdir(parents=True)

    def tree(directory):
        entries = []
        for item in sorted(directory.iterdir()):
            if item.name == ".git":
                continue
            if item.is_dir():
                prefix, oid = b"040000 tree ", tree(item)
            else:
                prefix = b"100644 blob "
                oid = git(repo, "hash-object", "-w", str(item)).strip()
            entries.append(prefix + oid + b"\t" + item.name.encode() + b"\n")
        return git(repo, "mktree", data=b"".join(entries)).strip()

    def snapshot(source, parent=None):
        path.write_text(source)
        if multiple:
            (repo / DOC).write_text("after" if parent else "before\n")
        oid = tree(repo)
        root = b"tree " + oid + b"\n"
        if parent:
            root += b"parent " + parent.encode() + b"\n"
        identity = b"Fixture <test@example.test> 1700000000 +0000\n"
        obj = root + b"author " + identity + b"committer " + identity + b"\nfixture\n"
        return git(repo, "hash-object", "-w", "-t", "commit", "--stdin", data=obj).decode().strip()

    base = snapshot("x = 1\n")
    head = snapshot("x = 2" if multiple else "x = 2\n", base)
    git(repo, "update-ref", "refs/remotes/origin/main", base)
    git(repo, "update-ref", "HEAD", head)
    return repo, base, head


def runner_functions(*names):
    script = (ROOT / "scripts/pipeline-runner.sh").read_text()

    def function(name):
        start = script.index(name + "() {")
        return script[start:script.index("\n}", start)+2]

    return "\n".join(map(function, names))


def reserve(store, repo, base, head, *, mutate=None, withhold=False, path=FIXTURE_PATH):
    render = runner_functions("_job_diff_is_code", "_job_diff_render", "job_diff_changed_files")
    output = subprocess.check_output(["bash", "-c", render + """
        raw=$(_job_diff_render "$1" 100000 "$2" "$3")
        printf '%s\\n' "$(job_diff_changed_files "$raw")"
        printf '%s' "$raw"
        """, "fixture", str(repo), base, head], env={"PATH": FIXTURE_PATH})
    names, raw = output.decode().split("\n", 1)
    files = names.split(",")
    actual = git(repo, "diff", "--name-only", base, head).decode().splitlines()
    instruction = ELIGIBLE_INSTRUCTION
    if DOC in actual:
        instruction = instruction.replace(FILE, f"{FILE} {DOC}")
    body = dict(job_id=JOB, project="AADS", request_id=REQUEST_ID, files_changed=files,
                instruction=instruction,
                diff=f"test notice\n{raw}\n\n[Runner self-verify] ok\n\n[Runner commit] {head} fixture",
                result_output="VERIFY_OK", result_output_original_chars=9,
                result_output_redacted_chars=9, result_output_truncated=False)
    if mutate:
        mutate(body)
    store.db.execute("""INSERT INTO pipeline_jobs
        (job_id,tenant_id,chat_session_id,project,status,phase,instruction,actual_changed_files,
         commit_hash,review_request_id,runner_host,runner_pid,started_at)
        VALUES (?,?,?,'AADS','running','ai_review',?,?,?,?,'test-host',456,?)""",
        (JOB, TENANT, SESSION, instruction, json.dumps(actual), head, REQUEST_ID,
         "2026-12-30T00:00:00+00:00"))
    functions = runner_functions("sql_escape", "json_array_from_lines", "runner_review_hashes",
                                 "record_runner_review_evidence")
    sql = subprocess.run(["bash", "-c", functions + """
        job_id="$1" session_id="$2" project=AADS RUNNER_HOST_NAME=test-host
        git_diff="$3" actual_changed_files="$4" diff_body_withheld="$5" review_diff_prefix=""
        request="$9"
        for tool in cat git python3 sha256sum cut iconv; do
            command -v "$tool" >/dev/null || { printf 'missing %s' "$tool" >&2; exit 127; }
        done
        exec 3>&2
        db_exec() { printf '%s' "$1" >&3; printf '%s' "$request"; }
        record_runner_review_evidence "$(cat)" "$6" "$7" "$8" "$request" 456 1798588800000000
        """, "fixture", JOB, SESSION, raw, "\n".join(actual), str(withhold).lower(), str(repo), base, head, REQUEST_ID],
        input=json.dumps(body), capture_output=True, text=True, env={"PATH": path})
    if sql.returncode:
        if sql.returncode == 1 and not sql.stderr and (withhold or mutate is not None or base == head):
            return body, raw
        reason = "runner rejected evidence"
        if re.fullmatch(r"missing (?:cat|git|python3|sha256sum|cut|iconv)", sql.stderr):
            reason = sql.stderr
        pytest.fail(f"review reservation failed (rc={sql.returncode}, {reason})")
    if not sql.stderr.startswith("INSERT INTO runner_review_evidence"):
        pytest.fail("review reservation failed (rc=0, missing reservation SQL)")
    # Execute the runner's INSERT SELECT with the same ownership predicates.
    query = re.sub(r"\$esc\$(.*?)\$esc\$", lambda m: "'" + m[1].replace("'", "''") + "'", sql.stderr, flags=re.S)
    query = query.replace("encode(sha256(convert_to(instruction,'UTF8')),'hex')", "sha256(instruction)")
    query = query.replace("(extract(epoch FROM started_at)*1000000)::bigint", "(unixepoch(started_at)*1000000)")
    query = re.sub(r"actual_changed_files=(.*?)::jsonb", r"json(actual_changed_files)=json(\1)", query, flags=re.S)
    saved = store.run(query).fetchone()
    assert saved is not None, "review reservation returned no row (rc=0, ownership or hash mismatch)"
    assert saved[0] == REQUEST_ID
    return body, raw


@pytest.fixture
def reviewed(monkeypatch, tmp_path, request):
    store = ProjectionStore()
    repo, base, head = git_fixture(tmp_path, multiple=getattr(request, "param", False))
    body, raw = reserve(store, repo, base, head)
    saved = store.db.execute("SELECT * FROM runner_review_evidence").fetchone()
    assert saved is not None
    full = git(repo, "diff", "--no-renames", base, head)
    assert saved["full_diff_sha256"] == hashlib.sha256(full).hexdigest()
    assert saved["diff_sha256"] == sha(raw)
    assert saved["instruction_sha256"] == sha(body["instruction"])
    assert saved["input_sha256"] == sha(body["diff"])
    assert saved["wire_sha256"] == evidence.payload_digest(body)
    assert saved["review_id"] is None
    from app.core import db_pool
    from app.services import spec_drift, review_advisory

    async def inline_thread(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(reviewer.asyncio, "to_thread", inline_thread)
    monkeypatch.setattr(db_pool, "get_pool", lambda: store)
    monkeypatch.setattr(api, "_schedule_review_request", lambda _: None)
    monkeypatch.setattr(api, "_review_concurrency", asyncio.Semaphore(2))
    monkeypatch.setattr(reviewer, "_get_review_models", AsyncMock(return_value=["codex:gpt-5.6-sol"]))
    monkeypatch.setattr(spec_drift, "review_spec_prompt", AsyncMock(return_value=""))
    monkeypatch.setattr(spec_drift, "apply_spec_review", AsyncMock())
    monkeypatch.setattr(review_advisory, "schedule_review_advisory", lambda **kw: None)
    model = AsyncMock(return_value=json.dumps(dict(
        verdict="APPROVE", correctness=1, security=1, preservation=1, scope_compliance=1,
        quality=1, issues=[], summary="ok", commit_sha="f"*40, diff_sha256="f"*64,
        review_id=str(uuid4()), trusted_binding=True,
    )))
    monkeypatch.setattr(reviewer, "_call_review_model", model)
    return store, repo, body, raw, model


async def complete(reviewed):
    store, repo, body, raw, model = reviewed
    req = api.AsyncCodeReviewRequest(**body)
    await api.create_code_review_request(req)
    await api._execute_review_request(req.request_id)
    store.db.execute("""UPDATE pipeline_jobs SET status='awaiting_approval',phase='awaiting_approval',
                          runner_pid=NULL,git_diff=?,review_verdict='APPROVE',review_needs_retry=0""", (raw,))
    job = await store.fetchrow("SELECT * FROM pipeline_jobs")
    review = await evidence.latest_review(store, job, bound=True)
    return job, review


@pytest.mark.asyncio
async def test_review_to_card_to_precheck(reviewed):
    store, repo, body, raw, model = reviewed
    job, review = await complete(reviewed)
    assert "trusted_binding" not in json.loads(review["feedback"])
    assert "commit_sha" not in json.loads(review["feedback"])
    assert raw in model.await_args.kwargs["prompt"]
    card = continuation.build_continuation_card_candidate(job=job, review=review)
    assert card is not None, continuation.evaluate_auto_continuation_eligibility(job=job, review=review)
    assert card["tool_input"]["review_id"] == store.db.execute("SELECT id FROM code_reviews").fetchone()[0]
    assert card["tool_input"]["expected_commit_sha"] == job["commit_hash"]
    assert card["tool_input"]["expected_diff_sha256"] == sha(raw)
    result = await precheck.precheck(JOB, conn=store, tenant_id=TENANT, repo_dir=str(repo),
                                     review_id=review["id"], expected_commit_sha=job["commit_hash"],
                                     expected_diff_sha256=sha(raw))
    assert result["ok"], result
    assert next(c for c in result["checks"] if c["key"] == "base_freshness")["status"] == "pass"


@pytest.mark.asyncio
@pytest.mark.parametrize("reviewed", [False, True], indirect=True, ids=["single", "reordered"])
async def test_real_projection_card_approval_and_duplicate(reviewed, patch_integration):
    store, repo, body, raw, model = reviewed
    if len(body["files_changed"]) > 1:
        assert body["files_changed"] == [FILE, DOC]
        assert git(repo, "diff", "HEAD^", "HEAD").startswith(b"diff --git a/README.md ")
        assert raw.count("\\ No newline at end of file") == 2
        assert not raw.endswith("\n")
    job, review = await complete(reviewed)
    assert raw in model.await_args.kwargs["prompt"]
    assert review["verdict"] == "APPROVE"
    assert review["binding"].files == tuple(body["files_changed"])
    card = continuation.build_continuation_card_candidate(job=job, review=review)
    store.add_card(card)
    patch_integration(store)
    result = await execution.execute_approved_card(CARD, TENANT)
    assert result["status"] == "succeeded", result
    assert result["review_id"] == review["id"]
    assert store.db.execute("SELECT status FROM pipeline_jobs").fetchone()[0] == "approved"
    assert store.db.execute("SELECT consumed_at FROM runner_review_evidence").fetchone()[0]
    assert await execution.execute_approved_card(CARD, TENANT) == {"status": "note_only"}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    "DELETE FROM runner_review_evidence",
    "DELETE FROM code_review_requests",
    "UPDATE pipeline_jobs SET git_diff=git_diff || 'x'",
    "UPDATE pipeline_jobs SET commit_hash=substr(commit_hash,1,7)",
    "UPDATE pipeline_jobs SET instruction=instruction || 'new instruction'",
    "UPDATE pipeline_jobs SET chat_session_id='other'",
    "UPDATE pipeline_jobs SET runner_host='other'",
    "UPDATE pipeline_jobs SET started_at=clock_timestamp()",
    "UPDATE pipeline_jobs SET actual_changed_files='[]'",
    "UPDATE runner_review_evidence SET files_changed='[]'",
    "UPDATE code_review_requests SET files_changed=json_array('app/services/helper.py','app/services/helper.py')",
    "UPDATE pipeline_jobs SET review_request_id=gen_random_uuid()",
    "UPDATE runner_review_evidence SET consumed_at=clock_timestamp()",
    "UPDATE runner_review_evidence SET full_diff_sha256=diff_sha256",
    "UPDATE code_review_requests SET diff=diff || ' forged suffix'",
    "UPDATE code_review_requests SET result_output='substitute'",
    "UPDATE code_review_requests SET attempts=2",
    "UPDATE code_review_requests SET needs_retry=1",
    "UPDATE code_reviews SET failure_stage='failed'",
    "UPDATE code_reviews SET flag_category='CODE_QUALITY'",
    "INSERT INTO code_reviews (job_id,verdict,score,needs_retry) SELECT job_id,'APPROVE',1,0 FROM pipeline_jobs",
])
async def test_changed_records_rejected_at_all_gates(reviewed, patch_integration, change):
    store, repo, *_ = reviewed
    job, review = await complete(reviewed)
    card = continuation.build_continuation_card_candidate(job=job, review=review)
    store.add_card(card)
    store.db.execute(change)
    current = await store.fetchrow("SELECT * FROM pipeline_jobs")
    latest = await evidence.latest_review(store, current, bound=True)
    assert continuation.build_continuation_card_candidate(job=current, review=latest) is None
    checks = await precheck.precheck(JOB, conn=store, tenant_id=TENANT, repo_dir=str(repo))
    assert not checks["ok"]
    patch_integration(store)
    result = await execution.execute_approved_card(CARD, TENANT)
    assert result["status"] == "failed", result
    assert store.db.execute("SELECT status FROM pipeline_jobs").fetchone()[0] == "awaiting_approval"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    "UPDATE session_auto_approve_policies SET enabled=0",
    "UPDATE session_auto_approve_policies SET expires_at='2000-01-01'",
    "UPDATE agent_permission_requests SET expires_at='2000-01-01'",
    "UPDATE agent_permission_requests SET decision='rejected'",
])
async def test_revoked_or_expired_card(reviewed, patch_integration, change):
    store = reviewed[0]
    job, review = await complete(reviewed)
    store.add_card(continuation.build_continuation_card_candidate(job=job, review=review))
    store.db.execute(change)
    patch_integration(store)
    result = await execution.execute_approved_card(CARD, TENANT)
    assert result["status"] in {"failed", "expired", "note_only"}
    assert store.db.execute("SELECT status FROM pipeline_jobs").fetchone()[0] == "awaiting_approval"
    assert store.db.execute("SELECT consumed_at FROM runner_review_evidence").fetchone()[0] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    "UPDATE pipeline_jobs SET runner_pid=789",
    "UPDATE pipeline_jobs SET review_request_id=gen_random_uuid()",
    "UPDATE pipeline_jobs SET status='queued'",
    "UPDATE code_review_requests SET attempts=2",
    "UPDATE code_review_requests SET status='queued'",
])
async def test_stale_completion_cannot_bind(reviewed, change):
    store, _, _, _, model = reviewed
    answer = model.return_value
    async def intervene(**kwargs):
        store.db.execute(change)
        return answer
    model.side_effect = intervene
    await complete(reviewed)
    assert store.db.execute("SELECT review_id FROM runner_review_evidence").fetchone()[0] is None
    if "code_review_requests" in change:
        assert not store.db.execute("SELECT id FROM code_reviews").fetchone()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["diff", "instruction", "result_output", "files_changed"])
async def test_client_substitution_cannot_bind(reviewed, field):
    store, _, body, _, _ = reviewed
    if field == "files_changed":
        body[field] = ["another.py"]
    else:
        body[field] += " additional text"
    await complete(reviewed)
    assert store.db.execute("SELECT review_id FROM runner_review_evidence").fetchone()[0] is None


@pytest.mark.asyncio
async def test_reviewer_truncation_blocks_even_an_approve(reviewed, monkeypatch):
    monkeypatch.setattr(reviewer, "REVIEW_DIFF_MAX_CHARS", 100)
    await complete(reviewed)
    assert reviewed[0].db.execute("SELECT review_id FROM runner_review_evidence").fetchone()[0] is None


@pytest.mark.parametrize("change", ["partial", "withhold", "wrong_head", "result_truncated",
                                    "modified_section", "missing_section", "duplicate_section"])
def test_runner_refuses_incomplete_reservation(tmp_path, change):
    store = ProjectionStore()
    repo, base, head = git_fixture(tmp_path, multiple=change.endswith("_section"))
    def mutate(body):
        if change == "partial":
            body["diff"] = body["diff"].replace("+x = 2", "")
        if change == "result_truncated":
            body["result_output_truncated"] = True
        if change.endswith("_section"):
            start = body["diff"].index("diff --git a/README.md")
            end = body["diff"].index("\n\n", start)
            section = body["diff"][start:end]
            replacement = {
                "modified_section": section.replace("+after", "+after "),
                "missing_section": "",
                "duplicate_section": section + "\n" + section,
            }[change]
            body["diff"] = body["diff"][:start] + replacement + body["diff"][end:]
    reserve(store, repo, base, base if change == "wrong_head" else head,
            mutate=mutate, withhold=change == "withhold")
    assert not store.db.execute("SELECT * FROM runner_review_evidence").fetchone()


def test_reservation_without_jq(tmp_path):
    tools = tmp_path / "bin"
    tools.mkdir()
    for name in ("bash", "cat", "cut", "git", "iconv", "python3", "sha256sum"):
        (tools / name).symlink_to(shutil.which(name, path=FIXTURE_PATH))
    store = ProjectionStore()
    repo, base, head = git_fixture(tmp_path, multiple=True)
    body, raw = reserve(store, repo, base, head, path=str(tools))
    saved = store.db.execute("SELECT * FROM runner_review_evidence").fetchone()
    assert saved is not None
    assert saved["diff_sha256"] == sha(raw)
    assert saved["wire_sha256"] == evidence.payload_digest(body)


@pytest.mark.asyncio
async def test_duplicate_delivery_and_restart_do_not_create_another_review(reviewed):
    store, _, body, _, model = reviewed
    req = api.AsyncCodeReviewRequest(**body)
    await api.create_code_review_request(req)
    job, review = await complete(reviewed)
    assert continuation.build_continuation_card_candidate(job=job, review=review)
    await api.create_code_review_request(req)
    assert await api._resume_stored_request(req.request_id) == "completed"
    await api._execute_review_request(req.request_id)
    model.assert_awaited_once()
    assert store.db.execute("SELECT count(*) FROM code_reviews").fetchone()[0] == 1
    assert store.db.execute("SELECT review_id FROM runner_review_evidence").fetchone()[0] == review["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("updates", [{"needs_retry": True}, {"issues": ["unsafe"]}, {"flag_category": "CODE_QUALITY"}])
async def test_unclean_approve_cannot_bind(reviewed, updates):
    model = reviewed[-1]
    model.return_value = json.dumps({**json.loads(model.return_value), **updates})
    job, review = await complete(reviewed)
    assert continuation.build_continuation_card_candidate(job=job, review=review) is None
    assert reviewed[0].db.execute("SELECT review_id FROM runner_review_evidence").fetchone()[0] is None


@pytest.mark.asyncio
async def test_retried_request_cannot_bind(reviewed):
    store, _, body, _, _ = reviewed
    await api.create_code_review_request(api.AsyncCodeReviewRequest(**body))
    store.db.execute("UPDATE code_review_requests SET attempts=1,status='failed'")
    assert await api._resume_stored_request(UUID(REQUEST_ID)) == "queued"
    job, review = await complete(reviewed)
    assert continuation.build_continuation_card_candidate(job=job, review=review) is None
    assert store.db.execute("SELECT review_id FROM runner_review_evidence").fetchone()[0] is None


@pytest.mark.asyncio
async def test_card_changed_after_claim_is_rejected(reviewed, patch_integration, monkeypatch):
    from app.services import e2e_verify

    store = reviewed[0]
    job, review = await complete(reviewed)
    store.add_card(continuation.build_continuation_card_candidate(job=job, review=review))
    patch_integration(store)

    async def swap(**kwargs):
        store.db.execute("""UPDATE agent_permission_requests SET approval_scope =
            json_set(approval_scope,'$.exec_input.review_id',gen_random_uuid())""")

    async def gate(conn, **kwargs):
        await swap(**kwargs)

    monkeypatch.setattr(e2e_verify, "apply_screen_approval_gate", gate)
    result = await execution.execute_approved_card(CARD, TENANT)
    assert result == {"status": "failed", "reason": "approval_card_claim_lost"}
    assert store.db.execute("SELECT status FROM pipeline_jobs").fetchone()[0] == "awaiting_approval"
    assert store.db.execute("SELECT consumed_at FROM runner_review_evidence").fetchone()[0] is None


def test_runner_records_after_adding_result_before_http():
    script = (ROOT / "scripts/pipeline-runner.sh").read_text()
    start = script.index('log "  AI_REVIEW job=$job_id"')
    output = script.index('evidence_body=$(review_body_with_current_result', start)
    reserve = script.index('record_runner_review_evidence "$review_body"', output)
    send = script.index('curl -4 -s --http1.1', start)
    assert output < reserve < send


@pytest.mark.parametrize("script_name", ["pipeline-runner.sh", "pipeline-runner.sh.local"])
@pytest.mark.parametrize("change", [
    "none", "pid", "request", "commit", "host", "epoch", "status", "phase", "job",
    "wrong_uuid", "db_failure", "missing_epoch",
])
def test_review_request_owner_before_send(script_name, change):
    script = (ROOT / "scripts" / script_name).read_text()
    capture = script.index('local _job_runner_pid="$BASHPID"')
    owner = script.index('local review_owner_sql=', capture)
    request = script.index('local review_attempt=0', owner)
    send = script.index('review_http_code=$(echo "$review_response"', request)
    # Run the actual command substitution and POST with only the external effects mocked.
    job = (
        script[capture:script.index('local _worker_nice_cmd=', capture)]
        + script[owner:script.index('if [[ -n "$git_diff"', owner)]
        + script[request:send]
    )
    mock_db = """
import sqlite3, sys
sql, pid, request, change = sys.argv[1:]
row = dict(job_id='runner-aabbccdd', runner_pid=int(pid), runner_host='test-host',
           commit_hash='a'*40, started_at=123456, review_request_id=request,
           status='running', phase='ai_review')
other_uuid = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
changes = dict(pid=dict(runner_pid=-1), request=dict(review_request_id=other_uuid),
               commit=dict(commit_hash='b'*40), host=dict(runner_host='other'),
               epoch=dict(started_at=123457), status=dict(status='done'),
               phase=dict(phase='other'), job=dict(job_id='other'))
row.update(changes.get(change, {}))
db = sqlite3.connect(':memory:')
db.execute('CREATE TABLE pipeline_jobs (job_id, runner_pid, runner_host, commit_hash, '
           'started_at, review_request_id, status, phase)')
db.execute('INSERT INTO pipeline_jobs VALUES (?,?,?,?,?,?,?,?)', tuple(row.values()))
sql = sql.replace('$esc$', "'").replace('::uuid', '')
sql = sql.replace('(extract(epoch FROM started_at)*1000000)::bigint', 'started_at')
result = db.execute(sql).fetchone()
if result:
    print(other_uuid if change == 'wrong_uuid' else result[0])
sys.exit(change == 'db_failure')
"""
    harness = runner_functions("sql_escape") + """
        job_id="$1" approval_commit_sha="$2" RUNNER_HOST_NAME=test-host
        db_update() { :; }
        db_exec() {
            if [[ "$1" == 'SELECT (extract(epoch FROM started_at)'* ]]; then
                [[ "$change" != missing_epoch ]] || return 1
                echo 123456
                return
            fi
            printf 'owner=%s lookup=%s SQL=%s\\n' "$_job_runner_pid" "$BASHPID" "$1" >&3
            python3 -c "$mock_db" "$1" "$_job_runner_pid" "$review_request_id" "$change"
        }
        log() { printf '%s\\n' "$1"; }
        _release_work_lock() { echo released; }
        jq() { echo '{}'; }
        revert_of_verified_json() { return 1; }
        review_body_with_current_result() { echo "$1"; }
        record_runner_review_evidence() { :; }
        curl() { echo sent >&3; echo 202; }
        exec 3>&1
        run_job() {
    """ + job + """
                break
            done
        }
        run_job
    """
    result = subprocess.run(
        ["bash", "-c", harness, "fixture", JOB, integration_tests.SHA],
        env={"PATH": FIXTURE_PATH, "mock_db": mock_db, "change": change},
        capture_output=True, text=True, timeout=10,
    )
    if change == "none":
        assert result.returncode == 0, result.stdout
        assert result.stdout.splitlines().count("sent") == 1, result.stdout
    else:
        assert result.returncode == 1 and "sent" not in result.stdout, result.stdout
        assert "AI_REVIEW_REQUEST_OWNERSHIP_LOST" in result.stdout
        assert "released" in result.stdout
