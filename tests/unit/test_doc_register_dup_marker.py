"""같은 마커가 중복돼도 1개로 세어 정본 후등록을 진행한다(실제 register_revision_from_job 호출)."""
import asyncio
import logging
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from app.api import canonical_documents as docs
from app.services import doc_auto_fix as fix
from app.services import doc_auto_resolve as res

RESULT = 'DOC_REVISION_FILE: docs/문서.md\nDOC_CHANGE_SUMMARY: 실측한 사실을 반영해 본문을 수정했습니다'
RES_A = res.marker_line('doc-a', 'base', 'investigate')
RES_B = res.marker_line('doc-a', 'other', 'investigate')
FIX_A = fix.marker_line('doc-a', 'base', 1, 'a' * 16)


class Conn:
    def __init__(self, instruction, exists=False):
        self.exists = exists
        self.notes = []
        self.job = dict(job_id='runner-test', tenant_id='00000000-0000-0000-0000-000000000001',
                        project='GO100', status='done', commit_hash='a' * 40,
                        instruction=instruction, result_output=RESULT)

    @asynccontextmanager
    async def transaction(self):
        yield self

    async def fetchrow(self, sql, *args):
        if 'pipeline_jobs' in sql:
            return self.job
        if 'project_document_heads' in sql:
            return dict(id=1, kind='prd', generation=2, latest_revision_id='base')
        return dict(title='한글 문서', version='1.0.0')

    async def fetchval(self, sql, *args):
        return '1.0.0' if 'SELECT version' in sql else self.exists

    async def execute(self, sql, *args):
        self.notes.append(args[-1])

    @asynccontextmanager
    async def acquire(self):
        yield self


def run(monkeypatch, instruction, exists=False):
    conn = Conn(instruction, exists)
    create = AsyncMock()
    monkeypatch.setattr(res, '_read_job_revision', AsyncMock(return_value='# 한글 본문'))
    monkeypatch.setattr(docs, '_body_for_project', AsyncMock(return_value=('# 한글 본문', None, 'hash')))
    monkeypatch.setattr(docs, 'create_revision_in_tx', create)
    asyncio.run(res.register_revision_from_job(conn, 'runner-test'))
    return conn, create


@pytest.mark.parametrize('instruction, inserts, ambiguous', [
    (f'{RES_A}\n{RES_A}', 1, False),          # ① resolve 같은 줄 2개
    (f'{RES_A}\n{RES_B}', 0, True),           # ② resolve rev 다름
    (FIX_A, 1, False),                        # ③ fix 1개
    (f'{FIX_A}\n{FIX_A}', 1, False),          # ④ fix 같은 줄 2개
    (f'{RES_A}\n{FIX_A}', 0, True),           # ⑤ 혼재
])
def test_marker_counting(monkeypatch, caplog, instruction, inserts, ambiguous):
    with caplog.at_level(logging.WARNING):
        conn, create = run(monkeypatch, instruction)
    assert create.await_count == inserts
    warned = 'doc_register_skipped:ambiguous_instruction_marker' in caplog.text
    assert warned is ambiguous
    assert bool(conn.notes) is ambiguous
    if inserts:
        assert create.await_args.args[-1].document_key == 'doc-a'


def test_existing_idempotency_key_skips_insert(monkeypatch):
    _, create = run(monkeypatch, f'{RES_A}\n{RES_A}', exists=True)
    create.assert_not_awaited()


def test_no_marker_does_nothing(monkeypatch, caplog):
    with caplog.at_level(logging.WARNING):
        conn, create = run(monkeypatch, '일반 작업')
    create.assert_not_awaited()
    assert not conn.notes and 'doc_register_skipped' not in caplog.text
