"""문서 기준 본문 줄 보존 게이트 회귀 검사."""
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.pipeline_runner_service import PipelineCJob, _doc_uncovered_lines


def test_one_undeclared_line_blocks():
    assert _doc_uncovered_lines('a\nb', ['a'], '') == ['b']


def test_declared_change_passes():
    assert _doc_uncovered_lines(' a \nb', [' a\nnew'], 'DOC_REMOVED_LINE: b | 사실 정정') == []
    assert _doc_uncovered_lines('b', ['new'], 'DOC_REMOVED_LINE: b | ') == ['b']


def test_split_union_and_missing():
    assert _doc_uncovered_lines('a\nb\nc', ['a\nb', 'c'], '') == []
    assert _doc_uncovered_lines('a\nb\nc', ['a', 'c'], '') == ['b']


def test_prohibition_line_cannot_disappear():
    assert _doc_uncovered_lines('제목\n자동승인 금지', ['제목'], '') == ['자동승인 금지']


@pytest.mark.parametrize('baseline,error', [(None, None), (None, RuntimeError('db down'))])
def test_baseline_unavailable_blocks(monkeypatch, baseline, error):
    from app.core import db_pool
    conn = AsyncMock()
    conn.fetchval = AsyncMock(return_value=baseline, side_effect=error)
    pool = MagicMock()
    pool.acquire.return_value.__aenter__ = AsyncMock(return_value=conn)
    monkeypatch.setattr(db_pool, 'get_pool', lambda: pool)
    job = PipelineCJob(project='AADS', chat_session_id='', instruction='DOC_AUTO_FIX_OF: key rev=123')
    job._ssh_command = AsyncMock()
    review = asyncio.run(job._ai_review_with_retry())
    assert review['verdict'] == 'FAIL'
    assert 'baseline_unavailable' in review['feedback']
    job._ssh_command.assert_not_called()


def test_139_lines_missing_93_blocks():
    lines = [f'기준 {i}' for i in range(139)]
    assert len(_doc_uncovered_lines('\n'.join(lines), ['\n'.join(lines[:46])], '')) == 93


@pytest.mark.parametrize('marker', ['FIX', 'RESOLVE'])
def test_gate_reads_union_and_blocks_missing(monkeypatch, marker):
    from app.core import db_pool
    conn = AsyncMock()
    conn.fetchval.return_value = 'a\nb'
    pool = MagicMock()
    pool.acquire.return_value.__aenter__ = AsyncMock(return_value=conn)
    monkeypatch.setattr(db_pool, 'get_pool', lambda: pool)
    job = PipelineCJob(project='AADS', chat_session_id='', instruction=f'DOC_AUTO_{marker}_OF: key rev=123')
    job.result_output = 'DOC_REVISION_FILE: docs/a.md\nDOC_REVISION_FILE: docs/b.md'
    job._ssh_command = AsyncMock(return_value=json.dumps(['a', 'b']))
    assert asyncio.run(job._doc_baseline_line_gate()) is None
    query = conn.fetchval.call_args.args[0]
    assert 'r.tenant_id=j.tenant_id' in query
    job._ssh_command.return_value = json.dumps(['a', ''])
    assert 'undeclared_missing_lines' in asyncio.run(job._doc_baseline_line_gate())['feedback']
    job._ssh_command.return_value = 'truncated json'
    assert 'artifact_unavailable' in asyncio.run(job._doc_baseline_line_gate())['feedback']


def test_resolve_instructions_share_declaration_guidance():
    from app.services.doc_auto_resolve import build_split_instruction, build_investigate_instruction
    for build in (build_split_instruction, build_investigate_instruction):
        assert 'DOC_REMOVED_LINE:' in build('AADS', {'document_key': 'key'}, {'id': '123', 'content': 'a'}, '')
