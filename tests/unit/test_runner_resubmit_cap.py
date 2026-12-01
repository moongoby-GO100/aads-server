"""재제출 상한과 자동 재작업 판정 순서."""
import asyncio
from contextlib import asynccontextmanager

import pytest
from fastapi import HTTPException

from app.services import goal_failure_retry as cap
from app.services import pipeline_auto_rework as ar


class Conn:
    def __init__(self, jobs=None, row=None):
        self.jobs = jobs or {}
        self.row = row
        self.executed = []
        self.recorded = False

    async def fetchrow(self, sql, *args):
        if 'FROM code_reviews' in sql:
            return None
        if 'SELECT instruction FROM pipeline_jobs' in sql:
            instruction = self.jobs.get(args[0])
            return {'instruction': instruction} if instruction is not None else None
        return self.row

    async def fetchval(self, sql, *args):
        if 'resubmit_cap_exceeded' in sql:
            return self.recorded
        return None

    async def execute(self, sql, *args):
        self.executed.append((sql, args))
        if 'resubmit_cap_exceeded' in sql:
            self.recorded = True

    @asynccontextmanager
    async def transaction(self):
        yield


def run(coro):
    return asyncio.run(coro)


def test_lineage_and_override():
    c = Conn({'runner-aaaaaaaa': 'RESUBMIT_OF: runner-bbbbbbbb', 'runner-bbbbbbbb': ''})
    instruction = 'RESUBMIT_OF: runner-aaaaaaaa'
    assert run(cap.resubmit_depth(c, 'tenant', instruction)) == 2
    with pytest.raises(HTTPException) as exc:
        run(cap.check_resubmit_cap(c, 'tenant', 'RESUBMIT_OF: runner-cccccccc'))
    assert exc.value.status_code == 409
    with pytest.raises(HTTPException):
        run(cap.check_resubmit_cap(c, 'tenant', instruction + '\nRESUBMIT_CAP_OVERRIDE: short'))
    assert run(cap.check_resubmit_cap(c, 'tenant', instruction + '\nRESUBMIT_CAP_OVERRIDE: 승인 사유를 충분히 기재합니다'))[1]


def row(status='error', instruction='RESUBMIT_OF: runner-aaaaaaaa'):
    return dict(job_id='runner-cccccccc', project='AADS', instruction=instruction,
                chat_session_id='00000000-0000-0000-0000-000000000001', status=status,
                phase='review_failed', error_detail='review_failed: verdict=REQUEST_CHANGES',
                max_cycles=3, model='m', size='S', worker_model=None, model_override_reason=None,
                parallel_group=None, tenant_id='tenant', commit_hash='', runner_host='',
                review_score=None, review_feedback='', goal_id=None, milestone_id=None)


@pytest.mark.parametrize('status,instruction', [('done', 'RESUBMIT_OF: runner-aaaaaaaa'),
                                                  ('error', 'NO_AUTO_REWORK\nRESUBMIT_OF: runner-aaaaaaaa')])
def test_ineligible_has_no_cap_alert(status, instruction):
    c = Conn(row=row(status, instruction))
    run(ar.maybe_submit_auto_rework(c, 'runner-cccccccc'))
    assert not any('resubmit_cap_exceeded' in sql or 'INSERT INTO chat_messages' in sql for sql, _ in c.executed)


def test_eligible_depth_two_alerts_once():
    c = Conn({'runner-aaaaaaaa': 'RESUBMIT_OF: runner-bbbbbbbb', 'runner-bbbbbbbb': ''}, row())
    for _ in range(2):
        result = run(ar.maybe_submit_auto_rework(c, 'runner-cccccccc'))
        assert result['skipped'] == 'resubmit_cap_exceeded'
    assert sum('INSERT INTO chat_messages' in sql for sql, _ in c.executed) == 1
    assert sum('resubmit_cap_exceeded' in sql for sql, _ in c.executed) == 1
    assert not any('INSERT INTO pipeline_jobs' in sql for sql, _ in c.executed)
