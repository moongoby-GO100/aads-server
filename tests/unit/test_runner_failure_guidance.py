"""Failure guidance through the actual list/detail serializers and list projection."""
import re
import sqlite3
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api import pipeline_runner as runner


async def views(monkeypatch, row, archived=False):
    conn = MagicMock()
    async def fetch(query, *args):
        if 'FROM pipeline_jobs\n' in query:
            if archived:
                return []
            # Execute the real SQL CASE, not a simulated projection predicate.
            match = re.search(r'(CASE\s+WHEN.*?END)\s+AS\s+failure_output', query, re.I | re.S)
            output = None
            if match:
                db = sqlite3.connect(':memory:')
                db.create_function('split_part', 3, lambda s, sep, n: (s or '').split(sep)[n-1] if len((s or '').split(sep)) >= n else '')
                db.execute('CREATE TABLE pipeline_jobs (status text, phase text, error_detail text, result_output text)')
                db.execute('INSERT INTO pipeline_jobs VALUES (?, ?, ?, ?)', tuple(row.get(k) for k in ('status', 'phase', 'error_detail', 'result_output')))
                output = db.execute('SELECT ' + match.group(1) + ' FROM pipeline_jobs').fetchone()[0]
                db.close()
            return [dict(row, failure_output=output)]
        if 'FROM pipeline_jobs_archive' in query:
            return [{'row_data': row}] if archived else []
        return []
    conn.fetch = AsyncMock(side_effect=fetch)
    conn.fetchrow = AsyncMock(return_value=None if archived else row)
    async def fetchval(query, *args):
        if 'pipeline_jobs_archive' in query:
            return row if 'row_data FROM' in query and archived else archived
        return False
    conn.fetchval = AsyncMock(side_effect=fetchval)
    pool = MagicMock()
    pool.acquire.return_value.__aenter__ = AsyncMock(return_value=conn)
    pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr('app.core.db_pool.get_pool', lambda: pool)
    monkeypatch.setattr(runner, '_pipeline_column_exists', AsyncMock(return_value=True))
    monkeypatch.setattr('app.services.goal_failure_retry.resubmit_depth', AsyncMock(return_value=0))
    ctx = {'tenant': {'id': 'tenant-test'}}
    listing = await runner.list_jobs(status=None, project=None, session_id=None, limit=20, context=ctx)
    detail = await runner.get_job(row['job_id'], context=ctx)
    return listing[0], detail


def job(**kwargs):
    return dict(dict(job_id='runner-abcdef12', project='AADS', instruction='task', status='error', phase='error', cycle=1, max_cycles=3, error_detail='', result_output='', git_diff='', review_feedback=None, created_at=None, updated_at=None, started_at=None), **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize('detail,output,verdict,category', [
    ('self_verify_failed', 'ERROR collecting tests/test_x.py\nModuleNotFoundError: missing', '', 'environment'),
    ('test_collection_failed: ERROR collecting tests/test_x.py', '', 'REQUEST_CHANGES', 'environment'),
    ('review_hold: infrastructure unavailable', '', 'REQUEST_CHANGES', 'review_infrastructure'),
], ids=['separate-collection', 'collection-verdict', 'review-hold'])
async def test_original_reproductions(monkeypatch, detail, output, verdict, category):
    listing, item = await views(monkeypatch, job(error_detail=detail, result_output=output, review_verdict=verdict))
    for view in (listing, item):
        assert view['failure_category'] == category
        assert view['action_hint']
    if category == 'review_infrastructure':
        assert listing['display_status'] == item['display_status'] == 'review_hold'


@pytest.mark.asyncio
@pytest.mark.parametrize('prefix', ['self_verify_failed', 'test_collection_failed'])
@pytest.mark.parametrize('output,expected', [
    ('ERROR collecting tests/test_x.py', 'environment'),
    ('ERROR collecting tests/test_x.py\nAssertionError: unexpected result', None),
    ('unrecognized output', None),
])
@pytest.mark.parametrize('combined', [False, True])
async def test_collection_evidence(monkeypatch, prefix, output, expected, combined):
    detail = prefix + (': ' + output if combined else '')
    listing, item = await views(monkeypatch, job(error_detail=detail, result_output='' if combined else output))
    assert listing.get('failure_category') == item.get('failure_category') == expected
    assert listing.get('action_hint') == item.get('action_hint')
    assert 'failure_output' not in listing


@pytest.mark.asyncio
@pytest.mark.parametrize('phase,detail,verdict,expected', [
    ('error', 'test_collection_failed: ERROR collecting tests/test_x.py', '', None),
    ('error', 'Review comments are available', 'REQUEST_CHANGES', 'review_changes_requested'),
    ('error', '', 'REQUEST_CHANGES', 'review_changes_requested'),
    ('review_failed', 'review_hold: infrastructure unavailable', '', 'review_changes_requested'),
    ('tool_timeout', 'review_failed: x', '', 'environment'),
    ('no_changes', '', 'REQUEST_CHANGES', None),
    ('mystery', '', 'REQUEST_CHANGES', None),
    ('error', 'auth_failed: x', 'REQUEST_CHANGES', None),
])
async def test_priority(monkeypatch, phase, detail, verdict, expected):
    output = 'AssertionError: unexpected result' if detail.startswith('test_collection_failed') else ''
    listing, item = await views(monkeypatch, job(phase=phase, error_detail=detail, result_output=output, review_verdict=verdict))
    assert listing.get('failure_category') == item.get('failure_category') == expected


@pytest.mark.asyncio
@pytest.mark.parametrize('status,phase,detail,expected', [
    ('cancelled', 'error', 'cancelled by user', None),
    ('cancelled', 'blocked_dependency', 'blocked_dependency: failed', 'blocked_dependency'),
    ('no_changes', 'no_changes', '', None),
    ('error', 'mystery', '', None),
])
async def test_protected_status(monkeypatch, status, phase, detail, expected):
    listing, item = await views(monkeypatch, job(status=status, phase=phase, error_detail=detail, review_verdict='REQUEST_CHANGES'))
    assert listing.get('failure_category') == item.get('failure_category') == expected


@pytest.mark.asyncio
@pytest.mark.parametrize('archived', [False, True])
async def test_archive_and_no_new_raw_output(monkeypatch, archived):
    from uuid import uuid4
    secret = uuid4().hex
    listing, item = await views(monkeypatch, job(error_detail='review_hold: ' + secret, result_output=secret), archived=archived)
    assert listing['failure_category'] == item['failure_category'] == 'review_infrastructure'
    assert secret not in listing['action_hint'] and secret not in item['action_hint']
    assert 'result_output' not in listing and 'failure_output' not in listing
    assert item['result_output'] == ('' if archived else secret)


@pytest.mark.asyncio
@pytest.mark.parametrize('detail,output,verdict,expected', [
    ('test_collection_failed: ERROR collecting tests/test_x.py', 'AssertionError: unexpected result', '', None),
    ('Review comments are available', '', 'REQUEST_CHANGES', 'review_changes_requested'),
], ids=['mixed-collection', 'review-comments'])
async def test_review_counterexamples(monkeypatch, detail, output, verdict, expected):
    listing, item = await views(monkeypatch, job(error_detail=detail, result_output=output, review_verdict=verdict))
    assert listing.get('failure_category') == item.get('failure_category') == expected
    if expected:
        assert listing.get('action_hint') == item.get('action_hint') and listing.get('action_hint')
    else:
        assert listing.get('action_hint') == item.get('action_hint')


@pytest.mark.asyncio
@pytest.mark.parametrize('phase,detail', [
    (' ERROR ', '  SELF_VERIFY_FAILED  : reason'),
    (' TEST_COLLECTION_FAILED ', 'unstructured'),
])
async def test_normalized_collection_selection(monkeypatch, phase, detail):
    listing, item = await views(monkeypatch, job(phase=phase, error_detail=detail, result_output='ERROR collecting test_x.py'))
    assert listing.get('failure_category') == item.get('failure_category') == 'environment'


@pytest.mark.asyncio
@pytest.mark.parametrize('detail', ['Review comments: changes are required', '검수의견있음'])
async def test_unstructured_review_verdict(monkeypatch, detail):
    for view in await views(monkeypatch, job(error_detail=detail, review_verdict='REQUEST_CHANGES')):
        assert view['failure_category'] == 'review_changes_requested'
        assert '수정' in view['action_hint']


@pytest.mark.asyncio
async def test_environment_hint_overrides_review_hold(monkeypatch):
    row = job(phase='self_verify_failed', error_detail='review_hold: infrastructure unavailable',
              result_output='ERROR collecting tests/test_x.py')
    for view in await views(monkeypatch, row):
        assert view['failure_category'] == 'environment'
        assert '실행 환경' in view['action_hint']
