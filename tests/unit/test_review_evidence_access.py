"""Real routes/dependencies, synthetic signed sessions and controlled DB rows."""
from unittest.mock import AsyncMock

from fastapi import FastAPI
import httpx
import pytest

from app import auth
from app.api import code_review, pipeline_runner
from app.core import db_pool
from tests.unit.test_code_reviewer_result_evidence import DIFF, ORIGINAL_JOB_CONTEXT, final_llm
from app.services import code_reviewer
from tests.unit.test_review_evidence_persistence import MemoryConnection

TENANT = '10000000-0000-0000-0000-000000000001'
OTHER = '20000000-0000-0000-0000-000000000002'


@pytest.mark.asyncio
async def test_public_sync_route_cannot_fetch_private_result(monkeypatch, final_llm):  # noqa: F811
    class NoResultDB(MemoryConnection):
        private_job = dict(job_id='runner-victim', project='private',
                           result_output='PRIVATE_DB_RESULT', size='M', actual_model=None)

        async def fetchrow(self, query, *args):
            self.queries.append((query, args))
            assert 'result_output' not in query.lower()
            assert 'SELECT size,actual_model' in query
            return {key: self.private_job[key] for key in ('size', 'actual_model')}

    conn = NoResultDB()
    monkeypatch.setattr(db_pool, 'get_pool', lambda: conn)
    monkeypatch.setattr(code_reviewer, '_job_review_context', ORIGINAL_JOB_CONTEXT)
    app = FastAPI()
    app.include_router(code_review.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        for job, project in [('runner-victim', 'private'), ('runner-other', 'AADS')]:
            response = await client.post('/api/v1/review/code-diff', json=dict(
                job_id=job, project=project, diff=DIFF, instruction='check',
                tenant_id=TENANT, trusted=True, result_output='CURRENT_PUBLIC_SELF_REPORT'))
            assert response.status_code == 200
            prompt = final_llm.await_args.kwargs['prompt']
            assert 'CURRENT_PUBLIC_SELF_REPORT' in prompt
            assert 'PRIVATE_DB_RESULT' not in prompt
        assert len(conn.queries) == 2


@pytest.mark.asyncio
async def test_retry_actual_auth_and_tenant_sql(monkeypatch, final_llm):  # noqa: F811
    class TenantDB(MemoryConnection):
        async def fetchrow(self, query, *args):
            self.queries.append((query, args))
            if 'must_change_password, session_version' in query:
                return dict(must_change_password=False, session_version=0)
            if 'FROM tenant_memberships tm' in query:
                if args[1] not in (TENANT, OTHER):
                    return None
                return dict(tenant_id=args[1], slug='customer', name='Customer', kind='customer',
                            tenant_status='active', membership_id='member-1', role='member',
                            membership_status='active', user_email='member@example.test', user_role='user')
            if 'FROM pipeline_jobs' in query:
                assert 'WHERE job_id = $1 AND tenant_id = $2::uuid' in query
                assert 'result_output' in query
                if args != ('runner-victim', TENANT):
                    return None
                return dict(job_id='runner-victim', project='AADS', status='review_hold', git_diff=DIFF,
                            instruction='check', chat_session_id=None, review_flag_category=None,
                            error_detail=None, result_output='TENANT_PRIVATE_RESULT', commit_hash='a' * 40)
            raise AssertionError(query)

        async def execute(self, query, *args):
            assert 'UPDATE pipeline_jobs' in query
            assert args[0] == 'runner-victim'
            self.queries.append((query, args))
            return 'UPDATE 1'

    conn = TenantDB()
    monkeypatch.setattr(db_pool, 'get_pool', lambda: conn)
    monkeypatch.setattr(auth, '_ensure_pool', AsyncMock(return_value=conn))
    monkeypatch.setattr(auth, 'require_saas_schema_ready', AsyncMock())
    monkeypatch.setattr(auth, 'SECRET_KEY', 'synthetic-test-session-signing-key-123456789')
    app = FastAPI()
    app.include_router(pipeline_runner.router, prefix='/api/v1')
    path = '/api/v1/pipeline/jobs/runner-victim/retry-review'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        assert (await client.post(path)).status_code == 401
        assert final_llm.await_count == 0
        assert (await client.post(path, headers={'Authorization': 'Bearer invalid'})).status_code == 401
        token = auth.create_token('member-1', 'member@example.test', tenant_id=OTHER)
        assert (await client.post(path, headers={'Authorization': 'Bearer ' + token})).status_code == 404
        assert final_llm.await_count == 0
        token = auth.create_token('member-1', 'member@example.test', tenant_id=TENANT)
        response = await client.post(path, headers={'Authorization': 'Bearer ' + token})
        assert response.status_code == 200, response.text
        prompt = final_llm.await_args.kwargs['prompt']
        assert 'TENANT_PRIVATE_RESULT' in prompt
        assert '출처 미확인' in prompt
