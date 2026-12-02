"""Controlled DB boundary: real API insert/hash/executor/resume implementations."""
import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import json

import pytest
from fastapi import FastAPI, HTTPException
import httpx

from app.api import code_review as api
from app.core import db_pool
from tests.unit.test_code_reviewer_result_evidence import DIFF, final_llm


class MemoryConnection:
    def __init__(self):
        self.rows = {}
        self.queries = []

    def acquire(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def fetchval(self, query, *args):
        self.queries.append((query, args))
        assert 'INSERT INTO code_review_requests' in query
        rid = args[0]
        if rid in self.rows:
            return None
        now = datetime.now(timezone.utc)
        self.rows[rid] = dict(job_id=args[1], project=args[2], diff=args[3], instruction=args[4],
                              files_changed=json.loads(args[5]), payload_sha256=args[6],
                              revert_of_verified=json.loads(args[7]) if len(args) > 7 else None,
                              result_evidence=json.loads(args[8]) if len(args) > 8 else None,
                              result_output=args[9] if len(args) > 9 else None,
                              created_at=now, started_at=now, updated_at=now, attempts=0, status='queued')
        return rid

    async def fetchrow(self, query, *args):
        self.queries.append((query, args))
        assert 'pipeline_jobs' not in query
        row = self.rows.get(args[0])
        if not row:
            return None
        if "SET status='running'" in query:
            if row['status'] != 'queued':
                return None
            row.update(status='running', attempts=row['attempts'] + 1)
        elif "SET status='queued'" in query:
            row['status'] = 'queued'
        if query.lstrip().startswith('SELECT request_id, job_id'):
            # Emulate PostgreSQL SELECT projection, not SELECT *.
            fields = ('request_id job_id project status verdict score feedback issues flag_category '
                      'failure_stage needs_retry model_used error_detail attempts created_at started_at '
                      'completed_at updated_at').split()
            return {key: (args[0] if key == 'request_id' else row.get(key)) for key in fields}
        return deepcopy(row)

    async def execute(self, query, *args):
        self.queries.append((query, args))
        assert 'pipeline_jobs' not in query
        self.rows[args[0]]['status'] = 'completed' if "status='completed'" in query else 'failed'


@pytest.mark.asyncio
async def test_async_persists_sanitized_payload_conflict_and_restart(monkeypatch, final_llm, caplog):  # noqa: F811
    conn = MemoryConnection()
    monkeypatch.setattr(db_pool, 'get_pool', lambda: conn)
    scheduled = []
    monkeypatch.setattr(api, '_schedule_review_request', scheduled.append)
    rid = api.uuid4()
    secret = ''.join(('synthe', 'tic-pe', 'rsiste', 'nce-se', 'cret-1', '234567'))
    raw = 'CURRENT_RESULT\nPASSWORD=' + secret + '\n' + 'tail' * 9000
    values = dict(request_id=rid, job_id='runner-durable', project='AADS', diff=DIFF,
                  instruction='check', result_output=raw)
    req = api.AsyncCodeReviewRequest(**values)
    app = FastAPI()
    app.include_router(api.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        first = await client.post('/api/v1/review/code-diff/requests', json=json.loads(json.dumps(values, default=str)))
        again = await client.post('/api/v1/review/code-diff/requests', json=json.loads(json.dumps(values, default=str)))
        assert first.status_code == again.status_code == 202
        assert first.json()['request_id'] == again.json()['request_id']
    stored = deepcopy(conn.rows[rid]['result_evidence'])
    assert conn.rows[rid]['result_output'] == stored['body']
    assert secret not in json.dumps(stored)
    assert secret not in repr(conn.queries)
    with pytest.raises(HTTPException) as exc:
        await api.create_code_review_request(api.AsyncCodeReviewRequest(**dict(values, result_output='different')))
    assert exc.value.status_code == 409
    assert conn.rows[rid]['result_evidence'] == stored
    # Drop caller model, mark old worker failed; resume must load ONLY saved payload.
    del req, values, raw
    conn.rows[rid]['status'] = 'failed'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        resumed = await client.post(f'/api/v1/review/code-diff/requests/{rid}/resume')
        assert resumed.status_code == 202
    api._review_concurrency = asyncio.Semaphore(2)
    from app.services import code_reviewer
    original_review = code_reviewer.review_code_diff
    from unittest.mock import AsyncMock
    review_spy = AsyncMock(wraps=original_review)
    monkeypatch.setattr(code_reviewer, 'review_code_diff', review_spy)
    await api._execute_review_request(rid)
    assert review_spy.await_args.kwargs['result_evidence'] == stored
    assert 'result_output' not in review_spy.await_args.kwargs
    assert conn.rows[rid]['status'] == 'completed'
    prompt = final_llm.await_args.kwargs['prompt']
    assert 'CURRENT_RESULT' in prompt
    assert secret not in prompt + caplog.text
    assert json.dumps(stored, ensure_ascii=False, sort_keys=True) in prompt
    assert conn.rows[rid]['result_evidence'] == stored
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        polled = await client.get(f'/api/v1/review/code-diff/requests/{rid}')
        assert polled.status_code == 200
        assert 'result_evidence' not in polled.json()
        assert 'CURRENT_RESULT' not in polled.text


def test_legacy_payload_hash_and_null_row(monkeypatch, final_llm):  # noqa: F811
    import hashlib
    conn = MemoryConnection()
    monkeypatch.setattr(db_pool, 'get_pool', lambda: conn)
    monkeypatch.setattr(api, '_schedule_review_request', lambda _: None)
    args = dict(job_id='chat-old', project='AADS', diff=DIFF, instruction='', files_changed=[])
    legacy = hashlib.sha256(json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    for raw in [None, '']:
        req = api.AsyncCodeReviewRequest(**args, result_output=raw)
        assert api._payload_sha256(req) == legacy
        accepted = asyncio.run(api.create_code_review_request(req))
        assert conn.rows[accepted.request_id]['result_evidence'] is None
        api._review_concurrency = asyncio.Semaphore(2)
        asyncio.run(api._execute_review_request(accepted.request_id))
        assert conn.rows[accepted.request_id]['status'] == 'completed'
        assert 'worker_result.v1' not in final_llm.await_args.kwargs['prompt']
        assert '작업자 RESULT 미제공' in final_llm.await_args.kwargs['prompt']


def test_migration_first_repeat_and_existing_api_row_in_isolated_db(monkeypatch, final_llm):  # noqa: F811
    """Opt-in only: never infer a production DSN from DATABASE_URL."""
    import os
    from pathlib import Path
    from uuid import uuid4
    dsn = os.environ.get('REVIEW_EVIDENCE_TEST_DB_URL')
    if not dsn:
        pytest.skip('isolated REVIEW_EVIDENCE_TEST_DB_URL not configured; migration NOT verified')
    import asyncpg

    async def run():
        conn = await asyncpg.connect(dsn)
        schema = 'test_review_evidence_' + uuid4().hex
        transaction = conn.transaction()
        await transaction.start()
        try:
            await conn.execute(f'CREATE SCHEMA {schema}')
            await conn.execute(f'SET search_path TO {schema}')
            root = Path(__file__).resolve().parents[2]
            migration = (root / 'migrations/20261130_code_review_result_evidence.sql').read_text()
            # Real legacy schema, isolated in a fresh random test schema.
            await conn.execute('CREATE TABLE pipeline_jobs (job_id text PRIMARY KEY)')
            await conn.execute((root / 'migrations/177_code_review_async_requests.sql').read_text())
            await conn.execute('ALTER TABLE code_review_requests ADD COLUMN revert_of_verified jsonb')
            rid = uuid4()
            req = api.AsyncCodeReviewRequest(request_id=rid, job_id='old', project='AADS', diff=DIFF)
            legacy_hash = api._payload_sha256(req)
            await conn.execute(
                "INSERT INTO code_review_requests (request_id,job_id,project,diff,payload_sha256) "
                "VALUES ($1,$2,$3,$4,$5)", rid, 'old', 'AADS', DIFF, legacy_hash)
            await conn.execute(migration)
            output_migration = (root / 'migrations/20261202_code_review_result_output.sql').read_text()
            await conn.execute(output_migration)
            await conn.execute(output_migration)
            await conn.execute(migration)
            row = await conn.fetchrow('SELECT * FROM code_review_requests WHERE request_id=$1', rid)
            assert row['payload_sha256'] == legacy_hash
            assert row['result_evidence'] is None
            assert row['result_output'] is None

            class SingleConnection:
                def acquire(self):
                    return self

                async def __aenter__(self):
                    return conn

                async def __aexit__(self, *_):
                    pass

            monkeypatch.setattr(db_pool, 'get_pool', lambda: SingleConnection())
            monkeypatch.setattr(api, '_schedule_review_request', lambda _: None)
            # Same legacy hash/row is idempotent through the actual API handler.
            assert (await api.create_code_review_request(req)).request_id == rid
            api._review_concurrency = asyncio.Semaphore(2)
            from app.services import code_reviewer
            from unittest.mock import AsyncMock
            review_spy = AsyncMock(wraps=code_reviewer.review_code_diff)
            monkeypatch.setattr(code_reviewer, 'review_code_diff', review_spy)
            await api._execute_review_request(rid)
            assert review_spy.await_args.kwargs['result_output'] is None
            assert 'result_evidence' not in review_spy.await_args.kwargs
            assert await conn.fetchval('SELECT status FROM code_review_requests WHERE request_id=$1', rid) == 'completed'
            secret = 'synthetic-isolated-db-password-1234'
            newer = api.AsyncCodeReviewRequest(job_id='new', project='AADS', diff=DIFF,
                                              result_output='new result\nPASSWORD=' + secret)
            accepted = await api.create_code_review_request(newer)
            stored = await conn.fetchval('SELECT result_evidence::text FROM code_review_requests WHERE request_id=$1', accepted.request_id)
            assert secret not in stored
            await api._execute_review_request(accepted.request_id)
            polled = await api.get_code_review_request(accepted.request_id)
            assert 'result_evidence' not in polled
            assert polled['status'] == 'completed'
        finally:
            await transaction.rollback()
            await conn.close()

    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize('endpoint', ['/code-diff', '/code-diff/requests'])
async def test_oversized_mandatory_evidence_returns_422(endpoint, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail('invalid evidence must not reach DB or scheduling')

    monkeypatch.setattr(db_pool, 'get_pool', unexpected)
    monkeypatch.setattr(api, '_schedule_review_request', unexpected)
    app = FastAPI()
    app.include_router(api.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        response = await client.post('/api/v1/review' + endpoint, json={
            'job_id': 'invalid', 'project': 'AADS', 'diff': DIFF,
            'result_output': 'VERIFY_' + 'x' * 12000 + '\nPASSWORD=synthetic-budget-secret',
        })
    assert response.status_code == 422
    assert 'exceeds prompt budget' in response.json()['detail']
    assert 'synthetic-budget-secret' not in response.text


@pytest.mark.asyncio
async def test_sync_passes_prepared_evidence_only(monkeypatch, final_llm):  # noqa: F811
    from app.services import code_reviewer
    from unittest.mock import AsyncMock, Mock

    prepare_spy = Mock(wraps=code_reviewer.prepare_result_evidence)
    review_spy = AsyncMock(wraps=code_reviewer.review_code_diff)
    monkeypatch.setattr(code_reviewer, 'prepare_result_evidence', prepare_spy)
    monkeypatch.setattr(code_reviewer, 'review_code_diff', review_spy)
    req = api.CodeReviewRequest(job_id='chat-direct', project='AADS', diff=DIFF,
                                result_output='VERIFY_pytest rc=0')
    await api.review_code_diff(req)
    assert prepare_spy.call_count == 1
    assert review_spy.await_args.kwargs['result_evidence'] == req._result_evidence
    assert 'result_output' not in review_spy.await_args.kwargs
    prompt = final_llm.await_args.kwargs['prompt']
    assert prompt.count('[작업자 RESULT(검증 증거)]') == 1
    assert '작업자 RESULT 미제공' not in prompt


@pytest.mark.asyncio
async def test_async_insert_allows_evidence_without_body(monkeypatch):
    conn = MemoryConnection()
    monkeypatch.setattr(db_pool, 'get_pool', lambda: conn)
    monkeypatch.setattr(api, '_schedule_review_request', lambda _: None)
    req = api.AsyncCodeReviewRequest(job_id='bodyless', project='AADS', diff=DIFF)
    req._result_evidence = {'schema': 'worker_result.v1', 'verification_lines': ['VERIFY_test rc=0']}
    accepted = await api.create_code_review_request(req)
    assert conn.rows[accepted.request_id]['result_output'] is None
    assert conn.rows[accepted.request_id]['result_evidence'] == req._result_evidence
