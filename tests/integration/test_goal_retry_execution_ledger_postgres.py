"""재작업 실행 장부를 실제 PostgreSQL 에서 검증한다 (T4/T5/T6/T10/T12/T14/T15).

이름이 `_test` 로 끝나는 일회용 DB 가 아니면 건너뛴다. 테스트마다 별도 스키마를 만들고 지운다.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

import asyncpg
import pytest

ROOT = Path(__file__).parents[2]
TENANT_A = uuid.UUID("00000000-0000-0000-0000-00000000000a")
TENANT_B = uuid.UUID("00000000-0000-0000-0000-00000000000b")
MS_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
MS_B = uuid.UUID("22222222-2222-2222-2222-222222222222")


def _dsn() -> str:
    url = os.environ.get("AADS_RETRY_LEDGER_TEST_DATABASE_URL") or os.environ.get("AADS_DRAFT_TEST_DATABASE_URL")
    database = urlparse(url).path.removeprefix("/") if url else os.environ.get("PGDATABASE", "")
    if not url or not database.endswith("_test"):
        pytest.skip("A disposable *_test PostgreSQL database URL is required")
    return url


async def _connect(dsn: str, schema: str | None = None):
    kwargs = {"server_settings": {"search_path": f"{schema}, public"}} if schema else {}
    return await asyncio.wait_for(asyncpg.connect(dsn, **kwargs), timeout=5)


async def _make_schema(dsn: str) -> str:
    schema = f"retry_ledger_{uuid.uuid4().hex}"
    conn = await _connect(dsn)
    try:
        await conn.execute(f"CREATE SCHEMA {schema}")
        await conn.execute(f"SET search_path TO {schema}, public")
        await conn.execute("""
            CREATE TABLE tenants (id uuid PRIMARY KEY);
            CREATE TABLE milestones (id uuid PRIMARY KEY, tenant_id uuid NOT NULL);
            CREATE TABLE pipeline_jobs (job_id text PRIMARY KEY, tenant_id uuid, instruction text);
            CREATE TABLE goal_task_links (
                id uuid PRIMARY KEY DEFAULT gen_random_uuid(), milestone_id uuid, task_id text,
                tenant_id uuid, created_at timestamptz DEFAULT now());
            CREATE TABLE chat_deferred_reactions (
                id uuid PRIMARY KEY DEFAULT gen_random_uuid(), session_id uuid NOT NULL,
                system_message text, dedupe_key text, status text NOT NULL DEFAULT 'pending',
                created_at timestamptz NOT NULL DEFAULT now());
        """)
        await conn.execute("INSERT INTO tenants VALUES ($1), ($2)", TENANT_A, TENANT_B)
        await conn.execute("INSERT INTO milestones VALUES ($1, $2), ($3, $4)", MS_A, TENANT_A, MS_B, TENANT_B)
        await conn.execute((ROOT / "migrations/20261014_goal_retry_execution_ledger.sql").read_text())
    finally:
        await conn.close()
    return schema


async def _drop_schema(dsn: str, schema: str) -> None:
    conn = await _connect(dsn)
    try:
        await conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    finally:
        await conn.close()


def _retry_instruction(link: str, milestone: uuid.UUID = MS_A) -> str:
    return f"GOAL_ID: g\nMILESTONE_ID: {milestone}\nRETRY_OF_LINK: {link}\nREMEDIATION_PURPOSE: failed_link_retry\n"


async def _job(conn, job_id: str, tenant: uuid.UUID, instruction: str) -> None:
    await conn.execute("INSERT INTO pipeline_jobs VALUES ($1, $2, $3)", job_id, tenant, instruction)


async def _charge(conn, job_id: str, cap: int = 2) -> dict:
    import json
    return json.loads(await conn.fetchval("SELECT charge_goal_retry_execution($1, $2)::text", job_id, cap))


def _run(coro_factory):
    async def runner():
        dsn = _dsn()
        schema = await _make_schema(dsn)
        try:
            await coro_factory(dsn, schema)
        finally:
            await _drop_schema(dsn, schema)
    asyncio.run(runner())


def test_charge_is_idempotent_capped_and_isolated_per_lineage_and_tenant():
    async def scenario(dsn, schema):
        conn = await _connect(dsn, schema)
        try:
            await _job(conn, "runner-aaaaaaa1", TENANT_A, "원래 실패 작업")
            await _job(conn, "runner-bbbbbbb1", TENANT_A, "다른 실패 작업")
            for i in (1, 2, 3):
                await _job(conn, f"runner-rework{i}", TENANT_A, _retry_instruction("runner-aaaaaaa1"))
            await _job(conn, "runner-other1", TENANT_A, _retry_instruction("runner-bbbbbbb1"))
            await _job(conn, "runner-plain1", TENANT_A, "재작업 아님 — 본문에 RETRY_OF_LINK: runner-aaaaaaa1 언급")
            # 같은 id 패턴이 다른 테넌트에도 있다 (T10)
            await _job(conn, "runner-tenantb", TENANT_B, _retry_instruction("runner-aaaaaaa1", MS_B))

            assert (await _charge(conn, "runner-plain1"))["outcome"] == "not_retry"
            first = await _charge(conn, "runner-rework1")
            assert first["outcome"] == "charged" and first["slot"] == 1  # T4
            again = await _charge(conn, "runner-rework1")
            assert again["outcome"] == "already_charged"  # T5
            assert (await _charge(conn, "runner-rework2"))["slot"] == 2
            blocked = await _charge(conn, "runner-rework3")
            assert blocked["outcome"] == "cap_exceeded" and blocked["used"] == 2  # 3번째는 사전 차단
            assert (await _charge(conn, "runner-rework3", 99))["outcome"] == "cap_exceeded"  # T14
            assert (await _charge(conn, "runner-other1"))["outcome"] == "charged"  # T6: 다른 계보는 독립
            assert (await _charge(conn, "runner-tenantb"))["outcome"] == "charged"  # T10: 다른 테넌트 독립
            rows = await conn.fetch("SELECT tenant_id, count(*) AS n FROM goal_retry_executions GROUP BY tenant_id")
            assert {r["tenant_id"]: r["n"] for r in rows} == {TENANT_A: 3, TENANT_B: 1}
            assert await conn.fetchval("SELECT count(*) FROM goal_retry_executions WHERE job_id = 'runner-rework3'") == 0
        finally:
            await conn.close()
    _run(scenario)


def test_tenant_and_scope_failures_fail_closed():
    async def scenario(dsn, schema):
        conn = await _connect(dsn, schema)
        try:
            await _job(conn, "runner-notenant", None, _retry_instruction("runner-aaaaaaa1"))
            await _job(conn, "runner-foreignms", TENANT_A, _retry_instruction("runner-aaaaaaa1", MS_B))
            await _job(conn, "runner-noms", TENANT_A, "RETRY_OF_LINK: runner-aaaaaaa1\n")
            assert (await _charge(conn, "runner-missing"))["outcome"] == "job_not_found"
            assert (await _charge(conn, "runner-notenant"))["outcome"] == "tenant_missing"
            assert (await _charge(conn, "runner-foreignms"))["outcome"] == "scope_mismatch"
            assert (await _charge(conn, "runner-noms"))["outcome"] == "milestone_missing"
            assert await conn.fetchval("SELECT count(*) FROM goal_retry_executions") == 0
        finally:
            await conn.close()
    _run(scenario)


def test_rework_of_a_rework_shares_the_root_lineage():
    async def scenario(dsn, schema):
        conn = await _connect(dsn, schema)
        try:
            await _job(conn, "runner-root0001", TENANT_A, "원래 실패")
            await _job(conn, "runner-chain001", TENANT_A, _retry_instruction("runner-root0001"))
            await _job(conn, "runner-chain002", TENANT_A, _retry_instruction("runner-chain001"))
            await _job(conn, "runner-chain003", TENANT_A, _retry_instruction("runner-chain002"))
            assert (await _charge(conn, "runner-chain001"))["lineage"] == "runner-root0001"
            assert (await _charge(conn, "runner-chain002"))["lineage"] == "runner-root0001"
            assert (await _charge(conn, "runner-chain003"))["outcome"] == "cap_exceeded"
        finally:
            await conn.close()
    _run(scenario)


def test_concurrent_charges_never_exceed_the_cap():
    async def scenario(dsn, schema):
        setup = await _connect(dsn, schema)
        try:
            await _job(setup, "runner-root0002", TENANT_A, "원래 실패")
            ids = [f"runner-race{i:04d}" for i in range(12)]
            for job_id in ids:
                await _job(setup, job_id, TENANT_A, _retry_instruction("runner-root0002"))
        finally:
            await setup.close()

        async def one(job_id):
            conn = await _connect(dsn, schema)
            try:
                return await _charge(conn, job_id)
            finally:
                await conn.close()

        # 같은 job 을 여러 번 + 서로 다른 job 을 동시에 (T5 + T15)
        results = await asyncio.gather(*[one(j) for j in ids for _ in range(2)])
        outcomes = [r["outcome"] for r in results]
        assert outcomes.count("charged") == 2
        check = await _connect(dsn, schema)
        try:
            assert await check.fetchval("SELECT count(*) FROM goal_retry_executions") == 2
            assert await check.fetchval("SELECT count(DISTINCT job_id) FROM goal_retry_executions") == 2
        finally:
            await check.close()
    _run(scenario)


def test_unique_constraints_reject_direct_overcharge():
    async def scenario(dsn, schema):
        conn = await _connect(dsn, schema)
        try:
            await conn.execute(
                "INSERT INTO goal_retry_executions (tenant_id, milestone_id, lineage, job_id, slot) "
                "VALUES ($1, $2, 'L', 'j1', 1), ($1, $2, 'L', 'j2', 2)", TENANT_A, MS_A)
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute(
                    "INSERT INTO goal_retry_executions (tenant_id, milestone_id, lineage, job_id, slot) "
                    "VALUES ($1, $2, 'L', 'j3', 2)", TENANT_A, MS_A)
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(
                    "INSERT INTO goal_retry_executions (tenant_id, milestone_id, lineage, job_id, slot) "
                    "VALUES ($1, $2, 'L', 'j4', 3)", TENANT_A, MS_A)
        finally:
            await conn.close()
    _run(scenario)


def test_windowed_enqueue_never_reuses_a_terminal_queue(monkeypatch):
    from app.services import chat_service

    async def scenario(dsn, schema):
        conn = await _connect(dsn, schema)
        session = uuid.uuid4()

        class Pool:
            @asynccontextmanager
            async def acquire(self):
                yield conn

        monkeypatch.setattr(chat_service, "get_pool", lambda: Pool())
        monkeypatch.setattr(chat_service, "_safe_reaction_message", lambda _sid, message: message)
        try:
            first = await chat_service.enqueue_next_step_reaction(
                str(session), "본문", dedupe_key="next_step:auto:k", reuse_seconds=900)
            assert first["created"] is True
            live = await chat_service.enqueue_next_step_reaction(
                str(session), "본문", dedupe_key="next_step:auto:k", reuse_seconds=900)
            assert live["created"] is False and live["queue_id"] == first["queue_id"]

            for dead in ("skipped_stale", "failed", "cancelled"):  # T2/T12
                await conn.execute("UPDATE chat_deferred_reactions SET status = $1 WHERE id = $2::uuid",
                                   dead, first["queue_id"])
                fresh = await chat_service.enqueue_next_step_reaction(
                    str(session), "본문", dedupe_key="next_step:auto:k", reuse_seconds=900)
                assert fresh["created"] is True and fresh["queue_id"] != first["queue_id"]
                await conn.execute("UPDATE chat_deferred_reactions SET status = 'completed' WHERE id = $1::uuid",
                                   fresh["queue_id"])
                first = fresh
            # 승인 배치(reuse_seconds=0) 의 무기한 창 의미는 그대로다
            batch = await chat_service.enqueue_next_step_reaction(
                str(session), "본문", dedupe_key="next_step:batch:k")
            await conn.execute("UPDATE chat_deferred_reactions SET status = 'failed' WHERE id = $1::uuid",
                               batch["queue_id"])
            again = await chat_service.enqueue_next_step_reaction(
                str(session), "본문", dedupe_key="next_step:batch:k")
            assert again["created"] is False and again["queue_id"] == batch["queue_id"]
        finally:
            await conn.close()
    _run(scenario)


def test_simultaneous_exhaustion_records_one_lead_request_and_isolates_tenants(monkeypatch):
    from app.services import goal_failure_retry as gfr
    from app.services import goal_retry_exhaust_triage as triage
    from app.services import next_step_proposals

    propose_calls = []

    async def forbidden_propose(**kwargs):
        propose_calls.append(kwargs)
        raise AssertionError("동시 소진 시 propose 를 호출하면 안 된다")

    monkeypatch.setattr(next_step_proposals, "propose", forbidden_propose)
    monkeypatch.setattr(gfr, "_MILESTONE_FAILURE_MAX", 4)

    async def scenario(dsn, schema):
        # 운영 _table_exists 의 public 스키마 한정 격리를 유지하되, 일회용 테스트 스키마만 명시 조회한다.
        async def _schema_table_exists(conn) -> bool:
            return bool(await conn.fetchval(f"SELECT to_regclass('{schema}.{triage._TABLE}')"))

        monkeypatch.setattr(triage, "_table_exists", _schema_table_exists)
        conn = await _connect(dsn, schema)
        try:
            await conn.execute("""
                ALTER TABLE milestones
                    ADD COLUMN goal_id uuid,
                    ADD COLUMN title text DEFAULT 'M',
                    ADD COLUMN evidence jsonb DEFAULT '{}'::jsonb,
                    ADD COLUMN owner_session_id uuid,
                    ADD COLUMN owner_role_key text,
                    ADD COLUMN status text DEFAULT 'blocked',
                    ADD COLUMN dispatch_note text,
                    ADD COLUMN updated_at timestamptz DEFAULT now();
                ALTER TABLE pipeline_jobs
                    ADD COLUMN project text DEFAULT 'AADS',
                    ADD COLUMN status text DEFAULT 'error',
                    ADD COLUMN phase text DEFAULT 'error',
                    ADD COLUMN completed_at timestamptz DEFAULT now(),
                    ADD COLUMN updated_at timestamptz DEFAULT now(),
                    ADD COLUMN created_at timestamptz DEFAULT now();
                ALTER TABLE goal_task_links
                    ADD COLUMN task_type text DEFAULT 'pipeline_job',
                    ADD COLUMN link_state text DEFAULT 'active',
                    ADD COLUMN superseded_by text,
                    ADD COLUMN goal_id uuid,
                    ADD COLUMN status text DEFAULT 'failed';
                CREATE TABLE goals (
                    id uuid PRIMARY KEY,
                    tenant_id uuid NOT NULL,
                    owner_session_id uuid,
                    status text DEFAULT 'blocked',
                    updated_at timestamptz DEFAULT now()
                );
                CREATE TABLE pipeline_runner_events (
                    job_id text,
                    tenant_id uuid,
                    project text,
                    event_type text,
                    status text,
                    phase text,
                    metadata jsonb
                );
            """)
            await conn.execute((ROOT / "migrations/20261106_goal_retry_exhaust_requests.sql").read_text())
            await conn.execute((ROOT / "migrations/20261130_goal_retry_cap_exceptions.sql").read_text())

            goal_a = uuid.UUID("aaaaaaaa-0000-0000-0000-000000000001")
            goal_b = uuid.UUID("bbbbbbbb-0000-0000-0000-000000000002")
            ms_closed = uuid.UUID("33333333-3333-3333-3333-333333333333")
            ms_cancelled = uuid.UUID("44444444-4444-4444-4444-444444444444")
            ms_only = uuid.UUID("55555555-5555-5555-5555-555555555555")

            await conn.execute(
                "INSERT INTO goals (id, tenant_id) VALUES ($1, $2), ($3, $4)",
                goal_a, TENANT_A, goal_b, TENANT_B,
            )
            await conn.execute("UPDATE milestones SET goal_id = $1, status = 'blocked' WHERE id = $2", goal_a, MS_A)
            await conn.execute("UPDATE milestones SET goal_id = $1, status = 'blocked' WHERE id = $2", goal_b, MS_B)
            await conn.execute(
                "INSERT INTO milestones (id, tenant_id, goal_id, status) VALUES "
                "($1, $2, $3, 'completed'), ($4, $2, $3, 'cancelled'), ($5, $2, $3, 'blocked')",
                ms_closed, TENANT_A, goal_a, ms_cancelled, ms_only,
            )

            # Tenant A MS_A: 계보(2/2) + 마일스톤 실패(4/4) 동시 소진 + 미소비 예외 1건 대기
            await conn.execute(
                "INSERT INTO pipeline_jobs (job_id, tenant_id, instruction) VALUES ($1, $2, $3)",
                "runner-root0001", TENANT_A, "원본 실패 작업",
            )
            for i in range(1, 5):
                jid = f"runner-fail000{i}"
                inst = _retry_instruction("runner-root0001", MS_A) if i <= 2 else "독립 실패"
                await conn.execute(
                    "INSERT INTO pipeline_jobs (job_id, tenant_id, instruction) VALUES ($1, $2, $3)",
                    jid, TENANT_A, inst,
                )
                await conn.execute(
                    "INSERT INTO goal_task_links (milestone_id, task_id, tenant_id, task_type, status) "
                    "VALUES ($1, $2, $3, 'pipeline_job', 'failed')",
                    MS_A, jid, TENANT_A,
                )
            await conn.execute("UPDATE goal_task_links SET goal_id=$1 WHERE milestone_id=$2", goal_a, MS_A)
            assert (await _charge(conn, "runner-fail0001"))["outcome"] == "charged"
            assert (await _charge(conn, "runner-fail0002"))["outcome"] == "charged"
            await conn.execute(
                "INSERT INTO goal_retry_cap_exceptions (tenant_id, milestone_id, lineage, approved_by, approval_ref, reason) "
                "VALUES ($1, $2, 'runner-root0001', 'CEO', 'ref-1', 'keep untouched')",
                TENANT_A, MS_A,
            )

            # 주간 보고에서 읽은 실패가 잠금 획득 전 해제·승계되면 판단 요청을 만들지 않는다.
            async def check_stale(job_id):
                result = await gfr.ensure_retry_candidate(
                    conn, milestone_id=str(MS_A), goal_id=str(goal_a),
                    failed_task_id=job_id, reason="linked_task_failed",
                )
                assert not result["created"] and result["why"] == "milestone_failure_limit"
                assert not await conn.fetchval("SELECT count(*) FROM goal_retry_exhaust_requests")
                assert not await conn.fetchval("SELECT dispatch_note FROM milestones WHERE id=$1", MS_A)
                assert propose_calls == []

            await check_stale("runner-root0001")  # 장부에는 있지만 이 단계에 연결되지 않은 작업
            await conn.execute("UPDATE goal_task_links SET link_state='detached' WHERE task_id='runner-fail0002'")
            await check_stale("runner-fail0002")
            await conn.execute("UPDATE goal_task_links SET link_state='active', superseded_by='runner-superseding' "
                               "WHERE task_id='runner-fail0002'")
            await check_stale("runner-fail0002")
            await conn.execute("UPDATE goal_task_links SET superseded_by=NULL WHERE task_id='runner-fail0002'")
            await conn.execute(
                "INSERT INTO pipeline_jobs (job_id, tenant_id, instruction, status) VALUES ($1, $2, $3, 'running')",
                "runner-next0001", TENANT_A, _retry_instruction("runner-fail0002", MS_A),
            )
            await check_stale("runner-fail0002")
            await conn.execute("UPDATE pipeline_jobs SET status='done', phase='done' WHERE job_id='runner-next0001'")
            await check_stale("runner-fail0002")
            await conn.execute("UPDATE pipeline_jobs SET status='error', phase='error' WHERE job_id='runner-next0001'")

            first = await gfr.ensure_retry_candidate(
                conn, milestone_id=str(MS_A), goal_id=str(goal_a),
                failed_task_id="runner-fail0002", reason="linked_task_failed",
            )
            assert first["created"] is False
            assert first["why"] == "milestone_failure_limit"
            assert first["milestone_failure_exhausted"] is True
            assert first["lineage_retry_exhausted"] is True
            assert first["exhaustion_reasons"] == ["milestone_failure_limit", "retry_exhausted"]
            assert first["triage_request"] == "recorded"
            assert first["lineage"] == "runner-root0001"
            assert first["executions"] == 2
            assert propose_calls == []
            assert await conn.fetchval("SELECT count(*) FROM goal_retry_exhaust_requests WHERE kind = 'lead'") == 1
            assert await conn.fetchval("SELECT count(*) FROM goal_retry_cap_exceptions WHERE consumed_at IS NOT NULL") == 0
            assert await conn.fetchval("SELECT evidence FROM milestones WHERE id = $1", MS_A) == "{}"

            # 반복 호출: 여전히 1건
            second = await gfr.ensure_retry_candidate(
                conn, milestone_id=str(MS_A), goal_id=str(goal_a),
                failed_task_id="runner-fail0002", reason="linked_task_failed",
            )
            assert second["triage_request"] == "exists"
            assert await conn.fetchval("SELECT count(*) FROM goal_retry_exhaust_requests WHERE kind = 'lead'") == 1

            # 완료/취소 마일스톤: 판단 요청 미생성
            for ms_id, expected in ((ms_closed, "skipped_completed"), (ms_cancelled, "skipped_cancelled")):
                for i in range(4):
                    jid = f"runner-cl{str(ms_id)[:4]}{i}"
                    await conn.execute(
                        "INSERT INTO pipeline_jobs (job_id, tenant_id, instruction) VALUES ($1, $2, $3)",
                        jid, TENANT_A, "닫힌 실패",
                    )
                    await conn.execute(
                        "INSERT INTO goal_task_links (milestone_id, task_id, tenant_id, task_type, status) "
                        "VALUES ($1, $2, $3, 'pipeline_job', 'failed')",
                        ms_id, jid, TENANT_A,
                    )
                await conn.execute(
                    "INSERT INTO goal_retry_executions (tenant_id, milestone_id, lineage, job_id, slot) "
                    "VALUES ($1, $2, 'closed-lin', $3, 1), ($1, $2, 'closed-lin', $4, 2)",
                    TENANT_A, ms_id, f"ex1-{ms_id}", f"ex2-{ms_id}",
                )
                res_closed = await gfr.ensure_retry_candidate(
                    conn, milestone_id=str(ms_id), goal_id=str(goal_a),
                    failed_task_id="closed-lin", reason="linked_task_failed",
                )
                assert res_closed["triage_request"] == expected
            assert await conn.fetchval("SELECT count(*) FROM goal_retry_exhaust_requests") == 1

            # 단계만 소진(계보 미소진) 대조군: 판단 요청 미생성
            for i in range(4):
                jid = f"runner-mso000{i}"
                await conn.execute(
                    "INSERT INTO pipeline_jobs (job_id, tenant_id, instruction) VALUES ($1, $2, $3)",
                    jid, TENANT_A, "단계 실패",
                )
                await conn.execute(
                    "INSERT INTO goal_task_links (milestone_id, task_id, tenant_id, task_type, status) "
                    "VALUES ($1, $2, $3, 'pipeline_job', 'failed')",
                    ms_only, jid, TENANT_A,
                )
            res_ms_only = await gfr.ensure_retry_candidate(
                conn, milestone_id=str(ms_only), goal_id=str(goal_a),
                failed_task_id="runner-mso0000", reason="linked_task_failed",
            )
            assert res_ms_only["why"] == "milestone_failure_limit"
            assert res_ms_only["lineage_retry_exhausted"] is False
            assert "triage_request" not in res_ms_only
            assert await conn.fetchval("SELECT count(*) FROM goal_retry_exhaust_requests") == 1

            # 타 tenant B 격리: 동일 lineage 이름이어도 A와 독립으로 기록
            for i in range(4):
                jid = f"runner-tb0000{i}"
                await conn.execute(
                    "INSERT INTO pipeline_jobs (job_id, tenant_id, instruction) VALUES ($1, $2, $3)",
                    jid, TENANT_B, "B 실패",
                )
                await conn.execute(
                    "INSERT INTO goal_task_links (milestone_id, task_id, tenant_id, task_type, status) "
                    "VALUES ($1, $2, $3, 'pipeline_job', 'failed')",
                    MS_B, jid, TENANT_B,
                )
            await conn.execute(
                "INSERT INTO goal_retry_executions (tenant_id, milestone_id, lineage, job_id, slot) "
                "VALUES ($1, $2, 'runner-root0001', 'tb-ex1', 1), ($1, $2, 'runner-root0001', 'tb-ex2', 2)",
                TENANT_B, MS_B,
            )
            await conn.execute("UPDATE goal_task_links SET goal_id=$1 WHERE milestone_id=$2", goal_b, MS_B)
            # A의 원본 ID와 B 장부의 계보명이 겹쳐도 B의 실패 링크 없이 요청할 수 없다.
            res_b = await gfr.ensure_retry_candidate(
                conn, milestone_id=str(MS_B), goal_id=str(goal_b),
                failed_task_id="runner-root0001", reason="linked_task_failed",
            )
            assert "triage_request" not in res_b
            assert await conn.fetchval("SELECT count(*) FROM goal_retry_exhaust_requests") == 1
            await conn.execute(
                "UPDATE pipeline_jobs SET instruction=$1 WHERE job_id='runner-tb00000'",
                _retry_instruction("runner-root0001", MS_B),
            )
            res_b = await gfr.ensure_retry_candidate(
                conn, milestone_id=str(MS_B), goal_id=str(goal_b),
                failed_task_id="runner-tb00000", reason="linked_task_failed",
            )
            assert res_b["triage_request"] == "recorded"
            rows = await conn.fetch(
                "SELECT tenant_id, count(*) AS n FROM goal_retry_exhaust_requests GROUP BY tenant_id",
            )
            assert {r["tenant_id"]: r["n"] for r in rows} == {TENANT_A: 1, TENANT_B: 1}
        finally:
            await conn.close()
    _run(scenario)
