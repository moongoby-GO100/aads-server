"""기준 판본이 낡았으면(latest 가 달라졌으면) 정본 후등록을 거부한다(stale_base)."""
import asyncio
import logging
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from app.api import canonical_documents as docs
from app.services import doc_auto_fix as fix
from app.services import doc_auto_resolve as res

BASE = 'abcdef12-0000-0000-0000-000000000001'
NEW = '99887766-0000-0000-0000-000000000002'
ONE = 'DOC_REVISION_FILE: docs/문서.md\nDOC_CHANGE_SUMMARY: 실측한 사실을 반영해 본문을 수정했습니다'
TWO = ONE + '\nDOC_REVISION_FILE: docs/미해결.md\nDOC_CHANGE_SUMMARY: 미해결 항목을 별도 문서로 분리했습니다'


class Conn:
    def __init__(self, instruction, result, latest):
        self.latest = latest
        self.notes = []
        self.job = dict(job_id='runner-test', tenant_id='00000000-0000-0000-0000-000000000001',
                        project='GO100', status='done', commit_hash='a' * 40,
                        instruction=instruction, result_output=result)

    @asynccontextmanager
    async def transaction(self):
        yield self

    async def fetchrow(self, sql, *args):
        if 'pipeline_jobs' in sql:
            return self.job
        if 'project_document_heads' in sql:
            return dict(id=1, kind='prd', generation=2, project_key='GO100',
                        document_key='doc-a', latest_revision_id=self.latest)
        return dict(title='한글 문서', version='1.0.0')

    async def fetchval(self, sql, *args):
        return '1.0.0' if 'SELECT version' in sql else False

    async def execute(self, sql, *args):
        self.notes.append(args[-1])

    @asynccontextmanager
    async def acquire(self):
        yield self


def run(monkeypatch, instruction, latest, result=ONE):
    conn = Conn(instruction, result, latest)
    create = AsyncMock()
    monkeypatch.setattr(res, '_read_job_revision', AsyncMock(return_value='# 한글 본문'))
    monkeypatch.setattr(docs, '_body_for_project', AsyncMock(return_value=('# 한글 본문', None, 'hash')))
    monkeypatch.setattr(docs, 'create_revision_in_tx', create)
    asyncio.run(res.register_revision_from_job(conn, 'runner-test'))
    return conn, create


def test_resolve_stale_rejected(monkeypatch, caplog):
    with caplog.at_level(logging.WARNING):
        conn, create = run(monkeypatch, res.marker_line('doc-a', BASE, 'investigate'), NEW)
    create.assert_not_awaited()
    assert conn.notes == ['doc_register_skipped:stale_base']
    assert 'doc_register_stale_base' in caplog.text
    assert BASE[:8] in caplog.text and NEW[:8] in caplog.text


def test_fix_stale_rejected(monkeypatch):
    conn, create = run(monkeypatch, fix.marker_line('doc-a', BASE, 1, 'a' * 16), NEW)
    create.assert_not_awaited()
    assert conn.notes == ['doc_register_skipped:stale_base']


def test_base_equals_latest_registers(monkeypatch):
    conn, create = run(monkeypatch, res.marker_line('doc-a', BASE, 'investigate'), BASE)
    create.assert_awaited_once()
    assert not conn.notes


def test_split_stale_registers_neither(monkeypatch):
    conn, create = run(monkeypatch, res.marker_line('doc-a', BASE, 'split'), NEW, TWO)
    create.assert_not_awaited()
    assert conn.notes == ['doc_register_skipped:stale_base']


def test_split_fresh_registers_two(monkeypatch):
    conn, create = run(monkeypatch, res.marker_line('doc-a', BASE, 'split'), BASE, TWO)
    assert create.await_count == 2
    assert not conn.notes
